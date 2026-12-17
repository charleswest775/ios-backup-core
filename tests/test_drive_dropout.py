"""A backup whose drive drops out for a moment reads again once it's back (in-app report OE-337).

Messages keeps sms.db open between calls, and an unencrypted backup keeps
Manifest.db open. When the drive a backup is on goes away and comes back
(unplugged, asleep, a network share that dropped), a query on such a
connection fails with "disk I/O error", and it went on failing so until the
backup was opened again: every conversation said just "disk I/O error". Now a
connection that fails so is closed, and while the backup's folder is there the
read is tried once more on a new one.

Each test puts in the cache a connection that fails the way a real one does
once its file handle is gone. Renaming the backup's folder away stands in for
the drive being unplugged.
"""

import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device  # noqa: E402
from ios_backup_core import db  # noqa: E402
from ios_backup_core.backup import open_local_backup  # noqa: E402
from ios_backup_core.extractors import messages as messages_module  # noqa: E402
from ios_backup_core.extractors.messages import MessageExtractor  # noqa: E402

SMS_DB = "Library/SMS/sms.db"
SCHEMA = Path(ROOT).resolve() / "backupgen" / "schemas" / "ios-26.5" / "sms.db.json"
CONTACTS = {"+15550001111": "Karin"}
CHAT = 1
PHOTO = "Library/SMS/Attachments/ab/11/at_0_PHOTO/IMG_0002.JPG"


class _DeadConnection:
    """A connection whose drive went away: every query fails with "disk I/O error"."""

    def __init__(self, error: str = "disk I/O error"):
        self.error = error
        self.closed = False

    def execute(self, *args, **kwargs):
        raise sqlite3.OperationalError(self.error)

    def cursor(self):
        raise sqlite3.OperationalError(self.error)

    def close(self):
        self.closed = True


def _sms_db(path: Path) -> bytes:
    """An iOS 26.5 sms.db with one chat with Karin: three messages, the second a photo."""
    conn = sqlite3.connect(path)
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    for obj in schema["objects"]:
        if obj["type"] == "table" and not obj["name"].startswith("sqlite_"):
            conn.execute(obj["sql"])

    def insert(table: str, **values):
        columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        row = {k: v for k, v in values.items() if k in columns}
        conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                     list(row.values()))

    insert("handle", ROWID=1, id="+15550001111", service="iMessage")
    insert("chat", ROWID=CHAT, guid="iMessage;-;+15550001111", chat_identifier="+15550001111",
           service_name="iMessage", style=45, display_name="")
    insert("chat_handle_join", chat_id=CHAT, handle_id=1)
    for rowid, text in ((1, "Are you on the train?"), (2, None), (3, "See you at six")):
        date = rowid * 1_000_000_000_000
        insert("message", ROWID=rowid, guid=f"guid-{rowid}", text=text, date=date, is_from_me=rowid % 2,
               handle_id=1, service="iMessage", cache_has_attachments=int(text is None))
        insert("chat_message_join", chat_id=CHAT, message_id=rowid, message_date=date)
    insert("attachment", ROWID=20, guid="at_0_PHOTO", original_guid="at_0_PHOTO", filename="~/" + PHOTO, mime_type="image/jpeg",
           transfer_name="IMG_0002.JPG", total_bytes=4)
    insert("message_attachment_join", message_id=2, attachment_id=20)
    conn.commit()
    conn.close()
    return path.read_bytes()


@pytest.fixture
def backup_dir(tmp_path) -> Path:
    """An unencrypted backup holding that sms.db and the photo."""
    device = Device(name="Test iPhone", product_type="iPhone15,4", product_name="iPhone 15",
                    ios="17.3", build="21D50", phone_number="+44 7700 900001")
    writer = BackupWriter(tmp_path / "out", device, datetime(2026, 12, 1, tzinfo=timezone.utc),
                          "17.3", seed=1)
    writer.add_file("HomeDomain", SMS_DB, _sms_db(tmp_path / "sms.db"))
    writer.add_file("MediaDomain", PHOTO, b"\xff\xd8\xff\xd9")
    return writer.finalize()


@pytest.fixture
def backup(backup_dir):
    accessor = open_local_backup(str(backup_dir))
    yield accessor
    accessor.cleanup()


