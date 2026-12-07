"""get_messages pages a conversation by date, not by ROWID.

A phone that downloads its history from Messages in iCloud gives the messages
ROWIDs in the order they arrived, which isn't the order they were sent. Paging
by ROWID then opened such a chat on old messages, and a day's messages could be
split between a page on screen and one not loaded yet. get_message_offset counts
in the same order, so a chat opened at a message lands on it.

Each case runs on three kinds of sms.db: one whose chat_message_join keeps each
message's date (iOS 11+, the quick way), one without that column (older), and
one whose join dates disagree with the messages' own (paged by message.date).
"""

import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.messages import MessageExtractor
from ios_backup_core.timestamps import iso_to_apple

CHAT = 1
OTHER_CHAT = 2
KINDS = ["join_dates", "no_join_dates", "stale_join_dates"]


class _FakeBackup:
    def __init__(self, sms_path: str):
        self._sms_path = sms_path

    def get_file(self, relative_path: str, domain: str = None):
        return self._sms_path if relative_path == "Library/SMS/sms.db" else None


def _ns(day: int, hour: int = 12) -> int:
    return int(iso_to_apple(f"2024-05-{day:02d}T{hour:02d}:00:00+00:00", nanoseconds=True))


def _build(path: str, kind: str, messages: list, duplicate_joins: bool = False) -> None:
    """messages: (rowid, chat_id, date, text). duplicate_joins joins each message twice (no primary key)."""
    conn = sqlite3.connect(path)
    if kind == "no_join_dates":
        join = "CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER)"
    elif duplicate_joins:
        join = "CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER, message_date INTEGER DEFAULT 0)"
    else:
        join = ("CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER, message_date INTEGER DEFAULT 0, "
                "PRIMARY KEY (chat_id, message_id))")
    conn.executescript(f"""
        CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT, uncanonicalized_id TEXT);
        CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER);
        CREATE TABLE message (
            ROWID INTEGER PRIMARY KEY, text TEXT, date INTEGER, is_from_me INTEGER,
            handle_id INTEGER, cache_has_attachments INTEGER, associated_message_type INTEGER
        );
        {join};
        INSERT INTO handle (ROWID, id) VALUES (1, '+15555550142');
        INSERT INTO chat_handle_join VALUES (1, 1), (2, 1);
    """)
    for rowid, chat_id, date, text in messages:
        if not conn.execute("SELECT 1 FROM message WHERE ROWID = ?", (rowid,)).fetchone():
            conn.execute("INSERT INTO message VALUES (?, ?, ?, 0, 1, 0, 0)", (rowid, text, date))
        for _ in range(2 if duplicate_joins else 1):
            if kind == "no_join_dates":
                conn.execute("INSERT INTO chat_message_join VALUES (?, ?)", (chat_id, rowid))
            else:
                join_date = 0 if kind == "stale_join_dates" else date
                conn.execute("INSERT INTO chat_message_join VALUES (?, ?, ?)", (chat_id, rowid, join_date))
    conn.commit()
    conn.close()


def _downloaded_newest_first(days: int = 12) -> list:
    """Chat 1 has one message a day; the newest got the lowest ROWID. Chat 2 sits in between."""
    rows = [(100 + (days - day), CHAT, _ns(day), f"day {day}") for day in range(1, days + 1)]
    rows += [(200 + day, OTHER_CHAT, _ns(day, 13), f"other {day}") for day in range(1, days + 1)]
    return rows


@pytest.fixture
def make(tmp_path):
    extractors = []

    def build(kind: str, messages: list, **options):
        path = str(tmp_path / f"sms-{len(extractors)}.db")
        _build(path, kind, messages, **options)
        extractor = MessageExtractor()
        extractors.append(extractor)
        return extractor, _FakeBackup(path)

    yield build
    for extractor in extractors:
        extractor.close()  # Windows can't delete sms.db while it is open


def _texts(page):
    return [m["text"] for m in page["messages"]]


def _walk(extractor, backup, chat_id=CHAT, limit=5, **dates):
    """Every page in the order the app loads them (newest page first), each oldest first."""
    pages, offset = [], 0
    while True:
        page = extractor.get_messages(backup, chat_id, {}, offset=offset, limit=limit, **dates)
        if not page["messages"]:
            return pages
        pages.append(page)
        offset = page["next_offset"]


