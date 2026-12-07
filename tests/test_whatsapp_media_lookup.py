"""Finding WhatsApp media files, and names that aren't names.

ChatStorage.sqlite says where a media file is (ZWAMEDIAITEM.ZMEDIALOCALPATH),
relative to the shared container's Message/ folder in the backups we have
seen. These cases put the file somewhere else that the same path can still
lead to (another WhatsApp domain, a path with or without "Message/", a full
path on the iPhone, another letter case or Unicode form, another folder) and
check that it is found, from one listing of the backup's files, and that
look-alikes (another document of the same name, WhatsApp Business) are not.

Everything is invented: fictional 555 numbers, made-up names and paths.
"""

import os
import plistlib
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device  # noqa: E402
from ios_backup_core.backup import open_local_backup  # noqa: E402
from ios_backup_core.extractors.whatsapp import (  # noqa: E402
    APP_DOMAIN,
    MEDIA_DOMAINS,
    PRIVATE_DOMAIN,
    SHARED_DOMAIN,
    WhatsAppExtractor,
    _looks_encoded,
)
from tests.test_whatsapp import (  # noqa: E402
    CONTACTS,
    GROUP_JID,
    IMAGE_BYTES,
    OWNER,
    OWNER_LID,
    PLIST,
    RILEY,
    T0,
    THUMB_BYTES,
    VERSIONS,
    FakeBackup,
    Store,
    by_id,
    jid,
)
from backupgen.sqlitegen import build  # noqa: E402

BUSINESS_DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsAppSMB.shared"
EXTENSION_DOMAIN = "AppDomainPlugin-net.whatsapp.WhatsApp.ShareExtension"
PHOTO_ID = 2       # ZWAMEDIAITEM.Z_PK of message 13's photo in the standard store
PHOTO_MESSAGE = 13
UUID = "0f8fad5b-d9cb-469f-a165-70867728950e"
CHAT_FOLDER = f"Media/{jid(RILEY)}/3/7"


class ListingBackup(FakeBackup):
    """A FakeBackup that lists by domain pattern, as LocalBackupAccessor does, and counts its listings."""

    def __init__(self, files=None, unreadable=()):
        super().__init__(files, unreadable)
        self.listings = []

    def list_files(self, domain=None, path_like=None, domain_like=None):
        self.listings.append({"domain": domain, "path_like": path_like, "domain_like": domain_like})
        entries = super().list_files(domain, path_like)
        if domain_like:
            pattern = ".*".join(re.escape(p) for p in domain_like.split("%"))
            entries = [e for e in entries if re.fullmatch(pattern, e["domain"], re.IGNORECASE)]
        return entries

    def media_listings(self):
        return [entry for entry in self.listings if entry["path_like"] is None]


@pytest.fixture
def latest(tmp_path):
    return Store(tmp_path, VERSIONS[-1])


def _set(store, sql, *params, db="ChatStorage.sqlite"):
    conn = sqlite3.connect(store.files[(SHARED_DOMAIN, db)])
    conn.execute(sql, params)
    conn.commit()
    conn.close()


def _put(store, domain, rel, data):
    local = store.dir / ("x%03d" % len(store.files))
    local.write_bytes(data)
    store.files[(domain, rel)] = str(local)


def _move_photo(store, db_path, places, data=IMAGE_BYTES, backup_class=ListingBackup):
    """Point the photo's ZMEDIALOCALPATH at ``db_path`` and keep its file only at each (domain, path) in ``places``."""
    _set(store, "UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH = ? WHERE Z_PK = ?", db_path, PHOTO_ID)
    del store.files[(SHARED_DOMAIN, "Message/" + store.image_path)]
    for domain, rel in places:
        _put(store, domain, rel, data)
    return backup_class(store.files)


def _photo(backup):
    messages = WhatsAppExtractor().get_messages(backup, 1, CONTACTS, limit=100)["messages"]
    return by_id(messages)[PHOTO_MESSAGE]["attachments"][0]


# ── where the file is ────────────────────────────────────────────────────────

