"""Tests for sender_handle, the number or email of whoever sent a message.

A received message has the other person's handle. A message sent from this
phone has the phone's own address, from message.destination_caller_id (a
real iOS 15 backup has the owner's number there on every sent message), or
"" when sms.db doesn't say: never the handle on the row, which in a
one-to-one chat is the person it went to. search_messages says the same as
get_messages, since an export can take a search result in place of a page's
message.

Each sms.db is built from the real table definitions harvested in
backupgen/schemas (iOS 13.3.1 to 26.5), plus one without
destination_caller_id for an sms.db that doesn't have it.
"""

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.messages import MessageExtractor  # noqa: E402

SCHEMAS = Path(__file__).resolve().parent.parent / "backupgen" / "schemas"
SCHEMA_VERSIONS = sorted(p.parent.name for p in SCHEMAS.glob("ios-*/sms.db.json"))
TABLES = ("message", "handle", "chat", "chat_handle_join", "chat_message_join",
          "attachment", "message_attachment_join")

KARIN, THEO = 1, 2
ONE_TO_ONE, GROUP = 1, 2
CONTACTS = {"+15550001111": "Karin", "+15550002222": "Theo"}
MY_NUMBER, MY_EMAIL = "+15559990000", "me@example.com"

# message_id → (chat, columns, expected sender, expected sender_handle with the column)
ROWS = {
    1: (ONE_TO_ONE, dict(handle_id=KARIN), "Karin", "+15550001111"),
    # Sent to Karin: the row's handle is hers, the sender is this phone
    2: (ONE_TO_ONE, dict(is_from_me=1, handle_id=KARIN, destination_caller_id=MY_NUMBER), "me", MY_NUMBER),
    3: (ONE_TO_ONE, dict(is_from_me=1, handle_id=KARIN, destination_caller_id=MY_EMAIL), "me", MY_EMAIL),
    4: (ONE_TO_ONE, dict(is_from_me=1, handle_id=KARIN, destination_caller_id=None), "me", ""),
    # A received message keeps its sender's handle, whatever this phone's address
    5: (ONE_TO_ONE, dict(handle_id=KARIN, destination_caller_id=MY_NUMBER), "Karin", "+15550001111"),
    6: (GROUP, dict(handle_id=THEO), "Theo", "+15550002222"),
    7: (GROUP, dict(is_from_me=1, handle_id=0, destination_caller_id=MY_NUMBER), "me", MY_NUMBER),
}


class _FakeBackup:
    def __init__(self, sms_path: str):
        self._sms_path = sms_path

    def get_file(self, relative_path: str, domain: str = None):
        return self._sms_path if relative_path == "Library/SMS/sms.db" else None


def _build_sms_db(path: str, version: str, own_address_column: bool = True) -> None:
    schema = json.loads((SCHEMAS / version / "sms.db.json").read_text(encoding="utf-8"))
    conn = sqlite3.connect(path)
    for obj in schema["objects"]:
        if obj["type"] == "table" and obj["name"] in TABLES:
            sql = obj["sql"]
            if obj["name"] == "message" and not own_address_column:
                sql = sql.replace(" destination_caller_id TEXT,", "")
                assert "destination_caller_id" not in sql
            conn.execute(sql)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(message)")}
    assert ("destination_caller_id" in columns) == own_address_column
    for chat_id, style in ((ONE_TO_ONE, 45), (GROUP, 43)):
        conn.execute("INSERT INTO chat (ROWID, guid, style, chat_identifier) VALUES (?, ?, ?, ?)",
                     (chat_id, f"chat-{chat_id}", style, f"chat{chat_id}"))
    for rowid, number in ((KARIN, "+15550001111"), (THEO, "+15550002222")):
        conn.execute("INSERT INTO handle (ROWID, id, service) VALUES (?, ?, 'iMessage')", (rowid, number))
    conn.execute("INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (?, ?)", (ONE_TO_ONE, KARIN))
    for handle in (KARIN, THEO):
        conn.execute("INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (?, ?)", (GROUP, handle))
    for message_id, (chat_id, values, _, _) in ROWS.items():
        row = {"ROWID": message_id, "guid": f"guid-{message_id}", "date": message_id * 1_000_000_000,
               "is_from_me": 0, "text": f"message {message_id}", **values}
        row = {k: v for k, v in row.items() if k in columns}
        conn.execute(f"INSERT INTO message ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                     list(row.values()))
        conn.execute("INSERT INTO chat_message_join (chat_id, message_id) VALUES (?, ?)", (chat_id, message_id))
    conn.commit()
    conn.close()


def _read(version: str, own_address_column: bool):
    """{message_id: (sender, sender_handle)} from get_messages and from search_messages."""
    with tempfile.TemporaryDirectory() as tmp:
        sms_path = os.path.join(tmp, "sms.db")
        _build_sms_db(sms_path, version, own_address_column)
        extractor = MessageExtractor()
        try:
            backup = _FakeBackup(sms_path)
            pages = {}
            for chat_id in (ONE_TO_ONE, GROUP):
                result = extractor.get_messages(backup, chat_id=chat_id, contacts=CONTACTS, limit=100)
                assert "error" not in result
                pages.update({m["message_id"]: (m["sender"], m["sender_handle"]) for m in result["messages"]})
            found = extractor.search_messages(backup, "message", CONTACTS)["results"]
            searched = {m["message_id"]: (m["sender"], m["sender_handle"]) for m in found}
        finally:
            extractor.close()
    return pages, searched


@pytest.mark.parametrize("version", SCHEMA_VERSIONS)
def test_every_message_says_who_sent_it(version):
    pages, searched = _read(version, own_address_column=True)
    want = {mid: (sender, handle) for mid, (_, _, sender, handle) in ROWS.items()}
    assert pages == want
    assert searched == want


@pytest.mark.parametrize("version", SCHEMA_VERSIONS[:1])
def test_without_the_column_mine_have_no_address(version):
    pages, searched = _read(version, own_address_column=False)
    want = {mid: (sender, "" if sender == "me" else handle) for mid, (_, _, sender, handle) in ROWS.items()}
    assert pages == want
    assert searched == want
