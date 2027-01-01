"""A database that's in the backup but can't be read is never told as one that isn't there.

Contacts, notes and web history gave an empty list for a damaged database, the same as for an iPhone
that had none, so an app on top could only say "not in this backup" to someone whose notes were
there, damaged. Each kind is damaged here as backups get damaged, in an unencrypted backup and an
encrypted one: cut off (a copy that stopped), its start or a page wiped, emptied, missing from the
folder, or a file that isn't let read. Everything is made up.
"""

import os
import sqlite3
import sys
from datetime import datetime, timezone

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device, file_id  # noqa: E402
from ios_backup_core import contacts as contacts_module  # noqa: E402
from ios_backup_core import db  # noqa: E402
from ios_backup_core.backup import DAMAGED_MANIFEST_MESSAGE, open_local_backup  # noqa: E402
from ios_backup_core.contacts import ContactResolver  # noqa: E402
from ios_backup_core.extractors import browser_history, calls, notes  # noqa: E402
from ios_backup_core.extractors.browser_history import BrowserHistoryExtractor  # noqa: E402
from ios_backup_core.extractors.calendar_events import CalendarExtractor  # noqa: E402
from ios_backup_core.extractors.calls import CallExtractor  # noqa: E402
from ios_backup_core.extractors.messages import MessageExtractor  # noqa: E402
from ios_backup_core.extractors.notes import NoteExtractor  # noqa: E402
from ios_backup_core.extractors.podcasts import PodcastExtractor  # noqa: E402
from ios_backup_core.extractors.voice_memos import VoiceMemoExtractor  # noqa: E402
from ios_backup_core.extractors.voicemail import VoicemailExtractor  # noqa: E402

PAGE = 1024
ROWS = 120  # enough for a table of several pages
PASSWORD = "test"

CONTACTS = ("HomeDomain", "Library/AddressBook/AddressBook.sqlitedb")
NOTES = ("AppDomainGroup-group.com.apple.notes", "NoteStore.sqlite")
OLD_NOTES = ("HomeDomain", "Library/Notes/notes.sqlite")
SAFARI = ("HomeDomain", "Library/Safari/History.db")
FIREFOX = ("AppDomainGroup-group.org.mozilla.ios.Firefox", "profile.profile/places.db")
CALLS = ("HomeDomain", "Library/CallHistoryDB/CallHistory.storedata")
TEMPORARY_CALLS = ("HomeDomain", "Library/CallHistoryDB/CallHistoryTemp.storedata")
VOICEMAIL = ("HomeDomain", "Library/Voicemail/voicemail.db")
SECOND_LINE = ("HomeDomain", "Library/Voicemail/A-11111111-2222-3333-4444-555555555555/voicemail.db")

