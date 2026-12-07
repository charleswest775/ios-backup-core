"""Call history that is in the backup but can't be read as a database.

Apple leaves call history out of unencrypted backups. Up to iOS 26 the file
was simply absent; an unencrypted iOS 27 backup can list it and hold content
that isn't a SQLite database. list_calls used to hand SQLite's own message
("file is not a database") to the app, which showed it as the error. Now:

- unencrypted: ``empty_reason`` "requires_encryption" with its advice, as for
  a backup without the file;
- encrypted: a plain-words ``error`` with no ``empty_reason``.

All data is made up: the "call history" is junk bytes.
"""

import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device  # noqa: E402
from ios_backup_core.backup import open_local_backup  # noqa: E402
from ios_backup_core.extractors.calls import REQUIRES_ENCRYPTION, UNREADABLE, CallExtractor  # noqa: E402

CALL_DB = "Library/CallHistoryDB/CallHistory.storedata"
VOICEMAIL_DB = "Library/Voicemail/voicemail.db"
# Not a database: what a reader gets from a file whose content is protected.
JUNK = bytes(range(256)) * 64


class _FakeBackup:
    """``files`` maps paths to local files; ``unreadable`` paths are listed but not in the folder."""

    def __init__(self, files=None, encrypted=False, unreadable=()):
        self.files = dict(files or {})
        self.encrypted = encrypted
        self.unreadable = set(unreadable)

    def get_file(self, relative_path, domain="HomeDomain"):
        return self.files.get(relative_path)

    def list_files(self, domain=None, path_like=None):
        paths = [*self.files, *self.unreadable]
        if path_like:
            pattern = ".*".join(re.escape(p) for p in path_like.split("%"))
            paths = [p for p in paths if re.fullmatch(pattern, p, re.IGNORECASE)]
        return [{"hash": p, "domain": "HomeDomain", "path": p} for p in paths]


def _junk(tmp_path, name="CallHistory.storedata", data=JUNK):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def _voicemail_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE voicemail (ROWID INTEGER PRIMARY KEY, sender TEXT, date INTEGER,"
                 " duration INTEGER, flags INTEGER, trashed_date INTEGER, token TEXT)")
    conn.execute("INSERT INTO voicemail VALUES (1, '+15550100', 1700000000, 12, 0, 0, '')")
    conn.commit()
    conn.close()
    return str(path)


def _list(backup):
    return CallExtractor().list_calls(backup, contacts={})


def _no_sqlite_words(result):
    text = " ".join(str(v) for v in result.values()).lower()
    assert "not a database" not in text and "sqlite" not in text and "malformed" not in text


@pytest.mark.parametrize("data", [JUNK, b"", b"SQLite format 3\x00" + b"\xff" * 4000])
def test_unencrypted_junk_call_history_advises_encryption(tmp_path, data, capsys):
    result = _list(_FakeBackup({CALL_DB: _junk(tmp_path, data=data)}, encrypted=False))
    assert result["calls"] == [] and result["total"] == 0
    assert result["empty_reason"] == "requires_encryption"
    assert result["error"] == REQUIRES_ENCRYPTION
    _no_sqlite_words(result)
    # The log says what was there (size, header), never its content.
    assert "[calls] could not read call history" in capsys.readouterr().err


def test_encrypted_junk_call_history_is_a_plain_error(tmp_path):
    result = _list(_FakeBackup({CALL_DB: _junk(tmp_path)}, encrypted=True))
    assert result["calls"] == [] and result["total"] == 0
    assert result["error"] == UNREADABLE
    assert "empty_reason" not in result
    _no_sqlite_words(result)


def test_unencrypted_listed_but_missing_from_the_folder_advises_encryption():
    result = _list(_FakeBackup(encrypted=False, unreadable=[CALL_DB]))
    assert result["empty_reason"] == "requires_encryption"
    assert result["error"] == REQUIRES_ENCRYPTION


def test_encrypted_listed_but_missing_from_the_folder_is_a_plain_error():
    result = _list(_FakeBackup(encrypted=True, unreadable=[CALL_DB]))
    assert result == {"calls": [], "total": 0, "offset": 0, "limit": 200, "error": UNREADABLE}


