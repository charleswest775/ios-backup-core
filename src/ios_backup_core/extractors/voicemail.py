"""
Voicemail extraction from voicemail.db.

Extracted from openextract/python/voicemail.py:VoicemailExtractor.
Changes:
  - export_voicemails() removed — UI concern
  - get_audio() kept (returns file path, not base64 — caller reads the bytes)

Where an iPhone keeps voicemail
-------------------------------
``Library/Voicemail/voicemail.db``, with each message's audio beside it as
``<ROWID>.amr``. This reader also reads any per-account store,
``Library/Voicemail/A-<UUID>/voicemail.db``, with its own audio. Rows in two
stores are taken as one voicemail, and listed once, when they have the same
length and caller and dates at most a second apart; callers are compared by
the digits of their numbers, so a "+" or other formatting doesn't matter.
ROWID and remote_uid aren't compared.

The rows of a ``deleted`` table, which voicemail.db can have beside
``voicemail``, aren't listed on their own: the iPhone has usually removed their
recordings. One whose recording is still in the backup is (below).

Recordings with no row
----------------------
A store's folder can hold a ``<ROWID>.amr`` that its ``voicemail`` table has no
row for (OE-389). The recording
still plays, so ``list_voicemails`` lists it, in Deleted, with ``recording_only``
true. Who left it and when come from the row of the store's ``deleted`` table
with the same ROWID, but only where the recordings' own lengths show that the two
tables number voicemails alike (see ``_removed_rows``): a wrong name on a
voicemail is worse than none. Without that it has no caller and no date.
``file_date`` is then the backup's date for the recording's file, which is often
about when the voicemail came in, but isn't the same thing. A copy of a recording
that is already listed isn't listed again.

Which list a voicemail is in
----------------------------
Each voicemail gets a ``folder``:

- ``deleted``: ``flags`` has 0x8, or the row has a ``trashed_date``.
- ``spam``: ``flags`` has 0x80 and it isn't deleted.
- ``voicemail``: everything else.

A voicemail that was marked spam and then deleted is in Deleted, so its
``folder`` is ``"deleted"``. Each record also says ``is_spam`` (0x80) and
``is_deleted`` (0x8, or a ``trashed_date``) on their own, so a deleted spam
voicemail keeps its spam mark.

``flags`` 0x1 marks a voicemail as listened to. Other bits are ignored.

Transcripts
-----------
A voicemail's transcript is a file of its own beside its audio,
``<ROWID>.transcript``, not a column of voicemail.db: none of the iOS 13 to 17
voicemail.db schemas we hold has one. The file is an NSKeyedArchiver archive of
Apple's ``VMVoicemailTranscript``, whose ``transcriptionString`` is the text the
Phone app shows; ``confidence``, ``confidenceRating`` and per-word ``segments``
sit beside it. That's how VisualVoicemail.framework encodes the class
(``encodeWithCoder:``, iOS 18.2), and iLEAPP's voicemail artifact reads the same
file and key. A voicemail the phone never transcribed has no file.
"""

import hashlib
import os
import plistlib
import re
import sqlite3
import sys
import weakref
from datetime import datetime, timezone

from ios_backup_core.contacts import resolve_contact
from ios_backup_core.db import connect_readonly, get_database

FOLDERS = ("voicemail", "spam", "deleted")

_HEARD = 0x1
_DELETED = 0x8
_SPAM = 0x80

# A transcript file is a few kilobytes; anything far bigger isn't one.
_TRANSCRIPT_MAX_BYTES = 4 * 1024 * 1024

_ACCOUNT_STORE = re.compile(r"^Library/Voicemail/(A-[0-9A-Za-z-]+)/voicemail\.db$")
# A voicemail's id: its ROWID in the main store, or "<account folder>.<ROWID>".
_ID = re.compile(r"^(?:(A-[0-9A-Za-z-]+)\.)?(\d+)$")

