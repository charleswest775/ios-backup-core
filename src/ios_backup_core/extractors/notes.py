"""
Notes extraction from NoteStore.sqlite.

Extracted from openextract/python/notes.py:NoteExtractor.
Changes:
  - export_notes() removed — UI concern
  - apple_date_to_iso import replaced with ios_backup_core.timestamps.apple_to_iso
  - _extract_pb_strings() replaced with import from ios_backup_core.protobuf
"""

import gzip
import plistlib
import sqlite3
import sys
from html.parser import HTMLParser

from ios_backup_core.db import connect_readonly, get_database, is_io_error, is_listed, is_other_apps, is_other_layout
from ios_backup_core.protobuf import (
    WIRE_LEN,
    ProtobufError,
    all_fields,
    extract_protobuf_strings,
    field_int,
    field_text,
    parse_fields,
    sub_message,
)
from ios_backup_core.timestamps import apple_to_iso

UNREADABLE = "Notes are in this backup but could not be read. The backup may be incomplete or damaged."
SOME_UNREADABLE = "Some notes could not be read. The backup may be incomplete or damaged."

# Core Data numbers attribute columns per entity, and the numbering moves between
# releases: iOS 15 keeps a note's creation date in ZCREATIONDATE3, while older
# releases use ZCREATIONDATE1 or ZCREATIONDATE. A note row only has the note
# entity's columns set, so COALESCE over whichever columns exist finds it.
_NOTE_CREATED_COLUMNS = ("ZCREATIONDATE3", "ZCREATIONDATE2", "ZCREATIONDATE1", "ZCREATIONDATE")
_NOTE_MODIFIED_COLUMNS = ("ZMODIFICATIONDATE1", "ZMODIFICATIONDATE")

# A shared note or folder keeps its iCloud share in ZSERVERSHAREDATA (ZSERVERSHARE
# on iOS 11): a CKShare written with NSKeyedArchiver, its system fields at the top
# of the archive. "Participants" lists everyone on the share, each a
# CKShareParticipant whose UserIdentity has the email address or phone number the
# share went to (LookupInfo), a name (NameComponents) and a CloudKit user record
# name (UserRecordID). The phone's owner is one of them, under CloudKit's
# placeholder for the current user or the record name on their Notes account
# (ZUSERRECORDNAME).
_SHARE_COLUMNS = ("ZSERVERSHAREDATA", "ZSERVERSHARE")
_CURRENT_USER_RECORD = "__defaultOwner__"  # CKCurrentUserDefaultName

# A deleted note sits in the account's Recently Deleted folder for 30 days before
# the iPhone removes it. That folder is a folder row with ZFOLDERTYPE 1 (0 is an
# ordinary folder, 3 a smart folder), and a note in it can also have
# ZMARKEDFORDELETION set. Either one makes the note deleted.
_TRASH_FOLDER_TYPE = 1

# The folder every account begins with, for notes put in no other. It can't be renamed
# or removed, its ZIDENTIFIER begins like this ("DefaultFolder-CloudKit",
# "DefaultFolder-LocalAccount"), and its name follows the iPhone's language.
_STANDARD_FOLDER = "DefaultFolder"


def share_participants(blob, own_record_names=frozenset()) -> list:
    """Who a CKShare archive says it's shared with, besides the phone's owner.

    Each is {"name", "email", "phone"}, any of them None. An archive that can't
    be read gives []: a note is still a note when its sharing can't be told.
    """
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return []
    try:
        archive = plistlib.loads(bytes(blob))
    except Exception:
        return []
    if not isinstance(archive, dict) or not isinstance(archive.get("$objects"), list):
        return []
    objects = archive["$objects"]
    top = archive.get("$top") if isinstance(archive.get("$top"), dict) else {}

    def deref(value):
        """One step through the archive: a UID is the object it points at; "$null" is None."""
        if isinstance(value, plistlib.UID):
            value = objects[value.data] if 0 <= value.data < len(objects) else None
        return None if value == "$null" else value

    def field(obj, key):
        return deref(obj.get(key)) if isinstance(obj, dict) else None

    def text(obj, key):
        value = field(obj, key)
        return value.strip() or None if isinstance(value, str) else None

    participants = deref(top.get("Participants"))
    if participants is None:
        participants = field(deref(top.get("root")), "Participants")
    found = []
    for item in field(participants, "NS.objects") or []:
        identity = field(deref(item), "UserIdentity")
        if not isinstance(identity, dict):
            continue
        record = text(field(identity, "UserRecordID"), "RecordName")
        if record and (record == _CURRENT_USER_RECORD or record in own_record_names):
            continue
        lookup = field(identity, "LookupInfo")
        names = field(identity, "NameComponents")
        # NSPersonNameComponents keeps its parts one level down, in NS.nameComponentsPrivate
        names = field(names, "NS.nameComponentsPrivate") or names
        name = " ".join(p for p in (text(names, "NS.givenName"), text(names, "NS.familyName")) if p) \
            or text(names, "NS.nickname")
        person = {"name": name or None, "email": text(lookup, "EmailAddress"), "phone": text(lookup, "PhoneNumber")}
        if any(person.values()) and person not in found:
            found.append(person)
    return found


