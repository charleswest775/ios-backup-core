"""MessageExtractor.list_chat_media: every file sent in one conversation.

The files a conversation shows, all together and newest first, for an app's
"Media" view of a chat: what get_messages gives each message, one item per
file, and nothing get_messages leaves out or shows as something else (an
iMessage app's own data, a shared location, a group's new photo, tapbacks,
unsent messages). A file whose record iOS removed is there as one that isn't
in the backup, as get_messages gives it.

Each sms.db is built from the real table definitions harvested in
backupgen/schemas; every row is invented.
"""

import json
import os
import plistlib
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.typedstream import attributed_body  # noqa: E402
from ios_backup_core.extractors.messages import MessageExtractor  # noqa: E402
from ios_backup_core.timestamps import apple_to_iso  # noqa: E402
from tests.test_messages_files_not_in_backup import ONE_PHOTO, TWO_FILES  # noqa: E402

SCHEMAS = Path(ROOT).resolve() / "backupgen" / "schemas"
SCHEMA_VERSIONS = sorted(p.parent.name for p in SCHEMAS.glob("ios-*/sms.db.json"))
TABLES = ("message", "handle", "chat_handle_join", "chat_message_join",
          "attachment", "message_attachment_join")
KARIN, THEO = 1, 2
CONTACTS = {"+15550001111": "Karin", "+15550002222": "Theo"}
NS = 1_000_000_000  # sms.db dates are nanoseconds from iOS 11 on
BASE = 700_000_000  # seconds after 2001-01-01: March 2023


def when(n: int) -> str:
    """The ISO time of a row's ``date=n``."""
    return apple_to_iso((BASE + n) * NS)


def _summary(**info) -> bytes:
    return plistlib.dumps(info, fmt=plistlib.FMT_BINARY)


def _file(rowid: int, name: str, mime: str | None) -> dict:
    return {"ROWID": rowid, "guid": f"at_{rowid}", "filename": f"~/Library/SMS/Attachments/0{rowid % 10}/{rowid}/{name}",
            "mime_type": mime, "transfer_name": name, "total_bytes": rowid * 100}


# message ROWID -> (columns, files). Dates are the ROWID's place in time, not its order.
CHAT_1 = {
    # A photo Karin sent, and one I sent a moment later
    1: (dict(date=10), [_file(10, "IMG_0010.JPG", "image/jpeg")]),
    2: (dict(date=20, is_from_me=1, handle_id=0), [_file(17, "IMG_0017.HEIC", "image/heic")]),
    # Two files in one message: in the order they were added
    3: (dict(date=30), [_file(11, "IMG_0011.MOV", "video/quicktime"), _file(12, "Plan.pdf", "application/pdf")]),
    # A voice message
    4: (dict(date=40, is_audio_message=1), [_file(13, "Audio Message.caf", None)]),
    # An iMessage app's own data: never a file to show
    5: (dict(date=50, balloon_bundle_id="com.apple.messages.URLBalloonProvider"),
        [_file(14, "link.pluginPayloadAttachment", None)]),
    # A photo whose record iOS removed, keeping the message
    6: (dict(date=60, attributedBody=ONE_PHOTO), []),
    7: (dict(date=65, attributedBody=TWO_FILES, is_from_me=1, handle_id=0), []),
    # Unsent: no files (where sms.db can say so: message_summary_info)
    8: (dict(date=70, attributedBody=ONE_PHOTO,
             message_summary_info=_summary(ust=True, rp=[0], otr={"0": {"lo": 0, "le": 1}})), []),
    # A tapback with a picture (a sticker reaction): not something sent in the chat
    9: (dict(date=80, associated_message_type=2000, associated_message_guid="p:0/guid-1"),
        [_file(15, "sticker.heic", "image/heic")]),
    # A group's new photo is an event, not a file someone sent
    10: (dict(date=90, item_type=3, group_action_type=1), [_file(16, "GroupPhoto.jpeg", "image/jpeg")]),
    # A shared location's map
    11: (dict(date=100, balloon_bundle_id="com.apple.findmy.FindMyMessagesApp"), [_file(18, "map.png", "image/png")]),
    # Text only
    12: (dict(date=110, text="See you at 6", attributedBody=attributed_body("See you at 6")), []),
    # Same moment as message 1, a later row: newer in the conversation's order
    13: (dict(date=10), [_file(19, "IMG_0019.PNG", "image/png")]),
    # A caption doesn't make it something else
    14: (dict(date=120, text="￼Look", attributedBody=attributed_body("￼Look")), [_file(20, "IMG_0020.JPG", "image/jpeg")]),
}
# Theo's conversation: its file is never in Karin's
CHAT_2 = {
    50: (dict(date=55, handle_id=THEO), [_file(30, "IMG_0030.JPG", "image/jpeg")]),
}