# A recording: its folder within Library/Voicemail ("" for the main store's), and its ROWID.
_RECORDING = re.compile(r"^Library/Voicemail/(?:(A-[0-9A-Za-z-]+)/)?(\d+)\.amr$")

_AMR_MAGIC = b"#!AMR\n"
# Bytes in an AMR-NB frame of each type, its header byte included. Types 9 to 14 aren't used in a file.
_AMR_FRAME_BYTES = {0: 13, 1: 14, 2: 16, 3: 18, 4: 20, 5: 21, 6: 27, 7: 32, 8: 6, 15: 1}
_AMR_FRAMES_PER_SECOND = 50
# A row's duration is in whole seconds, and the recording can run a little over or under it.
_SAME_LENGTH_S = 2

_LISTED_NOT_READ = (
    "Voicemail is in this backup but could not be read. "
    "The backup may be incomplete or damaged."
)
_NOT_OPENED = (
    "Voicemail is in this backup but couldn't be opened. If the backup is on an "
    "external or network drive, check that it's still connected, then try again."
)
_SOME_NOT_READ = "Some voicemails could not be read. The backup may be incomplete or damaged."


class VoicemailExtractor:
    """Extracts voicemails from iOS backups."""

    VOICEMAIL_DIR = "Library/Voicemail"
    VOICEMAIL_DB_PATH = "Library/Voicemail/voicemail.db"

    def __init__(self):
        # recordings_without_a_row, by backup: working it out reads every one of them
        self._without_a_row = weakref.WeakKeyDictionary()

    def list_voicemails(self, backup, contacts: dict, include_deleted: bool = False) -> dict:
        """List voicemails with metadata, newest first.

        Each has ``folder``: ``"voicemail"``, ``"spam"`` or ``"deleted"``, the
        list the Phone app shows it in, and ``is_spam`` and ``is_deleted``,
        which are separate: a spam voicemail that was deleted is in
        ``"deleted"`` with ``is_spam`` true. ``phone_number`` is the caller's
        number as the backup has it ("" when the caller had no number), and
        ``contact_name`` their name in the address book (the number when they
        aren't in it, "Unknown" when there's no number, as Calls has it).
        Deleted ones are left
        out unless ``include_deleted``. ``counts`` says how many are in each
        list, deleted included either way.

        With ``include_deleted``, recordings that have no row are listed too, in
        ``"deleted"``, and counted there (see the module's docstring): their
        ``recording_only`` is true, and ``date_received`` is "" when it isn't
        known. Every other voicemail has ``recording_only`` false. ``file_date``
        is the date of a recording's file (ISO, UTC), given only for one
        without a ``date_received``; "" otherwise.

        When none are listed, ``voicemails`` is empty and ``empty_reason`` says why:

        - ``"not_in_backup"``: no voicemail.db. Many phones never have one,
          because visual voicemail depends on the carrier.
        - ``"no_records"``: voicemail.db exists but holds none to list.

        A voicemail.db that is listed in the backup but can't be read is an
        ``error``, with no ``empty_reason``. With voicemails from another store,
        ``incomplete`` says so beside them.
        """
        result = self.voicemail_rows(backup)
        if "error" in result:
            return {"voicemails": [], "error": result["error"]}
        if "empty_reason" in result:
            return {"voicemails": [], "empty_reason": result["empty_reason"]}

        rows = result["rows"]
        if include_deleted:
            # By date with the rest; the ones without a date go last
            rows = sorted(rows + self.recordings_without_a_row(backup), key=lambda r: r["date"] or 0, reverse=True)

        counts = {folder: 0 for folder in FOLDERS}
        voicemails = []
        for row in rows:
            counts[row["folder"]] += 1
            if row["folder"] == "deleted" and not include_deleted:
                continue
            transcript = row["transcript"] or read_transcript(backup, row["transcript_file"])
            sender = row["sender"] or ""
            date_ts = int(row["date"]) if row["date"] else 0
            voicemails.append({
                "id": row["id"],
                "phone_number": sender,
                "contact_name": resolve_contact(sender, contacts) or sender or "Unknown",
                "date_received": _iso(date_ts),
                "duration": row["duration"],
                "is_read": bool(row["flags"] & _HEARD),
                "transcript": transcript,
                "folder": row["folder"],
                "is_spam": row["is_spam"],
                "is_deleted": row["is_deleted"],
                "recording_only": row.get("recording_only", False),
                "file_date": _iso(row.get("file_date")) if not date_ts else "",
            })

        if not rows:
            return {"voicemails": [], "empty_reason": "no_records"}
        if not voicemails:  # only deleted ones, not asked for
            return {"voicemails": [], "empty_reason": "no_records", "counts": counts}
        return {"voicemails": voicemails, "counts": counts,
                **({"incomplete": result["incomplete"]} if "incomplete" in result else {})}

    def voicemail_rows(self, backup) -> dict:
        """Every voicemail in every store, matched across stores, newest first.

        Returns ``{"rows": [...]}``, ``{"rows": [], "empty_reason": "not_in_backup"}``
        or ``{"rows": [], "error": ...}``, and ``incomplete`` beside the rows when one of
        several stores couldn't be read. Each row has ``id``, ``sender``,
        ``date`` (Unix seconds), ``duration``, ``flags``, ``folder``,
        ``is_spam``, ``is_deleted``,
        ``transcript_file`` (the path of its ``.transcript`` in the backup, or
        None) and ``transcript`` (voicemail.db's own column, empty on every
        schema seen so far). The transcript file isn't read here, so readers that
        only count voicemails (calls, statistics) don't open a file per voicemail;
        ``read_transcript`` reads one. For readers that count or list
        voicemails, so they agree with the Voicemail list.
        """
        read, error = [], None
        for name, rel in [("", self.VOICEMAIL_DB_PATH), *_account_stores(backup)]:
            path = get_database(backup, rel, domain="HomeDomain")
            if not path:
                if name or _listed(backup, rel):
                    error = error or _LISTED_NOT_READ
                continue
            rows, failure = self._read_with_retries(backup, path, rel)
            if rows is None:
                error = error or f"{_NOT_OPENED} ({failure})"
                continue
            read.append((name, rows))
        if not any(rows for _name, rows in read) and error:
            return {"rows": [], "error": error}
        if not read:
            return {"rows": [], "empty_reason": "not_in_backup"}

        audio = _audio_files(backup)
        transcripts = _transcript_files(backup)
        rows = [_pick(copies, audio, transcripts) for copies in _match_across_stores(read)]
        rows.sort(key=lambda r: r["date"] or 0, reverse=True)
        return {"rows": rows, **({"incomplete": _SOME_NOT_READ} if error else {})}

    def recordings_without_a_row(self, backup) -> list:
        """The recordings in the backup that no voicemail row goes with, as rows like ``voicemail_rows`` gives.

        Every one is ``"deleted"`` and has ``recording_only`` true and ``file_date``
        (Unix seconds or None). ``sender`` and ``date`` are None when they aren't
        known; ``duration`` is then the recording's own length. The ones left are
        read to measure them, so this is for listing voicemails, not for counting
        them: ``voicemail_rows`` leaves them out.

        A store that couldn't be read gives none, since its recordings may well have rows.
        The answer is kept for as long as the backup is open, once every recording could be read.
        """
        if backup in self._without_a_row:
            return [dict(row) for row in self._without_a_row[backup]]
        rows, whole = self._find_recordings_without_a_row(backup)
        if whole:
            self._without_a_row[backup] = rows
        return [dict(row) for row in rows]

    def _find_recordings_without_a_row(self, backup) -> tuple:
        """(rows, whether every store and recording could be read)."""
        files, whole = _recording_files(backup), True
        found, listed = [], []
        for store in sorted({name for name, _ in files}):
            rel = f"{self.VOICEMAIL_DIR}/{store}/voicemail.db" if store else self.VOICEMAIL_DB_PATH
            here = {rowid: f for (name, rowid), f in files.items() if name == store}
            path = get_database(backup, rel, domain="HomeDomain")
            if path:
                rows, _failure = self._read_with_retries(backup, path, rel)
                if rows is None:
                    whole = False
                    continue
                known = {row["ROWID"] for row in rows}
            elif _listed(backup, rel):
                whole = False
                continue
            else:
                known = set()
            listed += [f for rowid, f in here.items() if rowid in known]
            left = {rowid: f for rowid, f in here.items() if rowid not in known}
            if left:
                read = self._left_in_store(backup, store, path, left)
                whole = whole and len(read) == len(left)
                found += read

        # The same recording under another number (a store that was numbered anew) is one voicemail
        sizes = {f["size"] for f in found if f["size"]}
        seen = {_digest(backup, f["path"]) for f in listed if f["size"] in sizes}
        rows = []
        # One with a caller and a date is kept rather than its copy without
        for f in sorted(found, key=lambda f: f["row"]["date"] is None):
            if f["digest"] in seen:
                continue
            seen.add(f["digest"])
            rows.append(f["row"])
        return rows, whole

    def _left_in_store(self, backup, store: str, db_path, left: dict) -> list:
        """One store's recordings without a row: [{"path", "size", "digest", "row"}]."""
        read = {}
        for rowid, f in left.items():
            data = _read_file(backup, f["path"])
            if data:
                read[rowid] = {**f, "digest": hashlib.sha256(data).digest(), "seconds": amr_seconds(data)}
        removed = _removed_rows(backup, db_path, {rowid: f["seconds"] for rowid, f in read.items()})
        transcripts = _transcript_files(backup)
        folder = f"{self.VOICEMAIL_DIR}/{store}" if store else self.VOICEMAIL_DIR
        out = []
        for rowid, f in read.items():
            row = removed.get(rowid) or {}
            flags = row.get("flags") or 0
            transcript = f"{folder}/{rowid}.transcript"
            out.append({**f, "row": {
                "id": f"{store}.{rowid}" if store else rowid,
                "sender": row.get("sender"),
                "date": row.get("date"),
                "duration": row["duration"] if row else round(f["seconds"] or 0),
                # Unheard is a mark the iPhone shows; with no row there's nothing to show it from
                "flags": flags if row else _HEARD,
                "transcript": "",
                "transcript_file": transcript if transcript in transcripts else None,
                "folder": "deleted",
                "is_spam": is_spam(flags),
                "is_deleted": True,
                "recording_only": True,
                "file_date": f["created"] or f["modified"],
            }})
        return out

    def _read_with_retries(self, backup, db_path: str, relative_path: str = VOICEMAIL_DB_PATH):
        """Read a voicemail.db's rows, trying again before giving up. Returns (rows, None) or (None, error).

        The database can be readable one moment and not the next (OE-77: the
        home screen read it, then the list couldn't open it). So a failure is
        tried again with the path looked up afresh, which makes a copy that has
        gone from the temp dir again, and then with the backup's own copy of
        the file opened without its -wal, which may miss the newest voicemails
        but shows the rest.
        """
        try:
            return self._read_rows(db_path, backup, ignore_wal=False), None
        except (sqlite3.Error, OSError) as e:
            error = e
            _log_failure(db_path, False, e)

        tried = {(db_path, False)}
        retries = (
            (get_database(backup, relative_path, domain="HomeDomain"), False),
            (backup.get_file(relative_path, domain="HomeDomain"), True),
        )
        for path, ignore_wal in retries:
            if not path or (path, ignore_wal) in tried:
                continue
            tried.add((path, ignore_wal))
            try:
                return self._read_rows(path, backup, ignore_wal), None
            except (sqlite3.Error, OSError) as e:
                error = e
                _log_failure(path, ignore_wal, e)
        return None, error

    @staticmethod
    def _read_rows(db_path: str, backup, ignore_wal: bool) -> list:
        conn = connect_readonly(db_path, backup, ignore_wal=ignore_wal)
        try:
            conn.row_factory = sqlite3.Row
            # Like every other reader here: sorting or temp tables stay in memory,
            # so a read never needs a file in SQLite's own temp folder.
            conn.execute("PRAGMA temp_store = MEMORY")
            columns = {col["name"] for col in conn.execute("PRAGMA table_info(voicemail)")}
            # A column a schema lacks reads as empty rather than failing the whole list.
            wanted = {"sender": "NULL", "duration": "0", "flags": "0", "trashed_date": "0", "transcript": "''"}
            select = ", ".join(c if c in columns else f"{empty} AS {c}" for c, empty in wanted.items())
            return conn.execute(f"""
                SELECT ROWID, date, {select}
                FROM voicemail
                ORDER BY date DESC
            """).fetchall()
        finally:
            conn.close()

    def get_audio_path(self, backup, voicemail_id) -> str | None:
        """Return the local path to a voicemail's .amr audio file, or None.

        ``voicemail_id`` is an ``id`` from list_voicemails: a ROWID in the main
        store, or ``"<account folder>.<ROWID>"``.
        """
        match = _ID.match(str(voicemail_id).strip())
        if not match:
            return None
        store, rowid = match.groups()
        folder = f"{self.VOICEMAIL_DIR}/{store}" if store else self.VOICEMAIL_DIR
        file_path = backup.get_file(f"{folder}/{rowid}.amr", domain="HomeDomain")
        if file_path and os.path.exists(file_path):
            return file_path
        return None


