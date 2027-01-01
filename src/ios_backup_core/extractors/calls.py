"""
Call history extraction from CallHistory.storedata.

Extracted from openextract/python/calls.py:CallExtractor.
Changes:
  - export_calls_csv() removed — UI concern
  - _clean_phone_number() and _resolve_contact() replaced with imports from
    ios_backup_core.contacts
  - apple_date_to_iso import replaced with ios_backup_core.timestamps.apple_to_iso
  - APPLE_EPOCH_OFFSET imported from ios_backup_core.timestamps
"""

import os
import plistlib
import sqlite3
import sys
import unicodedata
from datetime import datetime, timezone
from typing import Optional

from ios_backup_core.contacts import clean_phone_number, resolve_contact
from ios_backup_core.db import connect_readonly, get_database, is_io_error, is_other_apps
from ios_backup_core.timestamps import APPLE_EPOCH_OFFSET, apple_to_iso


_CALL_TYPE_FACETIME_VIDEO = 8
_CALL_TYPE_FACETIME_AUDIO = 16

# call_history.db (iOS 7 and earlier) keeps a call's kind in a bit field:
# bit 0 set = outgoing, 4 = phone call, 16 = FaceTime. It doesn't say whether a
# FaceTime call was video or audio, so those are just "FaceTime".
_LEGACY_FLAG_OUTGOING = 1
_LEGACY_FLAG_FACETIME = 16
_LEGACY_FACETIME_PROVIDER = "legacy.facetime"

# What the app is told, in words for people (never SQLite's own message).
REQUIRES_ENCRYPTION = (
    "Call history not found. Apple requires backups to be encrypted to include "
    "call logs. Please enable 'Encrypt local backup' in iTunes/Finder."
)
UNREADABLE = (
    "Call history is in this backup but could not be read. "
    "The backup may be incomplete or damaged."
)

SOME_UNREADABLE = "Some calls could not be read. The backup may be incomplete or damaged."

_SQLITE_HEADER = b"SQLite format 3\x00"


def keeps_history_out(backup) -> bool:
    """Whether the iPhone kept its call history and Safari's history out of this backup, as iOS 13 and
    later do unless it's encrypted. iOS 27 can leave a file in their place that isn't a database."""
    if getattr(backup, "encrypted", False):
        return False
    version = str((getattr(backup, "info", None) or {}).get("product_version") or "").split(".")[0]
    return not version.isdigit() or int(version) >= 13


def _log(message: str) -> None:
    print(f"[calls] {message}", file=sys.stderr, flush=True)


def _describe_file(path: str) -> str:
    """A file's size and whether it starts like a SQLite database, for the log (never its content)."""
    try:
        with open(path, "rb") as f:
            head = f.read(len(_SQLITE_HEADER))
        size = os.path.getsize(path)
    except OSError as e:
        return f"can't be opened: {e.strerror or e}"
    return f"{size} bytes, {'a SQLite header' if head == _SQLITE_HEADER else 'no SQLite header'}"


