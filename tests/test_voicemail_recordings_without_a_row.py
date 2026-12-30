"""Recordings in the backup that voicemail.db has no row for (OE-389).

They still play, so they're listed, in Deleted. Who left one and when are given only when the
``deleted`` table's rows can be shown to be the recordings' own. Every value below is made up.
"""

import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.voicemail import VoicemailExtractor, amr_seconds  # noqa: E402

FOLDER = "Library/Voicemail"
MAIN = f"{FOLDER}/voicemail.db"
ACCOUNT = "A-0B1C2D3E-4F50-4A6B-8C7D-9E0F1A2B3C4D"
ACCOUNT_DB = f"{FOLDER}/{ACCOUNT}/voicemail.db"
LIVE = 0x240001
SPAM = 0x240080


class _Backup:
    """Accessor stub: ``files`` maps relative paths to local files."""

    encrypted = False

    def __init__(self, files):
        self.files = dict(files)

    def get_file(self, relative_path, domain="HomeDomain"):
        return self.files.get(relative_path)

    def list_files(self, domain=None, path_like=None):
        pattern = ".*".join(re.escape(p) for p in (path_like or "%").split("%"))
        return [{"hash": "", "domain": "HomeDomain", "path": p}
                for p in self.files if re.fullmatch(pattern, p, re.IGNORECASE)]