def read_transcript(backup, relative_path) -> str:
    """The text of a voicemail's ``.transcript`` file, or "" when there's none to read.

    A file that's missing, damaged or holds no text gives "", so one bad
    transcript never stops the list.
    """
    if not relative_path:
        return ""
    try:
        path = backup.get_file(relative_path, domain="HomeDomain")
        if not path or os.path.getsize(path) > _TRANSCRIPT_MAX_BYTES:
            return ""
        with open(path, "rb") as f:
            return transcript_text(f.read())
    except Exception:
        return ""


def transcript_text(data: bytes) -> str:
    """``transcriptionString`` from the bytes of a ``.transcript`` file, or "".

    The file is an NSKeyedArchiver archive whose root is a VMVoicemailTranscript.
    A plain plist with the key at the top is read too.
    """
    try:
        plist = plistlib.loads(data)
    except Exception:
        return ""
    if not isinstance(plist, dict):
        return ""
    if plist.get("$archiver") != "NSKeyedArchiver":
        text = plist.get("transcriptionString")
        return text.strip() if isinstance(text, str) else ""

    objects = plist.get("$objects")
    if not isinstance(objects, list):
        return ""

    def resolve(value):
        if isinstance(value, plistlib.UID):
            # Index 0 is "$null", the archive's nil.
            return objects[value.data] if 0 < value.data < len(objects) else None
        return value

    top = plist.get("$top")
    root = resolve(top.get("root")) if isinstance(top, dict) else None
    if not isinstance(root, dict):
        return ""
    text = resolve(root.get("transcriptionString"))
    if isinstance(text, dict):  # an NSMutableString is archived as an object
        text = resolve(text.get("NS.string"))
    return text.strip() if isinstance(text, str) else ""