# A picture, drawing, scan, table or file in a note is one U+FFFC (the object
# replacement character) in its text. The attribute run over it (field 5 of the
# Note) carries the attachment's info in field 12: its identifier (1), the
# ZIDENTIFIER of its ZICCLOUDSYNCINGOBJECT row, and its type UTI (2).
_ATTACHMENT_CHAR = "\ufffc"
_RUN_LENGTH, _RUN_ATTACHMENT = 1, 12
_ATTACHMENT_ID, _ATTACHMENT_UTI = 1, 2

# What stands in a note's text for each kind of attachment: by its type UTI,
# then by the start of it. Anything else is an "[Attachment]".
_ATTACHMENT_WORDS = {
    "com.apple.notes.gallery": "[Scanned document]",
    "com.apple.paper.doc.scan": "[Scanned document]",
    "com.apple.notes.table": "[Table]",
    "com.apple.paper": "[Drawing]",
    "com.apple.drawing": "[Drawing]",
    "com.apple.drawing.2": "[Drawing]",
    "public.url": "[Link]",
    "com.adobe.pdf": "[PDF]",
    "public.vcard": "[Contact card]",
    "com.compuserve.gif": "[Picture]",
    "com.apple.quicktime-movie": "[Video]",
    "public.mpeg-4": "[Video]",
    "public.mpeg-4-audio": "[Audio recording]",
    "com.apple.m4a-audio": "[Audio recording]",
    "public.mp3": "[Audio recording]",
}
_ATTACHMENT_PREFIXES = (
    ("public.jpeg", "[Picture]"), ("public.png", "[Picture]"), ("public.heic", "[Picture]"),
    ("public.heif", "[Picture]"), ("public.tiff", "[Picture]"), ("public.image", "[Picture]"),
    ("public.movie", "[Video]"), ("public.video", "[Video]"), ("public.audio", "[Audio recording]"),
)
# Hashtags, mentions and the like (iOS 15 and later) are attachments too, but
# show text: the attachment row's ZALTTEXT, such as "#holiday".
_INLINE_TEXT_UTI = "com.apple.notes.inlinetextattachment."


def attachment_marker(uti, alt_text=None) -> str:
    """The words that stand for an attachment in a note's text, by its type UTI.

    An inline text attachment (a hashtag or mention) is its own text, or nothing
    when that isn't known.
    """
    uti = uti if isinstance(uti, str) else ""
    if uti.startswith(_INLINE_TEXT_UTI):
        return alt_text or ""
    if uti in _ATTACHMENT_WORDS:
        return _ATTACHMENT_WORDS[uti]
    for prefix, word in _ATTACHMENT_PREFIXES:
        if uti.startswith(prefix):
            return word
    return "[Attachment]"


def _attachments_by_offset(note) -> dict:
    """{UTF-16 offset in the text: (identifier, UTI)} for each attribute run that is an attachment."""
    found = {}
    offset = 0
    for raw in all_fields(note, 5, WIRE_LEN):
        try:
            run = parse_fields(raw)
        except ProtobufError:
            return found
        info = sub_message(run, _RUN_ATTACHMENT)
        if info is not None:
            found[offset] = (field_text(info, _ATTACHMENT_ID), field_text(info, _ATTACHMENT_UTI))
        offset += field_int(run, _RUN_LENGTH) or 0
    return found