def _store(path, rows):
    """rows: (ROWID, remote_uid, date, sender, duration, flags, trashed_date)"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE voicemail (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, remote_uid INTEGER, date INTEGER, "
                 "sender TEXT, duration INTEGER, flags INTEGER, trashed_date INTEGER)")
    conn.executemany("INSERT INTO voicemail (ROWID, remote_uid, date, sender, duration, flags, trashed_date) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return str(path)


def _amr(seconds, fill=0):
    """AMR-NB at 12.2 kbit/s, ``seconds`` long; ``fill`` makes one recording different from another."""
    return b"#!AMR\n" + (bytes([0x3C]) + bytes([fill]) * 31) * int(50 * seconds)


class _Detailed(_Backup):
    """As the real accessor: list_files gives sizes and dates when asked."""

    dates = {}

    def list_files(self, domain=None, path_like=None, details=False):
        entries = super().list_files(domain, path_like)
        if details:
            for e in entries:
                e.update(size=os.path.getsize(self.files[e["path"]]), created=self.dates.get(e["path"]),
                         modified=None)
        return entries


def _recordings(tmp_path, folder, recordings):
    files = {}
    for rowid, data in recordings.items():
        local = tmp_path / "audio" / folder.replace("/", "_") / f"{rowid}.amr"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
        files[f"{folder}/{rowid}.amr"] = str(local)
    return files


def _deleted_table(db, rows):
    """rows: (ROWID, date, sender, duration, flags)"""
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE deleted (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, remote_uid INTEGER, date INTEGER, "
                 "token TEXT, sender TEXT, callback_num TEXT, duration INTEGER, expiration INTEGER, "
                 "trashed_date INTEGER, flags INTEGER, receiver TEXT, label TEXT, uuid TEXT)")
    conn.executemany("INSERT INTO deleted (ROWID, date, sender, duration, flags) VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def _main(tmp_path):
    return _store(tmp_path / "main" / "voicemail.db", [(9, 1, 1_700_000_000, "+15550000009", 9, LIVE, 0)])


def _all(backup, contacts=None):
    result = VoicemailExtractor().list_voicemails(backup, contacts or {}, include_deleted=True)
    assert "error" not in result, result.get("error")
    return result


def _left(backup, contacts=None):
    return {v["id"]: v for v in _all(backup, contacts)["voicemails"] if v["recording_only"]}


def test_they_are_listed_in_deleted_with_their_own_length_and_play(tmp_path):
    backup = _Detailed({MAIN: _main(tmp_path), **_recordings(tmp_path, FOLDER, {9: _amr(9), 4: _amr(31, 1)})})
    backup.dates = {f"{FOLDER}/4.amr": 1_650_000_000}
    result = _all(backup)
    assert [v["id"] for v in result["voicemails"]] == [9, 4]  # no date: after the ones with one
    assert result["counts"] == {"voicemail": 1, "spam": 0, "deleted": 1}
    left = result["voicemails"][1]
    assert (left["folder"], left["is_deleted"], left["duration"]) == ("deleted", True, 31)
    assert (left["contact_name"], left["phone_number"], left["date_received"]) == ("Unknown", "", "")
    assert left["file_date"] == "2022-04-15T05:20:00+00:00"
    assert result["voicemails"][0]["recording_only"] is False and result["voicemails"][0]["file_date"] == ""
    assert VoicemailExtractor().get_audio_path(backup, 4) == backup.files[f"{FOLDER}/4.amr"]


def test_readers_that_count_or_leave_deleted_out_are_unchanged(tmp_path):
    backup = _Detailed({MAIN: _main(tmp_path), **_recordings(tmp_path, FOLDER, {9: _amr(9), 4: _amr(31, 1)})})
    result = VoicemailExtractor().list_voicemails(backup, {})
    assert [v["id"] for v in result["voicemails"]] == [9]
    assert result["counts"] == {"voicemail": 1, "spam": 0, "deleted": 0}
    assert [r["id"] for r in VoicemailExtractor().voicemail_rows(backup)["rows"]] == [9]


def test_the_deleted_table_says_who_and_when_once_the_lengths_agree(tmp_path):
    db = _main(tmp_path)
    _deleted_table(db, [(3, 1_600_000_000, "+15550000003", 12, LIVE), (4, 1_610_000_000, "+15550000004", 31, SPAM),
                        (5, 1_620_000_000, "+15550000005", 40, LIVE)])  # no recording: not listed
    backup = _Detailed({MAIN: db, **_recordings(tmp_path, FOLDER, {9: _amr(9), 3: _amr(12.6, 1), 4: _amr(30.2, 2)})})
    left = _left(backup, {"+15550000003": "Dentist"})
    assert sorted(left) == [3, 4]
    assert (left[3]["contact_name"], left[3]["phone_number"]) == ("Dentist", "+15550000003")
    assert left[3]["date_received"] == "2020-09-13T12:26:40+00:00" and left[3]["file_date"] == ""
    assert (left[4]["is_spam"], left[4]["folder"], left[4]["duration"]) == (True, "deleted", 31)


def test_rows_numbered_differently_name_no_one(tmp_path):
    """The same numbers, but the lengths don't match: not these recordings' rows, even where one does by chance."""
    db = _main(tmp_path)
    _deleted_table(db, [(2, 1_600_000_000, "+15550000003", 12, LIVE), (3, 1_610_000_000, "+15550000004", 55, LIVE),
                        (4, 1_620_000_000, "+15550000005", 90, LIVE)])
    backup = _Detailed({MAIN: db, **_recordings(tmp_path, FOLDER, {2: _amr(12, 1), 3: _amr(20, 2), 4: _amr(33, 3)})})
    left = _left(backup)
    assert sorted(left) == [2, 3, 4]
    assert {(v["phone_number"], v["date_received"]) for v in left.values()} == {("", "")}


def test_one_agreeing_length_is_not_enough(tmp_path):
    db = _main(tmp_path)
    _deleted_table(db, [(4, 1_610_000_000, "+15550000004", 31, LIVE)])
    left = _left(_Detailed({MAIN: db, **_recordings(tmp_path, FOLDER, {4: _amr(31, 1)})}))
    assert (left[4]["phone_number"], left[4]["date_received"]) == ("", "")


def test_only_the_rows_that_agree_are_used(tmp_path):
    db = _main(tmp_path)
    _deleted_table(db, [(n, 1_600_000_000 + n, f"+1555000000{n}", 10 * n, LIVE) for n in range(1, 6)])
    lengths = {1: 10, 2: 20, 3: 30, 4: 40, 5: 5}  # 5's row says 50 seconds
    backup = _Detailed({MAIN: db, **_recordings(tmp_path, FOLDER, {n: _amr(s, n) for n, s in lengths.items()})})
    left = _left(backup)
    assert [left[n]["phone_number"] for n in range(1, 6)] == \
        ["+15550000001", "+15550000002", "+15550000003", "+15550000004", ""]
    assert left[5]["duration"] == 5


def test_a_copy_of_a_listed_recording_is_not_listed_again(tmp_path):
    account = _store(tmp_path / "account" / "voicemail.db", [(1, 7, 1_700_000_000, "+15550000009", 9, LIVE, 0)])
    backup = _Detailed({
        MAIN: _main(tmp_path), ACCOUNT_DB: account,
        **_recordings(tmp_path, FOLDER, {9: _amr(9), 2: _amr(9), 4: _amr(31, 1)}),        # 2 is 9 again
        **_recordings(tmp_path, f"{FOLDER}/{ACCOUNT}", {1: _amr(9), 6: _amr(31, 1), 8: _amr(5, 2)}),  # 6 is 4 again
    })
    assert sorted(map(str, _left(backup))) == ["4", f"{ACCOUNT}.8"]
    assert VoicemailExtractor().get_audio_path(backup, f"{ACCOUNT}.8")


def test_recordings_are_listed_when_no_row_is_left(tmp_path):
    db = _store(tmp_path / "main" / "voicemail.db", [])
    result = _all(_Detailed({MAIN: db, **_recordings(tmp_path, FOLDER, {4: _amr(31)})}))
    assert [v["id"] for v in result["voicemails"]] == [4] and "empty_reason" not in result


def test_a_store_that_cannot_be_read_claims_none(tmp_path):
    broken = tmp_path / "account.db"
    broken.write_bytes(b"not a database" * 100)
    backup = _Detailed({MAIN: _main(tmp_path), ACCOUNT_DB: str(broken),
                        **_recordings(tmp_path, f"{FOLDER}/{ACCOUNT}", {1: _amr(9)})})
    assert _left(backup) == {}


def test_an_accessor_without_details_still_lists_them(tmp_path):
    backup = _Backup({MAIN: _main(tmp_path), **_recordings(tmp_path, FOLDER, {9: _amr(9), 4: _amr(31, 1)})})
    assert list(_left(backup)) == [4] and _left(backup)[4]["file_date"] == ""


def test_they_are_read_once_while_the_backup_is_open(tmp_path):
    class Counting(_Detailed):
        asked = 0

        def get_file(self, relative_path, domain="HomeDomain"):
            self.asked += relative_path.endswith("4.amr")
            return super().get_file(relative_path, domain)

    files = {MAIN: _main(tmp_path), **_recordings(tmp_path, FOLDER, {9: _amr(9), 4: _amr(31, 1)})}
    backup, extractor = Counting(files), VoicemailExtractor()
    first = extractor.list_voicemails(backup, {}, include_deleted=True)
    assert backup.asked == 1
    assert extractor.list_voicemails(backup, {}, include_deleted=True) == first and backup.asked == 1
    # One that couldn't be read is tried again, not taken for gone
    unreadable = _Unreadable(files)
    assert extractor.recordings_without_a_row(unreadable) == []
    unreadable.broken = False
    assert len(extractor.recordings_without_a_row(unreadable)) == 1


class _Unreadable(_Backup):
    """The recordings can't be read while ``broken``."""

    broken = True

    def get_file(self, relative_path, domain="HomeDomain"):
        return None if self.broken and relative_path.endswith(".amr") else super().get_file(relative_path, domain)


def test_other_files_are_not_voicemails(tmp_path):
    greeting = tmp_path / "Greeting.amr"
    greeting.write_bytes(_amr(4))
    empty = tmp_path / "7.amr"
    empty.write_bytes(b"")
    backup = _Detailed({MAIN: _main(tmp_path), f"{FOLDER}/Greeting.amr": str(greeting), f"{FOLDER}/7.amr": str(empty)})
    assert _left(backup) == {}


def test_amr_seconds():
    assert amr_seconds(_amr(12)) == 12
    assert amr_seconds(b"#!AMR\n" + bytes([0x7C]) * 50 + bytes([0x44]) + bytes(5)) == 51 / 50  # no-data and silence frames
    assert amr_seconds(b"caff") is None and amr_seconds(b"#!AMR\n" + bytes([0x4C, 0, 0])) is None