def folder_of(flags, trashed_date) -> str:
    """The Phone app's list for a voicemail row: "voicemail", "spam" or "deleted".

    Deleted comes first: a spam voicemail that was deleted is in Deleted.
    ``is_spam`` keeps its spam mark.
    """
    if is_deleted(flags, trashed_date):
        return "deleted"
    if is_spam(flags):
        return "spam"
    return "voicemail"


def is_spam(flags) -> bool:
    """Marked spam (0x80), whichever list it's in now."""
    return bool((flags or 0) & _SPAM)


def is_deleted(flags, trashed_date) -> bool:
    """In Deleted: 0x8, or a trashed_date."""
    return bool(trashed_date or (flags or 0) & _DELETED)


def _listed(backup, relative_path: str) -> bool:
    try:
        return bool(backup.list_files(domain="HomeDomain", path_like=relative_path))
    except Exception:
        return False


def _account_stores(backup) -> list:
    """(folder name, relative path) of each per-account voicemail.db, in name order."""
    try:
        listed = backup.list_files(domain="HomeDomain", path_like="Library/Voicemail/%/voicemail.db")
    except Exception:
        return []
    stores = {}
    for entry in listed:
        match = _ACCOUNT_STORE.match(entry["path"])
        if match:
            stores[match.group(1)] = entry["path"]
    return sorted(stores.items())