class _Unplugged:
    """Takes the backup's folder away (as an unplugged drive does) until put back."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.away = folder.with_name(folder.name + "-away")

    def __enter__(self):
        os.rename(self.folder, self.away)
        return self

    def __exit__(self, *exc):
        os.rename(self.away, self.folder)


def _let_go(backup) -> None:
    """Close the backup's real Manifest.db connection, so its folder can be renamed on Windows.

    Windows won't rename a folder with a file open in it. A drive that really goes
    away goes whatever is open, so this is only for the rename standing in for it.
    """
    backup._close_manifest_conn()


READS = {
    "list_conversations": lambda x, b: x.list_conversations(b, CONTACTS),
    "get_messages": lambda x, b: x.get_messages(b, CHAT, CONTACTS),
    "get_message_offset": lambda x, b: x.get_message_offset(b, CHAT, 1),
    "list_chat_media": lambda x, b: x.list_chat_media(b, CHAT, CONTACTS),
    "search_messages": lambda x, b: x.search_messages(b, "six", CONTACTS),
}


def _fresh(read, backup):
    extractor = MessageExtractor()
    try:
        return read(extractor, backup)
    finally:
        extractor.close()


# ── is_io_error ───────────────────────────────────────────────────────────────

def test_is_io_error():
    assert db.is_io_error(sqlite3.OperationalError("disk I/O error"))
    assert not db.is_io_error(sqlite3.OperationalError("no such table: message"))
    assert not db.is_io_error(sqlite3.OperationalError("database is locked"))
    assert not db.is_io_error(sqlite3.DatabaseError("database disk image is malformed"))
    assert not db.is_io_error(OSError(5, "Input/output error"))


@pytest.mark.parametrize("code, io", [(10, True), (266, True), (522, True), (5, False), (14, False)])
def test_is_io_error_reads_the_sqlite_code(code, io):
    """Python 3.11+ gives SQLite's (extended) code: SQLITE_IOERR, _IOERR_READ and _IOERR_SHORT_READ are I/O;
    SQLITE_BUSY and SQLITE_CANTOPEN aren't."""
    error = sqlite3.OperationalError("some words")
    error.sqlite_errorcode = code
    assert db.is_io_error(error) is io


# ── Messages: the cached sms.db connection ────────────────────────────────────

def test_the_sms_db_connection_is_cached(backup):
    """What the rest of this file is about: one connection, kept between calls."""
    extractor = MessageExtractor()
    try:
        extractor.get_messages(backup, CHAT, CONTACTS)
        conn = extractor._connections[backup.get_database(SMS_DB)]
        extractor.list_conversations(backup, CONTACTS)
        assert extractor._connections[backup.get_database(SMS_DB)] is conn
    finally:
        extractor.close()


@pytest.mark.parametrize("name", READS)
def test_a_read_after_the_drive_came_back_opens_sms_db_again(backup, name, capfd):
    read = READS[name]
    expected = _fresh(read, backup)
    assert "error" not in expected
    db_path = backup.get_database(SMS_DB)
    extractor = MessageExtractor()
    try:
        extractor._connections[db_path] = dead = _DeadConnection()
        assert read(extractor, backup) == expected
        assert dead.closed
        assert isinstance(extractor._connections[db_path], sqlite3.Connection)
        assert read(extractor, backup) == expected  # and goes on working
    finally:
        extractor.close()
    assert "reading again on new connections" in capfd.readouterr().err


def test_a_read_as_the_drive_goes_fails_and_lets_go(backup, backup_dir):
    """No second try while the drive is away: the error goes to the app, which says the folder is gone.

    The dead connection is closed, so once the drive is back the next read opens a new one.
    """
    expected = _fresh(READS["get_messages"], backup)
    db_path = backup.get_database(SMS_DB)
    _let_go(backup)
    unplugged = _Unplugged(backup_dir)

    class _DriveGoing(_DeadConnection):
        queries = 0

        def execute(self, *args, **kwargs):
            self.queries += 1
            unplugged.__enter__()
            raise sqlite3.OperationalError(self.error)

    extractor = MessageExtractor()
    try:
        extractor._connections[db_path] = dead = _DriveGoing()
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            extractor.get_messages(backup, CHAT, CONTACTS)
        assert dead.queries == 1
        assert dead.closed
        assert db_path not in extractor._connections
        unplugged.__exit__()
        assert extractor.get_messages(backup, CHAT, CONTACTS) == expected
    finally:
        extractor.close()
        if unplugged.away.exists():
            unplugged.__exit__()


def test_while_the_folder_is_away_sms_db_isnt_found(backup, backup_dir):
    """How it was before this fix too: the app's own check says the folder's gone before it gets here."""
    extractor = MessageExtractor()
    try:
        extractor._connections[backup.get_database(SMS_DB)] = _DeadConnection()
        _let_go(backup)
        with _Unplugged(backup_dir):
            assert extractor.get_messages(backup, CHAT, CONTACTS)["error"] == "sms.db not found"
    finally:
        extractor.close()


def _failing_connect(tries: list):
    """connect_readonly on a drive that keeps failing reads: its first query fails (it closes the connection)."""
    def connect(db_path, backup=None, ignore_wal=False):
        tries.append(db_path)
        raise sqlite3.OperationalError("disk I/O error")
    return connect