@pytest.mark.parametrize("kind", KINDS)
class TestPageOrder:
    def test_first_page_is_the_newest_messages(self, make, kind):
        extractor, backup = make(kind, _downloaded_newest_first())
        page = extractor.get_messages(backup, CHAT, {}, offset=0, limit=3)
        assert _texts(page) == ["day 10", "day 11", "day 12"]
        assert page["total"] == 12

    def test_walking_the_pages_reads_every_message_once_in_date_order(self, make, kind):
        extractor, backup = make(kind, _downloaded_newest_first())
        pages = _walk(extractor, backup, limit=5)
        read = [text for page in reversed(pages) for text in _texts(page)]
        assert read == [f"day {d}" for d in range(1, 13)]

    def test_messages_with_the_same_date_go_by_rowid(self, make, kind):
        same = _ns(3)
        extractor, backup = make(kind, [(7, CHAT, same, "b"), (5, CHAT, same, "a"), (9, CHAT, _ns(1), "first")])
        assert _texts(extractor.get_messages(backup, CHAT, {}, offset=0, limit=10)) == ["first", "a", "b"]
        assert _texts(extractor.get_messages(backup, CHAT, {}, offset=0, limit=1)) == ["b"]
        assert _texts(extractor.get_messages(backup, CHAT, {}, offset=1, limit=1)) == ["a"]

    def test_seconds_dates_read_before_nanosecond_dates(self, make, kind):
        # Written before the phone moved to nanoseconds (iOS 10 and older), with a higher ROWID
        seconds = int(iso_to_apple("2016-03-01T12:00:00+00:00"))
        extractor, backup = make(kind, [(1, CHAT, _ns(2), "newer"), (2, CHAT, seconds, "older")])
        page = extractor.get_messages(backup, CHAT, {}, offset=0, limit=1)
        assert _texts(page) == ["newer"]
        assert _texts(extractor.get_messages(backup, CHAT, {}, offset=0, limit=5)) == ["older", "newer"]

    def test_date_range_pages_the_newest_in_range(self, make, kind):
        extractor, backup = make(kind, _downloaded_newest_first())
        page = extractor.get_messages(backup, CHAT, {}, offset=0, limit=2,
                                      date_from="2024-05-03T00:00:00+00:00", date_to="2024-05-08T23:59:59+00:00")
        assert _texts(page) == ["day 7", "day 8"]
        assert page["total"] == 6
        pages = _walk(extractor, backup, limit=2,
                      date_from="2024-05-03T00:00:00+00:00", date_to="2024-05-08T23:59:59+00:00")
        assert [t for p in reversed(pages) for t in _texts(p)] == [f"day {d}" for d in range(3, 9)]

    def test_offset_opens_the_page_at_the_message(self, make, kind):
        extractor, backup = make(kind, _downloaded_newest_first())
        newest_first = [m["message_id"] for page in _walk(extractor, backup, limit=5)
                        for m in reversed(page["messages"])]
        for position, message_id in enumerate(newest_first):
            assert extractor.get_message_offset(backup, CHAT, message_id) == {"offset": position, "found": True}
            page = extractor.get_messages(backup, CHAT, {}, offset=position, limit=1)
            assert [m["message_id"] for m in page["messages"]] == [message_id]

    def test_offset_of_a_message_in_another_chat(self, make, kind):
        extractor, backup = make(kind, _downloaded_newest_first())
        assert extractor.get_message_offset(backup, CHAT, 201) == {"offset": 0, "found": False}
        assert extractor.get_message_offset(backup, OTHER_CHAT, 201)["found"]

    def test_undated_message_is_the_oldest(self, make, kind):
        extractor, backup = make(kind, [(1, CHAT, None, "undated"), (2, CHAT, _ns(1), "dated")])
        assert _texts(extractor.get_messages(backup, CHAT, {}, offset=0, limit=1)) == ["dated"]
        assert extractor.get_message_offset(backup, CHAT, 1) == {"offset": 1, "found": True}
        assert extractor.get_message_offset(backup, CHAT, 2) == {"offset": 0, "found": True}


def test_a_message_in_two_chats_is_in_both(make):
    rows = [(1, CHAT, _ns(1), "shared"), (1, OTHER_CHAT, _ns(1), "shared"), (2, CHAT, _ns(2), "mine")]
    extractor, backup = make("join_dates", rows)
    assert _texts(extractor.get_messages(backup, CHAT, {}, offset=0, limit=5)) == ["shared", "mine"]
    assert _texts(extractor.get_messages(backup, OTHER_CHAT, {}, offset=0, limit=5)) == ["shared"]


@pytest.mark.parametrize("kind", ["join_dates", "no_join_dates"])
def test_duplicate_join_rows_count_once(make, kind):
    # sms.db's join table has a primary key; a copy without one mustn't read a message twice
    extractor, backup = make(kind, _downloaded_newest_first(6), duplicate_joins=True)
    pages = _walk(extractor, backup, limit=4)
    assert [t for p in reversed(pages) for t in _texts(p)] == [f"day {d}" for d in range(1, 7)]
    assert pages[0]["total"] == 6


def test_join_row_for_a_deleted_message_is_skipped(make, tmp_path):
    extractor, backup = make("join_dates", _downloaded_newest_first(6))
    conn = sqlite3.connect(backup._sms_path)
    conn.execute("INSERT INTO chat_message_join VALUES (?, ?, ?)", (CHAT, 999, _ns(4, 18)))
    conn.commit()
    conn.close()
    pages = _walk(extractor, backup, limit=2)
    assert [t for p in reversed(pages) for t in _texts(p)] == [f"day {d}" for d in range(1, 7)]
    assert pages[0]["total"] == 6


def test_join_dates_are_checked_once_per_chat(make):
    extractor, backup = make("join_dates", _downloaded_newest_first())
    extractor.get_messages(backup, CHAT, {}, offset=0, limit=2)
    assert list(extractor._join_order_cache.values()) == [True]
    extractor.close()
    assert extractor._join_order_cache == {}


def test_no_sms_db(make):
    extractor = MessageExtractor()
    try:
        assert extractor.get_message_offset(_FakeBackup(None), CHAT, 1) == {"error": "sms.db not found"}
    finally:
        extractor.close()