def note_text(proto: bytes, alt_texts=None):
    """A note's text from its unzipped ZICNOTEDATA.ZDATA, or None when it can't be read.

    The text is field 2 of the Note (field 3) in the Document (field 2), as
    apple_cloud_notes_parser reads it. Searching every string in the data for
    the longest one finds the same text, except in a note whose text has fewer
    than three letters, such as one that's only a number: that search skips
    those as noise, and the note came back blank.

    Each attachment's U+FFFC becomes words for it ("[Picture]", "[Drawing]"...,
    see attachment_marker), so the text never shows a stray symbol where a
    picture was. ``alt_texts`` is {attachment identifier: ZALTTEXT}, the text a
    hashtag or mention shows.
    """
    try:
        document = sub_message(parse_fields(proto), 2)
    except ProtobufError:
        return None
    note = sub_message(document, 3) if document else None
    text = field_text(note, 2) if note else None
    if not text or _ATTACHMENT_CHAR not in text:
        return text
    attachments = _attachments_by_offset(note)
    alt_texts = alt_texts or {}
    parts = []
    offset = 0  # attribute runs count UTF-16 units
    for ch in text:
        if ch == _ATTACHMENT_CHAR:
            identifier, uti = attachments.get(offset, (None, None))
            parts.append(attachment_marker(uti, alt_texts.get(identifier)))
        else:
            parts.append(ch)
        offset += 2 if ord(ch) > 0xFFFF else 1
    return "".join(parts)


class _HtmlText(HTMLParser):
    """Plain text from the HTML a notes.sqlite note body is (iOS 4 to 8)."""

    _BREAKS = {"br", "div", "p", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}
    _SKIP = {"style", "script", "head", "title"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list = []
        self._skipping = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skipping += 1
        elif tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self._skipping = max(0, self._skipping - 1)

    def handle_data(self, data):
        if not self._skipping:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    """The text of a note body stored as HTML, one line per block (div, p, br...)."""
    parser = _HtmlText()
    parser.feed(markup)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).replace("\xa0", " ").split("\n")]
    text = "\n".join(lines)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


def _coalesce_present(columns: set, candidates: tuple) -> str:
    present = [f"n.{c}" for c in candidates if c in columns]
    if not present:
        return "NULL"
    return present[0] if len(present) == 1 else f"COALESCE({', '.join(present)})"