def _insert(conn, table: str, row: dict) -> None:
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    row = {k: v for k, v in row.items() if k in columns}
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def _build_sms_db(path: str, version: str) -> None:
    schema = json.loads((SCHEMAS / version / "sms.db.json").read_text(encoding="utf-8"))
    conn = sqlite3.connect(path)
    for obj in schema["objects"]:
        if obj["type"] == "table" and obj["name"] in TABLES:
            conn.execute(obj["sql"])
    _insert(conn, "handle", {"ROWID": KARIN, "id": "+15550001111", "service": "iMessage"})
    _insert(conn, "handle", {"ROWID": THEO, "id": "+15550002222", "service": "iMessage"})
    conn.execute("INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (1, ?)", (KARIN,))
    conn.execute("INSERT INTO chat_handle_join (chat_id, handle_id) VALUES (2, ?)", (THEO,))
    for chat_id, rows in ((1, CHAT_1), (2, CHAT_2)):
        for message_id, (values, files) in rows.items():
            values = dict(values)
            date = (BASE + values.pop("date")) * NS
            _insert(conn, "message", {
                "ROWID": message_id, "guid": f"guid-{message_id}", "date": date, "is_from_me": 0,
                "handle_id": KARIN, "text": None, "cache_has_attachments": int(bool(files)), **values,
            })
            _insert(conn, "chat_message_join", {"chat_id": chat_id, "message_id": message_id, "message_date": date})
            for f in files:
                _insert(conn, "attachment", {**f, "original_guid": f["guid"]})
                conn.execute("INSERT INTO message_attachment_join (message_id, attachment_id) VALUES (?, ?)",
                             (message_id, f["ROWID"]))
    conn.commit()
    conn.close()


class _FakeBackup:
    def __init__(self, sms_path: str | None):
        self._sms_path = sms_path

    def get_file(self, relative_path: str, domain: str = None):
        return self._sms_path if relative_path == "Library/SMS/sms.db" else None


@pytest.fixture(params=SCHEMA_VERSIONS)
def sms(request, tmp_path):
    path = str(tmp_path / "sms.db")
    _build_sms_db(path, request.param)
    extractor = MessageExtractor()
    yield extractor, _FakeBackup(path)
    extractor.close()


def _says_unsent(sms) -> bool:
    """Whether this sms.db can say a message was unsent (message_summary_info, iOS 16+)."""
    extractor, backup = sms
    conn = extractor._get_conn(backup._sms_path)
    return "message_summary_info" in {r[1] for r in conn.execute("PRAGMA table_info(message)")}


def _media(sms, chat_id=1, **kw):
    extractor, backup = sms
    result = extractor.list_chat_media(backup, chat_id, CONTACTS, **kw)
    assert "error" not in result
    assert result["total"] == len(result["items"])
    return result["items"]


def _ids(items):
    return [(i["message_id"], i["attachment"]["attachment_id"]) for i in items]


NOT_IN_BACKUP = {"attachment_id": None, "filename": "", "mime_type": None, "transfer_name": "",
                 "total_bytes": None, "available": False}


def test_schemas_were_found():
    assert "ios-13.3.1" in SCHEMA_VERSIONS and "ios-26.5" in SCHEMA_VERSIONS


def test_every_file_newest_first(sms):
    # Without message_summary_info the unsent photo is, as get_messages has it, a file that's gone
    unsent = [] if _says_unsent(sms) else [(8, None)]
    assert _ids(_media(sms)) == [
        (14, 20),
        *unsent,
        (7, None), (7, None),   # two files whose records are gone
        (6, None),
        (4, 13),
        (3, 11), (3, 12),       # one message's files in the order they were added
        (2, 17),
        (13, 19), (1, 10),      # the same moment: the later row first, as the chat pages
    ]


def test_items_carry_the_message_and_get_messages_attachment(sms):
    items = {(i["message_id"], i["attachment"]["attachment_id"]): i for i in _media(sms)}
    photo = items[(1, 10)]
    assert photo["is_from_me"] is False
    assert (photo["sender"], photo["sender_handle"]) == ("Karin", "+15550001111")
    assert photo["message_type"] == "attachment"
    assert photo["date"] == when(10)
    assert photo["attachment"] == {
        "attachment_id": 10, "filename": "~/Library/SMS/Attachments/00/10/IMG_0010.JPG",
        "mime_type": "image/jpeg", "transfer_name": "IMG_0010.JPG", "total_bytes": 1000,
    }
    mine = items[(2, 17)]
    assert (mine["is_from_me"], mine["sender"]) == (True, "me")
    assert items[(4, 13)]["message_type"] == "audio"


def test_an_unsent_message_has_no_files(sms):
    if not _says_unsent(sms):
        pytest.skip("this sms.db has no message_summary_info, which says a message was unsent")
    assert 8 not in [i["message_id"] for i in _media(sms)]


def test_a_file_whose_record_is_gone_is_one_not_in_the_backup(sms):
    gone = [i for i in _media(sms) if i["message_id"] in (6, 7)]  # 8 is unsent where sms.db says so
    assert [i["attachment"] for i in gone] == [NOT_IN_BACKUP] * 3
    assert [i["is_from_me"] for i in gone] == [True, True, False]


def test_the_same_files_as_get_messages_shows(sms):
    """Every file get_messages draws in the conversation, and no other."""
    extractor, backup = sms
    page = extractor.get_messages(backup, 1, CONTACTS, limit=1000)["messages"]
    events = {"group_photo_changed", "location", "unsent"}
    shown = [
        (m["message_id"], a["attachment_id"])
        for m in reversed(page)
        if not m["is_reaction"] and m["message_type"] not in events
        for a in m["attachments"]
    ]
    assert sorted(_ids(_media(sms)), key=str) == sorted(shown, key=str)


def test_only_this_conversations_files(sms):
    assert _ids(_media(sms, chat_id=2)) == [(50, 30)]
    assert _media(sms, chat_id=99) == []


def test_dates_keep_the_files_sent_between_them(sms):
    items = _media(sms, date_from=when(20), date_to=when(60))
    assert _ids(items) == [(6, None), (4, 13), (3, 11), (3, 12), (2, 17)]


def test_no_sms_db():
    result = MessageExtractor().list_chat_media(_FakeBackup(None), 1, CONTACTS)
    assert result["items"] == [] and result["total"] == 0 and result["error"]