def test_damage_found_while_reading_the_calls_is_an_error_not_no_records(tmp_path):
    """A readable schema whose table data is damaged used to read as "no calls"."""
    path = tmp_path / "CallHistory.storedata"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA page_size = 1024")
    conn.execute("CREATE TABLE ZCALLRECORD (Z_PK INTEGER PRIMARY KEY, ZADDRESS TEXT, ZNAME TEXT, ZDATE REAL,"
                 " ZDURATION REAL, ZCALLTYPE INTEGER, ZORIGINATED INTEGER, ZANSWERED INTEGER,"
                 " ZSERVICE_PROVIDER TEXT, ZIS_VIDEO INTEGER)")
    conn.executemany("INSERT INTO ZCALLRECORD VALUES (?, ?, ?, ?, 1, 1, 0, 1, 'com.apple.Telephony', 0)",
                     [(pk, "+15550100", "x" * 200, 700000000.0 + pk) for pk in range(1, 300)])
    conn.commit()
    conn.close()
    data = bytearray(path.read_bytes())
    data[1024 * 5:1024 * 9] = b"\xff" * 4096  # table pages, not the schema on page 1
    path.write_bytes(bytes(data))
    result = _list(_FakeBackup({CALL_DB: str(path)}, encrypted=True))
    assert result["calls"] == [] and result["error"] == UNREADABLE
    assert "empty_reason" not in result


def test_a_database_without_a_call_table_still_holds_no_calls(tmp_path):
    path = tmp_path / "CallHistory.storedata"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE Z_METADATA (Z_VERSION INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    for encrypted in (False, True):
        result = _list(_FakeBackup({CALL_DB: str(path)}, encrypted=encrypted))
        assert result["empty_reason"] == "no_records" and "error" not in result


def test_voicemails_still_listed_beside_unreadable_call_history(tmp_path):
    backup = _FakeBackup({CALL_DB: _junk(tmp_path), VOICEMAIL_DB: _voicemail_db(tmp_path / "voicemail.db")},
                         encrypted=False)
    result = _list(backup)
    assert [c["call_id"] for c in result["calls"]] == ["vm_1"]
    assert "error" not in result and "empty_reason" not in result


def test_a_readable_second_copy_still_gives_its_calls(tmp_path):
    good = tmp_path / "good.storedata"
    conn = sqlite3.connect(good)
    conn.execute("CREATE TABLE ZCALLRECORD (Z_PK INTEGER PRIMARY KEY, ZADDRESS TEXT, ZDATE REAL, ZDURATION REAL,"
                 " ZCALLTYPE INTEGER, ZORIGINATED INTEGER, ZANSWERED INTEGER, ZSERVICE_PROVIDER TEXT)")
    conn.execute("INSERT INTO ZCALLRECORD VALUES (1, '+15550100', 700000000.0, 42.0, 1, 0, 1, 'com.apple.Telephony')")
    conn.commit()
    conn.close()
    backup = _FakeBackup({CALL_DB: _junk(tmp_path), "Library/CallHistoryDB/CallHistoryTemp.storedata": str(good)},
                         encrypted=False)
    result = _list(backup)
    assert [c["call_id"] for c in result["calls"]] == [1]
    assert "error" not in result


# ---------------------------------------------------------------------------
# Through a real backup folder, unencrypted and encrypted
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("password", [None, "pw"])
def test_junk_call_history_in_a_real_backup(tmp_path, password):
    device = Device(name="Test iPhone", product_type="iPhone13,1", product_name="iPhone 12 mini",
                    ios="27.2.1", build="25C100", phone_number="+1 555 0100")
    writer = BackupWriter(tmp_path / "out", device, datetime(2026, 12, 1, tzinfo=timezone.utc),
                          "17.3", password=password, seed=3)
    writer.add_file("HomeDomain", CALL_DB, JUNK)
    backup_dir = writer.finalize()
    accessor = open_local_backup(str(backup_dir), password=password)
    try:
        result = _list(accessor)
    finally:
        accessor.cleanup()
    assert result["calls"] == []
    _no_sqlite_words(result)
    if password is None:
        assert result["empty_reason"] == "requires_encryption" and result["error"] == REQUIRES_ENCRYPTION
    else:
        assert result["error"] == UNREADABLE and "empty_reason" not in result