def _audio_files(backup) -> set:
    return _files_like(backup, "Library/Voicemail/%.amr")


def _transcript_files(backup) -> set:
    return _files_like(backup, "Library/Voicemail/%.transcript")


def _files_like(backup, pattern: str) -> set:
    try:
        return {e["path"] for e in backup.list_files(domain="HomeDomain", path_like=pattern)}
    except Exception:
        return set()


def _recording_files(backup) -> dict:
    """{(store folder, ROWID): {"path", "size", "created", "modified"}} for every recording.

    Size and dates are None from an accessor that doesn't give details.
    """
    pattern = "Library/Voicemail/%.amr"
    try:
        listed = backup.list_files(domain="HomeDomain", path_like=pattern, details=True)
    except Exception:
        listed = []
    if not listed:  # an accessor without ``details``, or one that couldn't read them
        listed = [{"path": path} for path in sorted(_audio_files(backup))]
    files = {}
    for entry in listed:
        match = _RECORDING.match(entry["path"])
        if match:
            files[(match.group(1) or "", int(match.group(2)))] = {
                "path": entry["path"], "size": entry.get("size"),
                "created": entry.get("created"), "modified": entry.get("modified"),
            }
    return files


def _read_file(backup, relative_path: str) -> bytes:
    try:
        path = backup.get_file(relative_path, domain="HomeDomain")
        if not path:
            return b""
        with open(path, "rb") as f:
            return f.read()
    except Exception:
        return b""