def test_it_tries_only_once_more(backup, monkeypatch):
    """A drive that keeps failing reads: the error after one more try, and no connection kept."""
    db_path = backup.get_database(SMS_DB)
    tries = []
    monkeypatch.setattr(messages_module, "connect_readonly", _failing_connect(tries))
    extractor = MessageExtractor()
    extractor._connections[db_path] = dead = _DeadConnection()
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        extractor.get_messages(backup, CHAT, CONTACTS)
    assert dead.closed
    assert tries == [db_path]
    assert extractor._connections == {}


def test_other_errors_are_not_tried_again(backup):
    """Only an I/O error means the connection lost its file; anything else is raised as it was."""
    db_path = backup.get_database(SMS_DB)
    extractor = MessageExtractor()
    extractor._connections[db_path] = odd = _DeadConnection("no such table: message")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        extractor.get_messages(backup, CHAT, CONTACTS)
    assert not odd.closed
    assert extractor._connections[db_path] is odd
    extractor._connections.clear()


def test_close_lets_go_of_a_connection_that_wont_close_cleanly(backup):
    class _WontClose(_DeadConnection):
        def close(self):
            self.closed = True
            raise sqlite3.OperationalError("disk I/O error")

    extractor = MessageExtractor()
    extractor._connections["a"] = first = _WontClose()
    extractor._connections["b"] = second = _DeadConnection()
    extractor.close()
    assert first.closed and second.closed
    assert extractor._connections == {}


def test_an_accessor_without_a_folder_is_tried_again(backup):
    """An accessor that names no folder (a test double, another library's) gets the second try."""
    class _NoFolder:
        def __init__(self, inner):
            self._inner = inner

        def get_database(self, relative_path, domain="HomeDomain"):
            return self._inner.get_database(relative_path, domain)

    wrapped = _NoFolder(backup)
    extractor = MessageExtractor()
    try:
        extractor._connections[backup.get_database(SMS_DB)] = _DeadConnection()
        assert extractor.get_message_offset(wrapped, CHAT, 1) == {"offset": 2, "found": True}
    finally:
        extractor.close()


# ── The backup: the cached Manifest.db connection ─────────────────────────────

def test_a_lookup_after_the_drive_came_back_opens_manifest_db_again(backup, backup_dir, capfd):
    assert backup._get_manifest_conn() is not None
    backup._manifest_conn = dead = _DeadConnection()
    path = backup.get_file(PHOTO, "MediaDomain")
    assert path and Path(path).read_bytes() == b"\xff\xd8\xff\xd9"
    assert dead.closed
    assert isinstance(backup._manifest_conn, sqlite3.Connection)
    assert "looking up again on a new connection" in capfd.readouterr().err


def test_a_lookup_while_the_folder_is_away_is_not_remembered_as_missing(backup, backup_dir):
    """Before, the photo stayed "not in this backup" until the backup was opened again."""
    backup._manifest_conn = dead = _DeadConnection()
    with _Unplugged(backup_dir):
        assert backup.get_file(PHOTO, "MediaDomain") is None
        assert dead.closed
        assert backup._manifest_conn is None
    assert backup.get_file(PHOTO, "MediaDomain")


@pytest.mark.parametrize("manifest_open", [
    False,
    # Manifest.db still answers (its pages were read before), but the file isn't in the folder.
    pytest.param(True, marks=pytest.mark.skipif(os.name == "nt", reason="Windows can't rename a folder with a file open in it")),
])
def test_a_file_looked_for_while_the_folder_is_away_is_found_once_it_is_back(backup, backup_dir, manifest_open):
    assert backup.get_file(SMS_DB)  # Manifest.db open and read
    if not manifest_open:
        _let_go(backup)
    with _Unplugged(backup_dir):
        assert backup.get_file(PHOTO, "MediaDomain") is None
    assert backup.get_file(PHOTO, "MediaDomain")


def test_a_file_the_backup_lacks_is_still_remembered(backup):
    assert backup.get_file("Library/Nothing/here.db") is None
    assert backup._file_cache["HomeDomain:Library/Nothing/here.db"] is None


def test_manifest_db_failing_again_says_none(backup, monkeypatch):
    tries = []
    backup._manifest_conn = dead = _DeadConnection()
    monkeypatch.setattr("ios_backup_core.backup.connect_readonly", _failing_connect(tries))
    assert backup._lookup_file_hash(PHOTO, "MediaDomain") is None
    assert dead.closed
    assert len(tries) == 1
    assert backup._manifest_conn is None


def test_manifest_db_other_errors_are_not_tried_again(backup):
    backup._manifest_conn = odd = _DeadConnection("no such table: Files")
    assert backup._lookup_file_hash(PHOTO, "MediaDomain") is None
    assert not odd.closed
    assert backup._manifest_conn is odd
    backup._manifest_conn = None