def _clean_text(value) -> str:
    """Return *value* as display-safe text.

    Third-party (CallKit) providers such as Teams/Skype can store ZADDRESS /
    ZNAME as raw bytes, a binary plist, or text containing control and
    private-use characters, which showed up as garbage in the call list. Before
    iOS 17 ZADDRESS holds UTF-8 bytes in a BLOB, and all-digit addresses (short
    codes) are stored as SQLite INTEGERs.
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if raw.startswith(b"bplist00"):
            try:
                decoded = plistlib.loads(raw)
                value = decoded if isinstance(decoded, str) else ""
            except Exception:
                value = ""
        else:
            value = raw.decode("utf-8", errors="ignore")
    text = "".join(
        c for c in str(value)
        # Drop control, format (bidi marks etc.), private-use, surrogate and
        # unassigned code points and U+FFFD — but keep the zero-width joiner
        # so multi-part emoji in names survive.
        if c == "\u200d"
        or (unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cs", "Cn") and c != "\ufffd")
    )
    return " ".join(text.split())


def _call_status(direction: str, answered, duration) -> str:
    """Derive answered/missed.

    ZANSWERED only describes incoming calls; it stays 0 on outgoing calls that
    connected, so judge those by their duration (#59 in openextract).
    """
    if direction == "outgoing" or answered is None:
        return "answered" if (duration or 0) > 0 else "missed"
    return "answered" if answered else "missed"


class CallExtractor:
    """Extracts call history from iOS backups."""

    CALL_HISTORY_PATH = "Library/CallHistoryDB/CallHistory.storedata"

    @staticmethod
    def _is_db_path(rel_path: str) -> bool:
        return rel_path.endswith((".storedata", ".db"))

    def _find_db_paths(self, backup) -> list:
        """Return all candidate call history DB paths by searching the manifest.

        Each comes with its -wal, so SQLite reads un-checkpointed records too.
        """
        return [local for _path, local in self._databases(backup) if local]

    def _databases(self, backup) -> list:
        """(path in the backup, local path or None) of each call history database the backup lists.

        None for one that's listed and can't be had: its file isn't in the backup's folder, or can't be read.
        """
        candidates = []
        seen_hashes: set = set()

        entries = backup.list_files(path_like="%CallHistory%")
        for entry in entries:
            rel_path = entry.get("path", "")
            domain = entry.get("domain", "HomeDomain")
            file_hash = entry.get("hash", "")

            if not self._is_db_path(rel_path) or is_other_apps(domain):
                continue

            if file_hash in seen_hashes:
                continue

            p = get_database(backup, rel_path, domain=domain)
            if p:
                seen_hashes.add(file_hash)
            candidates.append((rel_path, p))

        return candidates

    def _read_db(self, db_path: str, backup=None) -> list:
        """Read all call records from a single DB.

        Raises sqlite3.Error when the file can't be read as a database (an
        unencrypted iOS 27 backup can hold the file with content that isn't
        one), has no tables at all (an empty file), or its call table can't be
        read. A database with other tables but no call table holds no calls.
        """
        conn = connect_readonly(db_path, backup)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA cache_size = -10000")
            conn.execute("PRAGMA temp_store = MEMORY")
            cursor = conn.cursor()
            tables = {r[0] for r in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "ZCALLRECORD" in tables:
                cursor.execute("PRAGMA table_info(ZCALLRECORD)")
                columns = [info[1] for info in cursor.fetchall()]
                # iOS 8 and 9 have no ZSERVICE_PROVIDER; ZCALLTYPE 8 or 16 marks a FaceTime call.
                service_col = (
                    "ZSERVICE_PROVIDER" if "ZSERVICE_PROVIDER" in columns
                    else f"CASE WHEN ZCALLTYPE IN ({_CALL_TYPE_FACETIME_VIDEO}, {_CALL_TYPE_FACETIME_AUDIO}) "
                         "THEN 'com.apple.FaceTime' END"
                )
                video_col = "ZIS_VIDEO" if "ZIS_VIDEO" in columns else "NULL"
                name_col = "ZNAME" if "ZNAME" in columns else "NULL"
                rows = cursor.execute(f"""
                    SELECT Z_PK, ZADDRESS AS address, {name_col} AS name,
                           ZDATE AS date, ZDURATION AS duration,
                           ZCALLTYPE AS call_type, ZORIGINATED AS originated,
                           ZANSWERED AS answered,
                           {service_col} AS service_provider,
                           {video_col} AS is_video
                    FROM ZCALLRECORD ORDER BY ZDATE DESC
                """).fetchall()
            elif "call" in tables:
                # call_history.db, before iOS 8: its dates are Unix seconds, not
                # Apple's, and it doesn't say whether a call was answered (``read``
                # is whether a missed call was seen), so that comes from duration.
                cursor.execute("PRAGMA table_info(call)")
                columns = [info[1] for info in cursor.fetchall()]
                name_col = "name" if "name" in columns else "NULL"
                rows = cursor.execute(f"""
                    SELECT ROWID AS Z_PK, address, {name_col} AS name,
                           date - {APPLE_EPOCH_OFFSET} AS date, duration,
                           flags AS call_type, NULL AS answered,
                           (flags & {_LEGACY_FLAG_OUTGOING}) AS originated,
                           CASE WHEN flags & {_LEGACY_FLAG_FACETIME}
                                THEN '{_LEGACY_FACETIME_PROVIDER}' END AS service_provider,
                           NULL AS is_video
                    FROM call ORDER BY date DESC
                """).fetchall()
            elif not tables:
                # No tables at all, as an empty file opens: never a call history store.
                raise sqlite3.DatabaseError("no tables")
            else:
                return []
        finally:
            conn.close()
        return rows

    def _read_voicemails_as_calls(self, backup, contacts: dict) -> list:
        """Return each voicemail that isn't deleted as a synthetic call record.

        The voicemails are the Voicemail list's, from every store (see
        extractors/voicemail.py), so a voicemail kept in two stores is one call.
        """
        from ios_backup_core.extractors.voicemail import VoicemailExtractor

        rows_out = []
        try:
            result = VoicemailExtractor().voicemail_rows(backup)
            rows = [r for r in result.get("rows", []) if r["folder"] != "deleted"]

            for row in rows:
                sender = _clean_text(row["sender"])
                unix_ts = int(row["date"]) if row["date"] else 0
                if not unix_ts:
                    continue
                iso_date = datetime.fromtimestamp(unix_ts, timezone.utc).isoformat()
                contact_name = resolve_contact(sender, contacts) or sender or "Unknown"
                rows_out.append({
                    "_unix_ts": unix_ts,
                    "_apple_ts": unix_ts - APPLE_EPOCH_OFFSET,
                    "call_id": f"vm_{row['id']}",
                    "address": sender,
                    "contact_name": contact_name,
                    "date": iso_date,
                    "duration": row["duration"] or 0,
                    "direction": "incoming",
                    "status": "missed",
                    "app": "Phone",
                })
        except Exception:
            pass
        return rows_out

    def list_calls(
        self,
        backup,
        contacts: dict,
        offset: int = 0,
        limit: int = 200,
    ) -> dict:
        """List call history records, supplemented with voicemail records.

        FaceTime calls come from CallHistory itself (com.apple.FaceTime, or
        ZCALLTYPE 8/16 before iOS 10). sms.db isn't read for calls: its
        item_type 1 and 2 rows are group changes (someone added or removed, the
        group renamed), not calls, and its item_type 6 rows, a FaceTime call or
        SharePlay in a conversation, have no length or answer and are shown in
        that conversation already. An unencrypted backup has no CallHistory, so
        a few of those would also have hidden that call history needs an
        encrypted backup.

        When there are no records, ``calls`` is empty and ``empty_reason`` says why:

        - ``"requires_encryption"``: the backup is unencrypted and has no call
          history. Apple leaves call history out of unencrypted backups, so
          ``error`` also carries the advice to turn on encryption.
        - ``"not_in_backup"``: the backup is encrypted but has no call history.
        - ``"no_records"``: the call history database exists but holds no calls.

        A call history database that is listed in the backup but can't be read
        (not in the backup's folder, or not a database) is, in an unencrypted
        backup, ``"requires_encryption"`` too: an unencrypted iOS 27 backup
        can list the file and hold content that isn't a database, and an
        encrypted backup is the way to the calls either way. In an encrypted
        backup, or one from before iOS 13, it is an ``error`` in plain words
        (never SQLite's own message), with no ``empty_reason``. When there are
        calls all the same, as those known from their voicemails, ``incomplete``
        says so beside them.
        """
        databases = self._databases(backup)
        encrypted = bool(getattr(backup, "encrypted", False))
        kept_out = keeps_history_out(backup)

        all_rows = []  # (the call's id, its row)
        seen_ids: set = set()
        seen_calls: set = set()
        unreadable = history_lost = False
        for n, (rel_path, db_path) in enumerate(databases, start=1):
            try:
                if not db_path:
                    raise sqlite3.DatabaseError("listed in the backup, but its file can't be had")
                rows = self._read_db(db_path, backup)
            except Exception as e:
                if is_io_error(e):
                    raise  # the drive's trouble, which can pass: the caller has words for it
                unreadable = True
                # CallHistoryTemp.storedata holds only calls from before the iPhone is first unlocked
                history_lost = history_lost or "temp" not in rel_path.lower()
                _log(f"could not read call history ({_describe_file(db_path) if db_path else 'not in the folder'}, "
                     f"{'encrypted' if encrypted else 'unencrypted'} backup): {type(e).__name__}: {e}")
                continue
            # A call can be in two databases (a copy, or moved from the temporary one into the main
            # one): the same caller at the same moment. Each database numbers its rows from 1, so
            # the same number in two of them says nothing.
            here = {(row["date"], _clean_text(row["address"])) for row in rows if row["date"]}
            for row in rows:
                if (row["date"], _clean_text(row["address"])) in seen_calls:
                    continue
                pk = row["Z_PK"]
                call_id = pk if pk not in seen_ids else f"db{n}_{pk}"
                seen_ids.add(call_id)
                all_rows.append((call_id, row))
            seen_calls |= here

        call_records = []
        call_fingerprints: set = set()

        for call_id, row in all_rows:
            address = _clean_text(row["address"])
            name = _clean_text(row["name"])
            contact_name = resolve_contact(address, contacts) or name or address or "Unknown"
            originated = row["originated"]

            # sqlite3.Row has no .get(); index columns directly.
            if originated is not None:
                direction = "outgoing" if originated else "incoming"
            else:
                direction = "outgoing" if row["call_type"] == 5 else "incoming"

            status = _call_status(direction, row["answered"], row["duration"])

            provider = row["service_provider"]
            app_name = "Phone"
            if provider == _LEGACY_FACETIME_PROVIDER:
                app_name = "FaceTime"
            elif provider:
                p_lower = provider.lower()
                if "facetime" in p_lower:
                    # Older schemas have ZIS_VIDEO; otherwise ZCALLTYPE says it
                    # (8 = FaceTime video, 16 = FaceTime audio).
                    is_video = row["is_video"]
                    if is_video is None:
                        is_video = row["call_type"] == _CALL_TYPE_FACETIME_VIDEO
                    app_name = "FaceTime Video" if is_video else "FaceTime Audio"
                elif "whatsapp" in p_lower:
                    app_name = "WhatsApp"
                elif "skype" in p_lower:
                    app_name = "Skype"
                elif "messenger" in p_lower:
                    app_name = "Messenger"
                elif "telegram" in p_lower:
                    app_name = "Telegram"
                elif "viber" in p_lower:
                    app_name = "Viber"
                elif "signal" in p_lower:
                    app_name = "Signal"
                elif "instagram" in p_lower:
                    app_name = "Instagram"
                elif "telephony" not in p_lower:
                    app_name = provider

            apple_ts = row["date"] or 0
            unix_ts = apple_ts + APPLE_EPOCH_OFFSET
            clean_num = clean_phone_number(address)
            call_fingerprints.add((clean_num or address.lower(), int(unix_ts) // 60))

            call_records.append({
                "_unix_ts": unix_ts,
                "call_id": call_id,
                "address": address,
                "contact_name": contact_name,
                "date": apple_to_iso(apple_ts),
                "duration": row["duration"] or 0,
                "direction": direction,
                "status": status,
                "app": app_name,
            })

        # A voicemail whose call is listed (the same caller in the same minute) adds nothing. Two
        # voicemails are two calls, though, however close together.
        for rec in self._read_voicemails_as_calls(backup, contacts):
            clean_num = clean_phone_number(rec["address"])
            if (clean_num or rec["address"].lower(), int(rec["_unix_ts"]) // 60) not in call_fingerprints:
                call_records.append(rec)

        if not call_records:
            empty = {"calls": [], "total": 0, "offset": offset, "limit": limit}
            # Listed but not readable: content that isn't a database, or a file
            # the backup's folder doesn't have.
            if (kept_out and unreadable) or (not encrypted and not databases):
                empty["empty_reason"] = "requires_encryption"
                empty["error"] = REQUIRES_ENCRYPTION
            elif unreadable:
                empty["error"] = UNREADABLE
            elif databases:
                empty["empty_reason"] = "no_records"
            else:
                empty["empty_reason"] = "not_in_backup"
            return empty

        call_records.sort(key=lambda r: r["_unix_ts"] or 0, reverse=True)
        total = len(call_records)
        page = call_records[offset:offset + limit]
        calls = [{k: v for k, v in r.items() if not k.startswith("_")} for r in page]

        return {
            "calls": calls,
            "total": total,
            "offset": offset,
            "limit": limit,
            **({"incomplete": SOME_UNREADABLE} if history_lost and not kept_out else {}),
        }