def _digest(backup, relative_path: str) -> bytes:
    return hashlib.sha256(_read_file(backup, relative_path)).digest()


def amr_seconds(data: bytes):
    """How long an AMR recording runs, in seconds, or None if it isn't one or is damaged."""
    if not data.startswith(_AMR_MAGIC):
        return None
    at, frames = len(_AMR_MAGIC), 0
    while at < len(data):
        size = _AMR_FRAME_BYTES.get((data[at] >> 3) & 0x0F)
        if size is None:
            return None
        at += size
        frames += 1
    return frames / _AMR_FRAMES_PER_SECOND


def _removed_rows(backup, db_path, seconds: dict) -> dict:
    """{ROWID: row} from the store's ``deleted`` table for the recordings in ``seconds`` ({ROWID: length or None}).

    The table has the same columns as ``voicemail``, but nothing says a row keeps
    its ROWID when the iPhone moves it there, and the recording is named by the
    old one. The lengths tell: with the same numbering, a row's duration is its
    recording's length. So the rows are used only when at least two recordings can
    be compared and four in five of them agree, and then only the ones that do.
    Two lengths can agree by chance, which is why one alone isn't enough.
    """
    if not db_path:
        return {}
    try:
        conn = connect_readonly(db_path, backup)
        try:
            conn.row_factory = sqlite3.Row
            columns = {col["name"] for col in conn.execute("PRAGMA table_info(deleted)")}
            if not {"date", "sender", "duration"} <= columns:
                return {}
            flags = "flags" if "flags" in columns else "0 AS flags"
            rows = {row["ROWID"]: dict(row) for row in conn.execute(
                f"SELECT ROWID, date, sender, duration, {flags} FROM deleted")}
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}
    compared = {rowid: rows[rowid] for rowid, length in seconds.items()
                if length is not None and rowid in rows and isinstance(rows[rowid]["duration"], (int, float))}
    agree = {rowid: row for rowid, row in compared.items()
             if abs(row["duration"] - seconds[rowid]) <= _SAME_LENGTH_S}
    if len(compared) < 2 or len(agree) * 5 < len(compared) * 4:
        return {}
    return agree