PAD = "x" * 60
SCHEMAS = {
    CONTACTS: ("""
        CREATE TABLE ABPerson (ROWID INTEGER PRIMARY KEY, First TEXT, Last TEXT, Organization TEXT, Department TEXT, Note TEXT);
        CREATE TABLE ABMultiValue (UID INTEGER PRIMARY KEY, record_id INTEGER, property INTEGER, identifier INTEGER,
            label INTEGER, value TEXT);
    """, "INSERT INTO ABPerson VALUES (?1, 'Riley', 'Sample ' || ?1, NULL, NULL, ?2)",
        "INSERT INTO ABMultiValue VALUES (?1, ?1, 3, 0, NULL, '+1555' || (1000000 + ?1))"),
    NOTES: ("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (Z_PK INTEGER PRIMARY KEY, ZTITLE1 TEXT, ZSNIPPET TEXT,
            ZCREATIONDATE3 REAL, ZMODIFICATIONDATE1 REAL);
        CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB);
    """, "INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (?1, 'Note ' || ?1, ?2, 700000000 + ?1, 700000000 + ?1)"),
    OLD_NOTES: ("""
        CREATE TABLE ZNOTE (Z_PK INTEGER PRIMARY KEY, ZTITLE TEXT, ZCREATIONDATE REAL, ZMODIFICATIONDATE REAL);
        CREATE TABLE ZNOTEBODY (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER, ZCONTENT TEXT);
    """, "INSERT INTO ZNOTE VALUES (?1, 'Old note ' || ?1 || ?2, 300000000 + ?1, 300000000 + ?1)"),
    SAFARI: ("""
        CREATE TABLE history_items (id INTEGER PRIMARY KEY, url TEXT, domain_expansion TEXT, visit_count INTEGER);
        CREATE TABLE history_visits (id INTEGER PRIMARY KEY, history_item INTEGER, visit_time REAL, title TEXT);
    """, "INSERT INTO history_items VALUES (?1, 'https://site.example/' || ?1, NULL, 1)",
        "INSERT INTO history_visits VALUES (?1, ?1, 700000000 + 600 * ?1, 'Page ' || ?1 || ?2)"),
    FIREFOX: ("""
        CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT, title TEXT, hidden INTEGER);
        CREATE TABLE moz_historyvisits (id INTEGER PRIMARY KEY, place_id INTEGER, visit_date INTEGER);
    """, "INSERT INTO moz_places VALUES (?1, 'https://fox.example/' || ?1, 'Fox ' || ?1 || ?2, 0)",
        "INSERT INTO moz_historyvisits VALUES (?1, ?1, 1700000000000 + 600000 * ?1)"),
    CALLS: ("""
        CREATE TABLE ZCALLRECORD (Z_PK INTEGER PRIMARY KEY, ZADDRESS TEXT, ZNAME TEXT, ZDATE REAL, ZDURATION REAL,
            ZCALLTYPE INTEGER, ZORIGINATED INTEGER, ZANSWERED INTEGER, ZSERVICE_PROVIDER TEXT);
    """, "INSERT INTO ZCALLRECORD VALUES (?1, '+15550100', ?2, 700000000 + 600 * ?1, 5, 1, 0, 1, 'com.apple.Telephony')"),
    VOICEMAIL: ("""
        CREATE TABLE voicemail (ROWID INTEGER PRIMARY KEY, sender TEXT, date INTEGER, duration INTEGER, flags INTEGER,
            trashed_date INTEGER, token TEXT);
    """, "INSERT INTO voicemail VALUES (?1, '+15550100', 1700000000 + 600 * ?1, 12, 0, 0, ?2)"),
}
SCHEMAS[SECOND_LINE] = tuple(s.replace("1700000000", "1710000000") for s in SCHEMAS[VOICEMAIL])
SCHEMAS[TEMPORARY_CALLS] = SCHEMAS[CALLS]


def _database(tmp_path, which, rows=ROWS) -> bytes:
    schema, *inserts = SCHEMAS[which]
    path = tmp_path / "building.db"
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA page_size = {PAGE}")
    conn.executescript(schema)
    for insert in inserts:
        values = (lambda n: (n, PAD)) if "?2" in insert else (lambda n: (n,))
        conn.executemany(insert, [values(n) for n in range(1, rows + 1)])
    conn.commit()
    conn.close()
    return path.read_bytes()


def _wipe_pages(data: bytes) -> bytes:
    """All but the first page, which has the schema, and the tables' own first pages."""
    start = len(data) // PAGE // 2 * PAGE
    return data[:start] + bytes(PAGE * 2) + data[start + PAGE * 2:]


CONTENT = {
    "its start wiped": lambda data: bytes(100) + data[100:],
    "pages wiped": _wipe_pages,
    "not a database": lambda data: bytes(range(256)) * 64,
    "empty on the iPhone": lambda data: b"",
}
FILE = ("cut in the middle", "emptied", "missing from the folder", "locked")
ENCRYPTED_ENOUGH = ("cut in the middle", "pages wiped", "emptied", "missing from the folder")
CASES = [(None, how) for how in (*CONTENT, *FILE) if how != "empty on the iPhone"] + [(PASSWORD, how) for how in ENCRYPTED_ENOUGH]