# (ZMEDIALOCALPATH, where the backup keeps the file): each must be found.
PLACES = {
    "relative to Message/": (f"{CHAT_FOLDER}/{UUID}.jpg", SHARED_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "with Message/ in front": (f"Message/{CHAT_FOLDER}/{UUID}.jpg", SHARED_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "with a leading slash": (f"/{CHAT_FOLDER}/{UUID}.jpg", SHARED_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "backslashes and ./": (f".\\{CHAT_FOLDER.replace('/', chr(92))}\\{UUID}.jpg", SHARED_DOMAIN,
                           f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "a file:// URL": (f"file:///private/var/mobile/Containers/Shared/AppGroup/ABCD/Message/{CHAT_FOLDER}/{UUID}.jpg",
                      SHARED_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "a full path on the iPhone": (
        f"/private/var/mobile/Containers/Shared/AppGroup/1B2C3D4E-0000-4000-8000-000000000000/Message/{CHAT_FOLDER}/{UUID}.jpg",
        SHARED_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "the container's own Media/ folder": (f"{CHAT_FOLDER}/{UUID}.jpg", SHARED_DOMAIN, f"{CHAT_FOLDER}/{UUID}.jpg"),
    "the private app group": (f"{CHAT_FOLDER}/{UUID}.jpg", PRIVATE_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "the app's own Library": (f"{CHAT_FOLDER}/{UUID}.jpg", APP_DOMAIN, f"Library/{CHAT_FOLDER}/{UUID}.jpg"),
    "another letter case": (f"{CHAT_FOLDER}/{UUID.upper()}.JPG", SHARED_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "under another folder of an extension": (f"{CHAT_FOLDER}/{UUID}.jpg", EXTENSION_DOMAIN,
                                             f"Library/Caches/Message/{CHAT_FOLDER}/{UUID}.jpg"),
    "a generated name moved to another chat's folder": (
        f"{CHAT_FOLDER}/{UUID}.jpg", SHARED_DOMAIN, f"Message/Media/{RILEY}0@lid/9/1/{UUID}.jpg"),
}


class TestWhereTheFileIs:
    @pytest.mark.parametrize("case", PLACES, ids=list(PLACES))
    def test_found(self, latest, case):
        db_path, domain, rel = PLACES[case]
        backup = _move_photo(latest, db_path, [(domain, rel)])
        att = _photo(backup)
        assert (att["available"], att["filename"], att["domain"], att["missing_reason"]) == (True, rel, domain, None)
        found = WhatsAppExtractor().get_attachment(backup, PHOTO_ID)
        assert Path(found["path"]).read_bytes() == IMAGE_BYTES
        assert found["filename"] == rel.rsplit("/", 1)[1]
        assert WhatsAppExtractor().media_domain(backup, rel) == domain

    def test_found_through_an_accessor_that_lists_one_domain_at_a_time(self, latest):
        rel = f"Message/{CHAT_FOLDER}/{UUID}.jpg"
        backup = _move_photo(latest, f"{CHAT_FOLDER}/{UUID}.jpg", [(PRIVATE_DOMAIN, rel)], backup_class=FakeBackup)
        att = _photo(backup)
        assert (att["available"], att["filename"], att["domain"]) == (True, rel, PRIVATE_DOMAIN)

    def test_a_documents_name_in_another_unicode_form(self, latest):
        name = "Résumé.pdf"
        db_path = f"{CHAT_FOLDER}/{unicodedata.normalize('NFC', name)}"
        rel = f"Message/{CHAT_FOLDER}/{unicodedata.normalize('NFD', name)}"
        backup = _move_photo(latest, db_path, [(SHARED_DOMAIN, rel)])
        att = _photo(backup)
        assert (att["available"], att["filename"]) == (True, rel)

    def test_the_usual_place_wins_over_a_copy_elsewhere(self, latest):
        rel = f"Message/{CHAT_FOLDER}/{UUID}.jpg"
        backup = _move_photo(latest, f"{CHAT_FOLDER}/{UUID}.jpg",
                             [(APP_DOMAIN, f"Library/{CHAT_FOLDER}/{UUID}.jpg"), (PRIVATE_DOMAIN, rel),
                              (SHARED_DOMAIN, rel)])
        att = _photo(backup)
        assert (att["filename"], att["domain"]) == (rel, SHARED_DOMAIN)

    def test_a_thumbnail_that_moved_is_found_too(self, latest):
        _set(latest, "UPDATE ZWAMEDIAITEM SET ZXMPPTHUMBPATH = ? WHERE Z_PK = ?", f"{CHAT_FOLDER}/{UUID}.thumb", PHOTO_ID)
        del latest.files[(SHARED_DOMAIN, "Message/" + latest.thumb_path)]
        _put(latest, PRIVATE_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.thumb", THUMB_BYTES)
        backup = ListingBackup(latest.files)
        assert _photo(backup)["thumbnail_path"] == f"Message/{CHAT_FOLDER}/{UUID}.thumb"
        thumb = WhatsAppExtractor().get_attachment(backup, PHOTO_ID, thumbnail=True)
        assert Path(thumb["path"]).read_bytes() == THUMB_BYTES


class TestWhatIsNotTheFile:
    def test_a_document_of_the_same_name_in_another_chat(self, latest):
        # "Invoice.pdf" isn't a name WhatsApp made up: another chat's file of that name is another file.
        backup = _move_photo(latest, f"{CHAT_FOLDER}/Invoice.pdf",
                             [(SHARED_DOMAIN, "Message/Media/12025550177@s.whatsapp.net/1/2/Invoice.pdf")])
        att = _photo(backup)
        assert (att["available"], att["missing_reason"], att["filename"]) == (
            False, "not_in_backup", f"Message/{CHAT_FOLDER}/Invoice.pdf")
        assert WhatsAppExtractor().get_attachment(backup, PHOTO_ID) == {"error": "Attachment file not found in backup"}

    def test_the_same_document_path_under_another_folder_is_found(self, latest):
        # The whole of the path, chat folder and all, at the end of the backup's: the same file.
        rel = f"Library/Caches/Message/{CHAT_FOLDER}/Invoice.pdf"
        backup = _move_photo(latest, f"{CHAT_FOLDER}/Invoice.pdf", [(SHARED_DOMAIN, rel)])
        assert _photo(backup)["filename"] == rel

    def test_whatsapp_business_is_another_app(self, latest):
        backup = _move_photo(latest, f"{CHAT_FOLDER}/{UUID}.jpg",
                             [(BUSINESS_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg")])
        assert _photo(backup)["available"] is False
        assert WhatsAppExtractor().get_attachment(backup, PHOTO_ID)["error"]

    def test_never_downloaded_is_told_apart_from_left_out(self, latest):
        _set(latest, "UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH = NULL WHERE Z_PK = ?", PHOTO_ID)
        m = by_id(WhatsAppExtractor().get_messages(ListingBackup(latest.files), 1, CONTACTS, limit=100)["messages"])
        never = m[PHOTO_MESSAGE]["attachments"][0]
        assert (never["available"], never["missing_reason"], never["filename"]) == (False, "not_downloaded", "")
        assert never["transfer_name"] == "Photo"
        assert never["thumbnail_path"] == "Message/" + latest.thumb_path  # the thumbnail is still there to show
        left_out = m[21]["attachments"][0]  # a path, but no file
        assert (left_out["available"], left_out["missing_reason"]) == (False, "not_in_backup")


# ── the file list is read once ───────────────────────────────────────────────

class TestOneListing:
    def test_one_listing_per_open_backup(self, latest):
        rel = f"Message/{CHAT_FOLDER}/{UUID}.jpg"
        backup = _move_photo(latest, f"{CHAT_FOLDER}/{UUID}.jpg", [(PRIVATE_DOMAIN, rel)])
        wa = WhatsAppExtractor()
        wa.list_conversations(backup, CONTACTS)
        for chat_id in (1, 2, 5, 7):
            wa.get_messages(backup, chat_id, CONTACTS, limit=100)
        wa.search_messages(backup, "e", CONTACTS)
        assert Path(wa.get_attachment(backup, PHOTO_ID)["path"]).read_bytes() == IMAGE_BYTES
        wa.get_attachment(backup, PHOTO_ID, thumbnail=True)
        wa.get_attachment(backup, 9)  # a file that isn't there
        assert wa.media_domain(backup, rel) == PRIVATE_DOMAIN
        assert backup.media_listings() == [{"domain": None, "path_like": None, "domain_like": "%net.whatsapp.WhatsApp%"}]

    def test_a_new_accessor_or_a_cleared_cache_lists_again(self, latest):
        wa = WhatsAppExtractor()
        first = ListingBackup(latest.files)
        wa.get_attachment(first, PHOTO_ID)  # before any page: the listing is kept for the pages too
        wa.get_messages(first, 1, CONTACTS)
        wa.get_messages(first, 2, CONTACTS)
        second = ListingBackup(latest.files)
        wa.get_messages(second, 1, CONTACTS)
        wa.clear_cache()
        wa.get_messages(second, 1, CONTACTS)
        assert len(first.media_listings()) == 1 and len(second.media_listings()) == 2

    def test_an_accessor_without_domain_patterns_lists_each_known_domain_once(self, latest):
        class OneDomain(FakeBackup):
            listed = []

            def list_files(self, domain=None, path_like=None):
                self.listed.append(domain)
                return super().list_files(domain, path_like)

        backup = OneDomain(latest.files)
        wa = WhatsAppExtractor()
        for chat_id in (1, 2):
            wa.get_messages(backup, chat_id, CONTACTS, limit=100)
        wa.get_attachment(backup, PHOTO_ID)
        assert backup.listed == list(MEDIA_DOMAINS)


def test_through_real_backups_on_disk(tmp_path):
    """LocalBackupAccessor's domain_like listing, plain and encrypted, with files in three domains."""
    for password in (None, "secret"):
        parts = tmp_path / f"parts-{bool(password)}"
        parts.mkdir()
        store = Store(parts, VERSIONS[-1])
        _move_photo(store, f"{CHAT_FOLDER}/{UUID}.jpg", [(PRIVATE_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg")])
        _set(store, "UPDATE ZWAMEDIAITEM SET ZMEDIALOCALPATH = ? WHERE Z_PK = 9", f"Message/{CHAT_FOLDER}/b.jpg")
        _put(store, SHARED_DOMAIN, f"{CHAT_FOLDER}/b.jpg", b"\xff\xd8 second")
        _put(store, BUSINESS_DOMAIN, f"Message/{CHAT_FOLDER}/{UUID}.jpg", b"not this one")
        device = Device(name="Test iPhone", product_type="iPhone12,1", product_name="iPhone 11",
                        ios="17.3", build="21D50", phone_number="+1 202 555 0100")
        writer = BackupWriter(tmp_path / f"out-{bool(password)}", device, datetime(2024, 3, 2, tzinfo=timezone.utc),
                              "17.3", password=password, seed=1)
        for (domain, rel), local in store.files.items():
            writer.add_file(domain, rel, Path(local).read_bytes())
        accessor = open_local_backup(str(writer.finalize()), password=password)
        wa = WhatsAppExtractor()
        m = by_id(wa.get_messages(accessor, 1, CONTACTS, limit=100)["messages"])
        photo, other = m[PHOTO_MESSAGE]["attachments"][0], m[21]["attachments"][0]
        assert (photo["available"], photo["domain"]) == (True, PRIVATE_DOMAIN)
        assert (other["available"], other["filename"]) == (True, f"{CHAT_FOLDER}/b.jpg")
        assert Path(wa.get_attachment(accessor, PHOTO_ID)["path"]).read_bytes() == IMAGE_BYTES
        assert Path(wa.get_attachment(accessor, 9)["path"]).read_bytes() == b"\xff\xd8 second"
        domains = {f["domain"] for f in accessor.list_files(domain_like="%net.whatsapp.WhatsApp%")}
        assert {SHARED_DOMAIN, PRIVATE_DOMAIN, BUSINESS_DOMAIN} <= domains


# ── names that aren't names ──────────────────────────────────────────────────

@pytest.mark.parametrize("value", ["+QAC=", "CAESAggB", "Zm9vYmFy+/9=", "/x1", "ab+c1", "CgVoZWxsbw=="])
def test_encoded_values_are_not_names(value):
    assert _looks_encoded(value)


@pytest.mark.parametrize("value", ["Dave", "Chad", "Erin", "Anna", "Carl", "Mike", "Mom/Dad", "Jo-Ann",
                                   "Mary Jane", "Riley WA", "O'Brien", "Zoë", "Grandma", "Book Club 2024",
                                   "+1 202 555 0101"])
def test_names_are_names(value):
    assert not _looks_encoded(value)


def _chat_names(backup, contacts=CONTACTS):
    result = WhatsAppExtractor().list_conversations(backup, contacts)
    return {c["chat_id"]: c["display_name"] for c in result["conversations"]}


class TestChatNames:
    def test_an_encoded_partner_name_falls_back_to_the_number(self, latest):
        _set(latest, "UPDATE ZWACHATSESSION SET ZPARTNERNAME = '+QAC=' WHERE Z_PK = 1")
        assert _chat_names(latest.backup, {})[1] == "+" + RILEY
        assert _chat_names(latest.backup)[1] == "Riley Sample"  # the address book still wins

    def test_an_encoded_group_name(self, latest):
        _set(latest, "UPDATE ZWACHATSESSION SET ZPARTNERNAME = 'CAESAggB' WHERE Z_PK = 2")
        assert _chat_names(latest.backup)[2] == "WhatsApp group"

    def test_an_encoded_name_never_names_a_sender(self, latest):
        _set(latest, "UPDATE ZWAPROFILEPUSHNAME SET ZPUSHNAME = '+QAC='")
        _set(latest, "UPDATE ZWAMESSAGE SET ZPUSHNAME = 'Zm9v+/8=' WHERE Z_PK = 34")
        m = by_id(WhatsAppExtractor().get_messages(latest.backup, 2, {}, limit=100)["messages"])
        assert "+QAC=" not in {msg["sender"] for msg in m.values()}
        assert m[34]["sender"] == "Unknown member"

    def test_the_chat_with_yourself_is_you(self, latest):
        _set(latest, "UPDATE ZWACHATSESSION SET ZCONTACTJID = ?, ZPARTNERNAME = '+QAC=' WHERE Z_PK = 1", jid(OWNER))
        assert _chat_names(latest.backup, {})[1] == "You"

    def _self_chat_under_a_lid(self, tmp_path, notices_to):
        """A store with no preferences: a chat kept under a LID, and system notices addressed to ``notices_to``."""
        def populate(db):
            chats, msgs = db.table("ZWACHATSESSION"), db.table("ZWAMESSAGE")
            chats.insert({"Z_PK": 1, "Z_ENT": 4, "ZCONTACTJID": f"{OWNER_LID}@lid", "ZSESSIONTYPE": 0,
                          "ZPARTNERNAME": "+QAC="})
            chats.insert({"Z_PK": 2, "Z_ENT": 4, "ZCONTACTJID": GROUP_JID, "ZSESSIONTYPE": 1, "ZPARTNERNAME": "Book Club"})
            msgs.insert({"Z_PK": 1, "Z_ENT": 9, "ZCHATSESSION": 1, "ZSORT": 1, "ZMESSAGETYPE": 0, "ZISFROMME": 1,
                         "ZMESSAGEDATE": T0, "ZTEXT": "a note to self", "ZTOJID": f"{OWNER_LID}@lid"})
            for pk, to in enumerate(notices_to, start=2):
                msgs.insert({"Z_PK": pk, "Z_ENT": 9, "ZCHATSESSION": 2, "ZSORT": pk, "ZMESSAGETYPE": 6,
                             "ZGROUPEVENTTYPE": 2, "ZISFROMME": 0, "ZMESSAGEDATE": T0 + pk, "ZFROMJID": GROUP_JID,
                             "ZTOJID": to})
        path = tmp_path / "ChatStorage.sqlite"
        build(path, VERSIONS[-1], "ChatStorage.sqlite", populate)
        return FakeBackup({(SHARED_DOMAIN, "ChatStorage.sqlite"): str(path)})

    def test_the_chat_with_yourself_under_your_lid(self, tmp_path):
        backup = self._self_chat_under_a_lid(tmp_path, [f"{OWNER_LID}@lid"] * 3 + ["880000000000077@lid"])
        assert _chat_names(backup)[1] == "You"

    def test_no_lid_is_taken_for_yours_without_a_clear_majority(self, tmp_path):
        backup = self._self_chat_under_a_lid(tmp_path, [f"{OWNER_LID}@lid", "880000000000077@lid"])
        assert _chat_names(backup)[1] == "Unknown contact"

    def test_the_preferences_lid_still_comes_first(self, latest):
        prefs = {"OwnJabberID": jid(OWNER), "lid": f"{OWNER_LID}@lid"}
        _put(latest, SHARED_DOMAIN, PLIST, plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY))
        _set(latest, "UPDATE ZWACHATSESSION SET ZCONTACTJID = ?, ZPARTNERNAME = 'CAESAggB' WHERE Z_PK = 7",
             f"{OWNER_LID}@lid")
        assert _chat_names(FakeBackup(latest.files))[7] == "You"