def _iso(seconds) -> str:
    """Unix seconds as ISO 8601 in UTC, or "" for none."""
    return datetime.fromtimestamp(int(seconds), timezone.utc).isoformat() if seconds else ""


def _caller(sender) -> str:
    """A sender as copies are compared: its digits ("+447700900003" and "447700900003" are one caller)."""
    text = "" if sender is None else str(sender)
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits or text.strip().lower()


def _match_across_stores(stores: list) -> list:
    """Group the rows of each store with their copies in other stores.

    ``stores`` is [(name, rows)], the main store ("") first. A copy is a row
    in another store with the same length and caller (by the digits of the
    number, so one without its "+" counts) and a date at most a second off.
    Rows that match within one store stay apart, and each can have its own
    copy in another store.
    """
    groups, by_key = [], {}  # by_key: (date, duration, caller) -> the groups started with that key
    for name, rows in stores:
        for row in rows:
            row = dict(row)
            row["_store"] = name
            date, duration, caller = row["date"], row["duration"], _caller(row["sender"])
            near = (date, date - 1, date + 1) if isinstance(date, int) else (date,)
            group = next((g for d in near for g in by_key.get((d, duration, caller), [])
                          if all(copy["_store"] != name for copy in g)), None)
            if group is not None:
                group.append(row)
                continue
            group = [row]
            groups.append(group)
            by_key.setdefault((date, duration, caller), []).append(group)
    return groups


def _pick(copies: list, audio: set, transcripts: set = frozenset()) -> dict:
    """One row for a voicemail from its copies: the first whose audio is in the backup.

    It's deleted if any copy is, so a deletion recorded in one store counts,
    and spam if any copy is marked spam.
    Its transcript is the chosen copy's, or else any other copy's.
    """
    def beside(row, extension):
        folder = f"Library/Voicemail/{row['_store']}" if row["_store"] else "Library/Voicemail"
        return f"{folder}/{row['ROWID']}.{extension}"

    row = next((r for r in copies if beside(r, "amr") in audio), copies[0])
    transcript_file = next(
        (beside(r, "transcript") for r in [row, *copies] if beside(r, "transcript") in transcripts), None
    )
    spam = any(is_spam(r["flags"]) for r in copies)
    deleted = any(is_deleted(r["flags"], r["trashed_date"]) for r in copies)
    folder = "deleted" if deleted else "spam" if spam else "voicemail"
    return {
        "id": f"{row['_store']}.{row['ROWID']}" if row["_store"] else row["ROWID"],
        "sender": row["sender"],
        "date": row["date"],
        "duration": row["duration"],
        "flags": row["flags"] or 0,
        "transcript": next((r["transcript"] for r in copies if r["transcript"]), ""),
        "transcript_file": transcript_file,
        "folder": folder,
        "is_spam": spam,
        "is_deleted": deleted,
    }


def _log_failure(path: str, ignore_wal: bool, error: Exception) -> None:
    """Say on stderr which file failed and how, so the next report of it says more."""
    def size(p):
        try:
            return os.path.getsize(p)
        except OSError:
            return None

    print(
        f"[voicemail] could not read {path} (size={size(path)}, wal_size={size(path + '-wal')}, "
        f"ignore_wal={ignore_wal}): {type(error).__name__}: {error}",
        file=sys.stderr, flush=True,
    )