class NoteExtractor:
    """Extracts notes from iOS backups."""

    NOTES_DB_PATH = "Library/Notes/notes.sqlite"

    def list_notes(self, backup) -> dict:
        """List all notes with content, newest change first.

        Notes can be in two files, and a backup can have both: NoteStore.sqlite
        (iOS 9 and later) and notes.sqlite (iOS 8 and earlier). iOS 9 leaves an
        account's notes in notes.sqlite until that account is upgraded, so one
        account's notes can be in notes.sqlite while others are in NoteStore.
        Both are listed. A note keeps its row number as its note_id; when both
        files have notes, those from notes.sqlite get "legacy_" in front so no
        two notes share an id.

        Each note has ``is_deleted``: True for one in the iPhone's Recently
        Deleted folder, which the iPhone's Notes app keeps apart from the others.
        Each note also has ``is_locked``: True for one locked in Notes with a
        password or the passcode. Its title is listed, but its text is encrypted,
        so its body is empty.
        ``folder`` is the name of the folder a note is in, or None: for the standard
        "Notes" folder, which says nothing about a note, for one in Recently Deleted,
        and where the iPhone kept none (notes.sqlite).

        Notes that are in the backup but can't be read are an ``error``. When one of the two
        files can be read and the other can't, ``incomplete`` says so beside the notes.
        """
        lost = []  # the files that couldn't be read

        def read(parse, path: str, domain: str) -> list:
            try:
                db_path = get_database(backup, path, domain=domain)
                if db_path:
                    return parse(db_path, backup)
                if is_listed(backup, path, domain):
                    lost.append(path)
            except Exception as e:
                if is_io_error(e):
                    raise  # the drive's trouble, which can pass: the caller has words for it
                if not is_other_layout(e):
                    print(f"[notes] could not read {path}: {e}", file=sys.stderr, flush=True)
                    lost.append(path)
            return []

        notes = self._notestore_notes(backup, read)
        legacy = read(self._parse_legacy_notes, self.NOTES_DB_PATH, "HomeDomain")
        if notes and legacy:
            for note in legacy:
                note["note_id"] = f"legacy_{note['note_id']}"
        notes = notes + legacy
        notes.sort(key=lambda n: n["modified"] or "", reverse=True)
        if lost:
            return {"notes": notes, "incomplete": SOME_UNREADABLE} if notes else {"notes": [], "error": UNREADABLE}
        return {"notes": notes}

    def _notestore_notes(self, backup, read) -> list:
        """The notes in NoteStore.sqlite (iOS 9 and later), or [] when it has none."""
        listed = [(f["path"], f["domain"]) for f in backup.list_files(path_like="%NoteStore.sqlite")
                  if not is_other_apps(f["domain"])]
        # When the file list can't be searched, try where iOS 11 and later keep it
        for path, domain in listed or [("NoteStore.sqlite", "AppDomainGroup-group.com.apple.notes")]:
            notes = read(self._parse_notestore, path, domain)
            if notes:
                return notes
        return []

    def _parse_legacy_notes(self, db_path: str, backup=None) -> list:
        """Parse Library/Notes/notes.sqlite, the notes of iOS 8 and earlier."""
        notes = self._parse_coredata_notes(db_path, backup)
        if notes:
            return notes
        notes = []
        conn = connect_readonly(db_path, backup)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA cache_size = -10000")
            conn.execute("PRAGMA temp_store = MEMORY")

            rows = conn.execute("""
                SELECT
                    n.ROWID,
                    n.creation_date,
                    n.modification_date,
                    n.title,
                    nb.data AS body_data
                FROM note n
                LEFT JOIN note_bodies nb ON nb.note_id = n.ROWID
                ORDER BY n.modification_date DESC
            """).fetchall()

            for row in rows:
                body = ""
                if row["body_data"]:
                    if isinstance(row["body_data"], bytes):
                        body = row["body_data"].decode("utf-8", errors="replace")
                    else:
                        body = str(row["body_data"])

                notes.append({
                    "note_id": row["ROWID"],
                    "title": row["title"] or "Untitled",
                    "body": body[:5000],
                    "created": apple_to_iso(row["creation_date"]),
                    "modified": apple_to_iso(row["modification_date"]),
                    "shared_with": [],
                    "is_deleted": False,
                    "is_locked": False,
                    "folder": None,
                })
        finally:
            conn.close()

        return notes

    def _parse_coredata_notes(self, db_path: str, backup=None) -> list:
        """notes.sqlite from iOS 4 to 8: ZNOTE rows, each with an HTML body in ZNOTEBODY.

        iOS 9 moved notes to NoteStore.sqlite, but keeps notes.sqlite for
        notes in accounts that weren't upgraded.
        """
        notes = []
        conn = connect_readonly(db_path, backup)
        try:
            conn.row_factory = sqlite3.Row
            columns = {r[1] for r in conn.execute("PRAGMA table_info(ZNOTE)")}
            if not columns:
                return notes
            deleted = "COALESCE(n.ZDELETEDFLAG, 0) = 0" if "ZDELETEDFLAG" in columns else "1"
            rows = conn.execute(f"""
                SELECT n.Z_PK, n.ZTITLE AS title, n.ZCREATIONDATE AS created,
                       n.ZMODIFICATIONDATE AS modified, b.ZCONTENT AS content
                FROM ZNOTE n
                LEFT JOIN ZNOTEBODY b ON b.ZOWNER = n.Z_PK
                WHERE {deleted}
                ORDER BY n.ZMODIFICATIONDATE DESC
            """).fetchall()
            for row in rows:
                content = row["content"]
                if isinstance(content, bytes):
                    content = content.decode("utf-8", errors="replace")
                notes.append({
                    "note_id": row["Z_PK"],
                    "title": row["title"] or "Untitled",
                    "body": html_to_text(content or ""),
                    "created": apple_to_iso(row["created"]),
                    "modified": apple_to_iso(row["modified"]),
                    "shared_with": [],
                    "is_deleted": False,
                    "is_locked": False,
                    "folder": None,
                })
        finally:
            conn.close()
        return notes

    def _parse_notestore(self, db_path: str, backup=None) -> list:
        """Parse the newer NoteStore.sqlite format (iOS 11+). Raises sqlite3.Error when it can't be read."""
        notes = []
        conn = connect_readonly(db_path, backup)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA cache_size = -10000")
            conn.execute("PRAGMA temp_store = MEMORY")

            columns = {r[1] for r in conn.execute("PRAGMA table_info(ZICCLOUDSYNCINGOBJECT)")}
            created = _coalesce_present(columns, _NOTE_CREATED_COLUMNS)
            modified = _coalesce_present(columns, _NOTE_MODIFIED_COLUMNS)
            # A note's share is on its own row, or on its folder's when the folder is shared
            share_column = next((c for c in _SHARE_COLUMNS if c in columns), None)
            note_share = f"n.{share_column}" if share_column else "NULL"
            folder_share = f"f.{share_column}" if share_column and "ZFOLDER" in columns else "NULL"
            folder_join = "LEFT JOIN ZICCLOUDSYNCINGOBJECT f ON f.Z_PK = n.ZFOLDER" if "ZFOLDER" in columns else ""
            deleted_if = []
            if folder_join and "ZFOLDERTYPE" in columns:
                deleted_if.append(f"f.ZFOLDERTYPE = {_TRASH_FOLDER_TYPE}")
            if "ZMARKEDFORDELETION" in columns:
                deleted_if.append("n.ZMARKEDFORDELETION = 1")
            deleted = f"COALESCE({' OR '.join(deleted_if)}, 0)" if deleted_if else "0"
            folder = "f.ZTITLE2" if folder_join and "ZTITLE2" in columns else "NULL"
            folder_id = "f.ZIDENTIFIER" if folder_join and "ZIDENTIFIER" in columns else "NULL"
            # A note locked in Notes (iOS 9.3+) keeps its title, but its text is encrypted with
            # the note's password (or, since iOS 16, the iPhone's passcode), so a backup can't show it
            locked = "COALESCE(n.ZISPASSWORDPROTECTED, 0)" if "ZISPASSWORDPROTECTED" in columns else "0"
            own_records = frozenset()
            if share_column and "ZUSERRECORDNAME" in columns:
                own_records = frozenset(
                    r[0] for r in conn.execute(
                        "SELECT ZUSERRECORDNAME FROM ZICCLOUDSYNCINGOBJECT WHERE ZUSERRECORDNAME IS NOT NULL"
                    )
                )
            # The text a hashtag or mention in a note shows is on its attachment row
            alt_texts = {}
            if "ZALTTEXT" in columns and "ZIDENTIFIER" in columns:
                alt_texts = dict(conn.execute(
                    "SELECT ZIDENTIFIER, ZALTTEXT FROM ZICCLOUDSYNCINGOBJECT"
                    " WHERE ZALTTEXT IS NOT NULL AND ZIDENTIFIER IS NOT NULL"
                ).fetchall())
            rows = conn.execute(f"""
                SELECT
                    n.Z_PK,
                    n.ZTITLE1 AS title,
                    {created} AS created,
                    {modified} AS modified,
                    n.ZSNIPPET AS snippet,
                    nd.ZDATA AS body_data,
                    {note_share} AS note_share,
                    {folder_share} AS folder_share,
                    {deleted} AS deleted,
                    {folder} AS folder,
                    {folder_id} AS folder_id,
                    {locked} AS locked
                FROM ZICCLOUDSYNCINGOBJECT n
                LEFT JOIN ZICNOTEDATA nd ON nd.ZNOTE = n.Z_PK
                {folder_join}
                WHERE n.ZTITLE1 IS NOT NULL
                ORDER BY modified DESC
            """).fetchall()

            for row in rows:
                is_locked = bool(row["locked"])
                body = "" if is_locked else row["snippet"] or ""
                if row["body_data"] and not is_locked:
                    data = row["body_data"]
                    idx = data.find(b'\x1f\x8b\x08')
                    if idx != -1:
                        try:
                            decompressed = gzip.decompress(data[idx:])
                            text = note_text(decompressed, alt_texts)
                            if text is None:
                                pb_strings = extract_protobuf_strings(decompressed)
                                text = max(pb_strings, key=len) if pb_strings else ""
                            if len(text) > len(body):
                                body = text.strip()
                        except Exception:
                            pass

                shared_with = share_participants(row["note_share"], own_records)
                for person in share_participants(row["folder_share"], own_records):
                    if person not in shared_with:
                        shared_with.append(person)

                folder_name = str(row["folder"] or "").strip()
                standard = folder_name == "Notes" or str(row["folder_id"] or "").startswith(_STANDARD_FOLDER)

                notes.append({
                    "note_id": row["Z_PK"],
                    "title": row["title"] or "Untitled",
                    # The whole text: a cut at 20,000 characters lost the end of long notes from
                    # every save without a word (in-app report OE-286)
                    "body": body,
                    "created": apple_to_iso(row["created"]),
                    "modified": apple_to_iso(row["modified"]),
                    "shared_with": shared_with,
                    "is_deleted": bool(row["deleted"]),
                    "is_locked": is_locked,
                    "folder": None if standard or row["deleted"] else folder_name or None,
                })
        finally:
            conn.close()

        return notes