@pytest.fixture
def backup(tmp_path):
    """make(files, damaged={which: how}, password, ios) opens a backup folder holding ``files``."""
    opened, unlock = [], []

    def make(*files, damaged=None, password=None, ios="18.5", rows=ROWS):
        damaged = damaged or {}
        device = Device(name="Test iPhone", product_type="iPhone13,1", product_name="iPhone 12 mini",
                        ios=ios, build="22F76", phone_number="+1 555 0100")
        writer = BackupWriter(tmp_path / f"out{len(opened)}", device, datetime(2026, 12, 1, tzinfo=timezone.utc),
                              "17.3", password=password, seed=3)
        for which in files:
            data = _database(tmp_path, which, rows)
            writer.add_file(*which, CONTENT.get(damaged.get(which), lambda d: d)(data))
        folder = writer.finalize()
        for which, how in damaged.items():
            stored = folder / file_id(*which)[:2] / file_id(*which)
            if how == "cut in the middle":
                os.truncate(stored, stored.stat().st_size // 2 // 16 * 16)
            elif how == "emptied":
                os.truncate(stored, 0)
            elif how == "missing from the folder":
                stored.unlink()
            elif how == "locked":
                if os.name == "nt" or os.geteuid() == 0:
                    pytest.skip("a file this user can't read can't be made here")
                stored.chmod(0)
                unlock.append(stored)
        accessor = open_local_backup(str(folder), password=password)
        opened.append(accessor)
        return accessor

    yield make
    for accessor in opened:
        accessor.cleanup()
    for stored in unlock:
        stored.chmod(0o600)


READERS = {
    "contacts": (CONTACTS, lambda b: ContactResolver().list_contacts(b), "contacts", contacts_module),
    "notes": (NOTES, lambda b: NoteExtractor().list_notes(b), "notes", notes),
    "old notes": (OLD_NOTES, lambda b: NoteExtractor().list_notes(b), "notes", notes),
    "Firefox": (FIREFOX, lambda b: BrowserHistoryExtractor().list_browser_history(b), "visits", browser_history),
}


@pytest.mark.parametrize("password, how", CASES)
@pytest.mark.parametrize("kind", READERS)
def test_a_damaged_database_is_an_error_not_an_empty_list(backup, kind, password, how):
    which, read, key, module = READERS[kind]
    result = read(backup(which, damaged={which: how}, password=password))
    assert result[key] == [] and result["error"] == module.UNREADABLE and "incomplete" not in result


@pytest.mark.parametrize("password", [None, PASSWORD])
@pytest.mark.parametrize("kind", READERS)
def test_a_whole_one_and_none_at_all_say_nothing(backup, kind, password):
    which, read, key, _module = READERS[kind]
    for files, rows, listed in (((which,), ROWS, ROWS), ((which,), 0, 0), ((VOICEMAIL,), 1, 0)):
        result = read(backup(*files, password=password, rows=rows))
        assert len(result[key]) == listed and not {"error", "incomplete"} & set(result)


def test_another_ios_versions_layout_is_not_damage(backup, monkeypatch):
    """Firefox keeps browser.db after its history has moved to places.db, without the history's tables."""
    old = (FIREFOX[0], "profile.profile/browser.db")
    monkeypatch.setitem(SCHEMAS, old, ("CREATE TABLE settings (id INTEGER PRIMARY KEY)",))
    result = BrowserHistoryExtractor().list_browser_history(backup(FIREFOX, old))
    assert result["total"] == ROWS and not {"error", "incomplete"} & set(result)
    assert not {"error", "incomplete"} & set(BrowserHistoryExtractor().list_browser_history(backup(old)))


# ── What can still be read is listed ─────────────────────────────────────────

def test_cards_are_listed_without_the_numbers_that_cant_be_read(backup, tmp_path, monkeypatch):
    accessor = backup(CONTACTS)
    path = accessor.get_file(CONTACTS[1])
    conn = sqlite3.connect(path)
    [root] = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'ABMultiValue'").fetchone()
    conn.close()
    with open(path, "r+b") as f:
        f.seek((root - 1) * PAGE)
        f.write(bytes(PAGE))
    result = ContactResolver().list_contacts(accessor)
    assert len(result["contacts"]) == ROWS and result["incomplete"] == contacts_module.SOME_UNREADABLE
    assert "error" not in result


@pytest.mark.parametrize("files, damaged, read, key, module", [
    ((NOTES, OLD_NOTES), NOTES, READERS["notes"][1], "notes", notes),
    ((NOTES, OLD_NOTES), OLD_NOTES, READERS["notes"][1], "notes", notes),
    ((SAFARI, FIREFOX), FIREFOX, READERS["Firefox"][1], "visits", browser_history),
])
@pytest.mark.parametrize("how", ["pages wiped", "missing from the folder"])
def test_the_other_files_rows_are_listed_and_the_rest_told(backup, files, damaged, read, key, module, how):
    result = read(backup(*files, damaged={damaged: how}))
    assert len(result[key]) == ROWS and result["incomplete"] == module.SOME_UNREADABLE and "error" not in result


@pytest.mark.parametrize("damaged, other", [(VOICEMAIL, SECOND_LINE), (SECOND_LINE, VOICEMAIL)])
@pytest.mark.parametrize("how", ["pages wiped", "missing from the folder"])
def test_another_lines_voicemails_are_listed(backup, damaged, other, how):
    result = VoicemailExtractor().list_voicemails(backup(damaged, other, damaged={damaged: how}), {})
    assert len(result["voicemails"]) == ROWS and result["incomplete"].startswith("Some voicemails")
    assert "error" in VoicemailExtractor().list_voicemails(backup(damaged, damaged={damaged: how}), {})


# ── Calls and Safari, which an unencrypted backup leaves out since iOS 13 ────

@pytest.mark.parametrize("ios, password, told", [
    ("18.5", PASSWORD, True), ("12.5.7", None, True), ("18.5", None, False), ("27.2.1", None, False)])
@pytest.mark.parametrize("how", ["pages wiped", "missing from the folder"])
def test_calls_and_safari_by_ios_version(backup, ios, password, told, how):
    accessor = backup(CALLS, SAFARI, damaged={CALLS: how, SAFARI: how}, password=password, ios=ios)
    listed = CallExtractor().list_calls(accessor, {})
    visits = BrowserHistoryExtractor().list_browser_history(accessor)
    if told:
        assert listed["error"] == calls.UNREADABLE and "empty_reason" not in listed
        assert visits["error"] == browser_history.UNREADABLE
    else:
        assert listed["empty_reason"] == "requires_encryption"
        assert "error" not in visits

    accessor = backup(CALLS, VOICEMAIL, damaged={CALLS: how}, password=password, ios=ios)
    listed = CallExtractor().list_calls(accessor, {})
    assert listed["total"] == ROWS  # the ones known from their voicemails
    assert listed.get("incomplete") == (calls.SOME_UNREADABLE if told else None)


def test_the_temporary_call_history_isnt_missed(backup):
    """It holds only calls from before the iPhone is first unlocked."""
    result = CallExtractor().list_calls(
        backup(CALLS, TEMPORARY_CALLS, damaged={TEMPORARY_CALLS: "emptied"}, password=PASSWORD), {})
    assert result["total"] == ROWS and "incomplete" not in result


@pytest.mark.parametrize("mine, other, read, key", [
    # LINE, seen in a public iOS 15 backup: a property list with a database's name
    (CALLS, ("AppDomainGroup-group.com.linecorp.line", "Library/NCXVoIP/u0123456789abcdef_CallHistory.db"),
     lambda b: CallExtractor().list_calls(b, {}), "calls"),
    (NOTES, ("AppDomain-com.example.writer", "Documents/NoteStore.sqlite"), lambda b: NoteExtractor().list_notes(b), "notes"),
])
@pytest.mark.parametrize("its_own", [True, False])
def test_another_apps_file_of_that_name_is_not_the_iphones(backup, monkeypatch, mine, other, read, key, its_own):
    monkeypatch.setitem(SCHEMAS, other, SCHEMAS[mine])
    for damaged in ({other: "not a database"}, {}):  # unreadable, or even laid out alike
        result = read(backup(*([mine] if its_own else []), other, damaged=damaged, password=PASSWORD))
        assert len(result[key]) == (ROWS if its_own else 0) and not {"error", "incomplete"} & set(result)
        if key == "calls" and not its_own:
            assert result["empty_reason"] == "not_in_backup"


# ── An emptied file, which SQLite opens as a database with nothing in it ─────

@pytest.mark.parametrize("which, read", [
    (("HomeDomain", "Library/Calendar/Calendar.sqlitedb"), lambda b: CalendarExtractor().list_events(b)),
    (("AppDomainGroup-group.com.apple.VoiceMemos.shared", "Recordings/CloudRecordings.db"),
     lambda b: VoiceMemoExtractor().list_voice_memos(b)),
    (("AppDomainGroup-243LU875E5.groups.com.apple.podcasts", "Documents/MTLibrary.sqlite"),
     lambda b: PodcastExtractor().list_podcasts(b)),
])
def test_an_emptied_file_is_an_error(backup, monkeypatch, which, read):
    monkeypatch.setitem(SCHEMAS, which, ("CREATE TABLE anything (id INTEGER PRIMARY KEY)",))
    for password in (None, PASSWORD):
        result = read(backup(which, damaged={which: "emptied"}, password=password))
        assert result["error"] and "empty_reason" not in result
        # The backup lists it as empty, so there was nothing in it to lose
        result = read(backup(which, damaged={which: "empty on the iPhone"}, password=password))
        assert result["empty_reason"] == "no_records" and "error" not in result


def test_an_emptied_sms_db_isnt_taken_for_ios_5(backup, monkeypatch):
    which = ("HomeDomain", "Library/SMS/sms.db")
    monkeypatch.setitem(SCHEMAS, which, ("CREATE TABLE message (ROWID INTEGER PRIMARY KEY)",))
    messages = MessageExtractor()
    assert messages.list_conversations(backup(which), {})["empty_reason"] == "unsupported_format"
    emptied = messages.list_conversations(backup(which, damaged={which: "emptied"}), {})
    assert emptied["error"] and "empty_reason" not in emptied


# ── The drive, and the backup's own list of files ────────────────────────────

@pytest.mark.parametrize("kind", READERS)
def test_a_drive_that_fails_a_read_keeps_its_own_words(backup, monkeypatch, kind):
    which, read, _key, module = READERS[kind]
    accessor = backup(which)

    def fails(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    for place in (module, db):
        monkeypatch.setattr(place, "connect_readonly", fails)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        read(accessor)


@pytest.mark.parametrize("password", [None, PASSWORD])
@pytest.mark.parametrize("how", ["its start wiped", "cut", "emptied", "not a database"])
def test_a_damaged_list_of_files_is_said_on_opening(tmp_path, password, how):
    """Without it every kind of data looked as if the iPhone had none."""
    device = Device(name="Test iPhone", product_type="iPhone13,1", product_name="iPhone 12 mini",
                    ios="18.5", build="22F76", phone_number="+1 555 0100")
    writer = BackupWriter(tmp_path / "out", device, datetime(2026, 12, 1, tzinfo=timezone.utc), "17.3",
                          password=password, seed=3)
    writer.add_file(*NOTES, _database(tmp_path, NOTES))
    folder = writer.finalize()
    manifest = folder / "Manifest.db"
    data = manifest.read_bytes()
    manifest.write_bytes({"its start wiped": bytes(112) + data[112:], "cut": data[:len(data) // 2 // 16 * 16],
                          "emptied": b"", "not a database": bytes(range(256)) * 64}[how])
    with pytest.raises(ValueError) as said:
        open_local_backup(str(folder), password=password)
    assert str(said.value) == DAMAGED_MANIFEST_MESSAGE


def test_a_wrong_password_is_still_a_wrong_password(tmp_path):
    device = Device(name="Test iPhone", product_type="iPhone13,1", product_name="iPhone 12 mini",
                    ios="18.5", build="22F76", phone_number="+1 555 0100")
    folder = BackupWriter(tmp_path / "out", device, datetime(2026, 12, 1, tzinfo=timezone.utc), "17.3",
                          password=PASSWORD, seed=3).finalize()
    with pytest.raises(ValueError, match="incorrect passphrase"):
        open_local_backup(str(folder), password="another")


def test_an_accessor_without_a_list_of_files_asks_for_the_database(tmp_path):
    """A stand-in that lists nothing: then there's no telling a missing file from one never there."""
    class Lists:
        def list_files(self, **_which):
            raise RuntimeError("no list")

        def get_file(self, _path, domain="HomeDomain"):
            return None
    assert db.open_database(Lists(), CONTACTS[1]) is None
