"""Calls that look alike are still all listed, and one call in two places is listed once. Every value is made up."""

import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.calls import CallExtractor  # noqa: E402

MAIN = CallExtractor.CALL_HISTORY_PATH
TEMPORARY = "Library/CallHistoryDB/CallHistoryTemp.storedata"
VOICEMAIL = "Library/Voicemail/voicemail.db"
NOON = 800_000_000  # seconds since 2001
UNIX = 978_307_200
ANN, BEN = "+15550100001", "+15550100002"


class _Backup:
    encrypted = True

    def __init__(self, files):
        self.files = files

    def get_file(self, relative_path, domain="HomeDomain"):
        return self.files.get(relative_path)

    def list_files(self, domain=None, path_like=None):
        part = (path_like or "%").strip("%")
        return [{"path": p, "domain": "HomeDomain", "hash": p} for p in self.files if part in p]


def _history(path, calls):
    """calls: (row number, number, date, seconds)"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE ZCALLRECORD (Z_PK INTEGER PRIMARY KEY, ZADDRESS, ZDATE REAL, ZDURATION REAL,"
                 " ZCALLTYPE INTEGER, ZORIGINATED INTEGER, ZANSWERED INTEGER)")
    conn.executemany("INSERT INTO ZCALLRECORD VALUES (?, ?, ?, ?, 1, 0, 1)", calls)
    conn.commit()
    conn.close()
    return str(path)


def _voicemail(path, rows):
    """rows: (ROWID, date, sender, seconds)"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE voicemail (ROWID INTEGER PRIMARY KEY, date INTEGER, sender TEXT, duration INTEGER,"
                 " flags INTEGER, trashed_date INTEGER)")
    conn.executemany("INSERT INTO voicemail VALUES (?, ?, ?, ?, 1, 0)", rows)
    conn.commit()
    conn.close()
    return str(path)


def _listed(files):
    """{(number, seconds since noon): id}; no two calls share an id."""
    result = CallExtractor().list_calls(_Backup(files), {})
    calls = result["calls"]
    assert result["total"] == len(calls) == len({str(c["call_id"]) for c in calls})
    from datetime import datetime
    return sorted((c["address"], round(datetime.fromisoformat(c["date"]).timestamp() - UNIX - NOON), c["call_id"]) for c in calls)


def test_calls_with_one_row_number_in_two_databases_are_two_calls(tmp_path):
    # Calls before the iPhone is first unlocked go into a temporary database, which numbers its own from 1
    files = {MAIN: _history(tmp_path / "a", [(1, ANN, NOON, 30.0), (2, BEN, NOON + 50, 9.0)]),
             TEMPORARY: _history(tmp_path / "b", [(1, BEN, NOON + 900, 12.0), (3, ANN, NOON + 950, 4.0)])}
    assert _listed(files) == [(ANN, 0, 1), (ANN, 950, 3), (BEN, 50, 2), (BEN, 900, "db2_1")]


def test_a_call_in_two_databases_is_one_call(tmp_path):
    calls = [(1, ANN, NOON + 0.25, 30.0), (2, BEN, NOON + 50, 9.0)]
    moved = [(7, BEN.encode(), NOON + 50, 9.0)]  # under another number, and its caller kept as bytes
    files = {MAIN: _history(tmp_path / "a", calls), "Library/CallHistoryDB/Copy.storedata": _history(tmp_path / "b", calls),
             TEMPORARY: _history(tmp_path / "c", moved)}
    assert _listed(files) == [(ANN, 0, 1), (BEN, 50, 2)]


def test_alike_calls_in_one_database_are_all_listed(tmp_path):
    files = {MAIN: _history(tmp_path / "a", [(1, ANN, NOON, 0.0), (2, ANN, NOON, 0.0), (3, ANN, NOON + 1, 0.0)])}
    assert [call_id for _, _, call_id in _listed(files)] == [1, 2, 3]


def test_two_voicemails_from_one_caller_in_a_minute_are_two_calls(tmp_path):
    # Cut off, and called straight back. No call history for them: it keeps only the latest calls
    start = NOON + UNIX - (NOON + UNIX) % 60
    files = {VOICEMAIL: _voicemail(tmp_path / "v", [(1, start + 2, ANN, 5), (2, start + 48, ANN, 21)])}
    assert [call_id for _, _, call_id in _listed(files)] == ["vm_1", "vm_2"]


def test_voicemails_in_a_minute_from_callers_without_a_number_are_two_calls(tmp_path):
    start = NOON + UNIX - (NOON + UNIX) % 60
    files = {VOICEMAIL: _voicemail(tmp_path / "v", [(1, start + 2, None, 5), (2, start + 48, "", 21)])}
    assert [call_id for _, _, call_id in _listed(files)] == ["vm_1", "vm_2"]


def test_a_voicemail_whose_call_is_listed_adds_no_call(tmp_path):
    start = NOON + UNIX - (NOON + UNIX) % 60
    files = {MAIN: _history(tmp_path / "a", [(1, ANN, start - UNIX + 5, 0.0)]),
             VOICEMAIL: _voicemail(tmp_path / "v", [(1, start + 30, ANN, 9)])}
    assert [call_id for _, _, call_id in _listed(files)] == [1]
