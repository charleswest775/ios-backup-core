"""Finding a recording's audio when it isn't where the database is, or can't be had from there.

OpenExtract's OE-270: Voice Memos listed every recording of an encrypted
iOS 27 backup as having its audio, but a save then counted a group of older
ones as "not in the backup". So:

- a recording whose file isn't beside CloudRecordings.db is looked for, by
  the same name, in the other places Voice Memos has kept recordings (a
  ``Recordings`` folder in a Voice Memos domain, MediaDomain's
  ``Media/Recordings``), with one manifest query for the whole listing;
- fetching a recording's audio tries each copy the manifest lists, and when
  none comes out says whether the file was missing from the backup's folder
  or there but unreadable, rather than "not in the backup";
- ``audio(backup)`` reads the list once for a whole save, so the manifest
  isn't asked again for each recording.

All data is made up.
"""

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device, file_id  # noqa: E402
from ios_backup_core.backup import open_local_backup  # noqa: E402
from ios_backup_core.extractors.voice_memos import (  # noqa: E402
    MEDIA_DOMAIN,
    VOICE_MEMOS_DB_PATH,
    VOICE_MEMOS_DOMAIN,
    VoiceMemoExtractor,
)
from tests.test_voice_memos import _FakeBackup, _apple, _audio, _db_file, _m4a, _store  # noqa: E402

OLD = "20220314 101500-0A1B2C3D.m4a"   # recorded on an older phone, before the move to the app group
NEW = "20251101 090000-5E6F7A8B.m4a"


def _rows():
    return [
        {"Z_PK": 1, "ZUNIQUEID": "5E6F7A8B-1111-4222-8333-444455556666", "ZDATE": _apple("2025-11-01T09:00:00"),
         "ZDURATION": 4.0, "ZENCRYPTEDTITLE": "New one", "ZPATH": NEW, "ZFLAGS": 0x4},
        # A full device path from the old place.
        {"Z_PK": 2, "ZUNIQUEID": "0A1B2C3D-1111-4222-8333-444455556666", "ZDATE": _apple("2022-03-14T10:15:00"),
         "ZDURATION": 6.0, "ZENCRYPTEDTITLE": "Old one", "ZPATH": f"/var/mobile/Media/Recordings/{OLD}",
         "ZFLAGS": 0x4},
        # No ZPATH: its standard name, from its unique id.
        {"Z_PK": 3, "ZUNIQUEID": "77778888-1111-4222-8333-444455556666", "ZDATE": _apple("2023-01-02T03:04:05"),
         "ZDURATION": 7.0, "ZENCRYPTEDTITLE": "No path", "ZPATH": None, "ZFLAGS": 0x4},
    ]


class _CountingBackup(_FakeBackup):
    """Counts the manifest queries."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.queries = []

    def list_files(self, domain=None, path_like=None):
        self.queries.append((domain, path_like))
        return super().list_files(domain=domain, path_like=path_like)


def _library(tmp_path, extra: dict, unreadable=()):
    files = {(VOICE_MEMOS_DOMAIN, VOICE_MEMOS_DB_PATH): _store(_db_file(tmp_path), recordings=_rows())}
    files[(VOICE_MEMOS_DOMAIN, f"Recordings/{NEW}")] = _audio(tmp_path, "new.m4a")
    files.update(extra)
    return _CountingBackup(files, unreadable=unreadable)


def _by_id(result):
    return {m["id"]: m for m in result["voice_memos"]}


def test_a_file_left_in_media_recordings_is_found(tmp_path):
    old = _audio(tmp_path, "old.m4a")
    no_path = _audio(tmp_path, "nopath.m4a")
    backup = _library(tmp_path, {
        (MEDIA_DOMAIN, f"Media/Recordings/{OLD}"): old,
        (MEDIA_DOMAIN, "Media/Recordings/20230102 030405-77778888.m4a"): no_path,
    })
    ex = VoiceMemoExtractor()
    memos = _by_id(ex.list_voice_memos(backup))
    assert memos[2]["audio_available"] is True and memos[2]["file_name"] == OLD
    assert memos[3]["audio_available"] is True and memos[3]["file_name"] == "20230102 030405-77778888.m4a"
    assert ex.get_audio_path(backup, 2) == old
    assert ex.get_audio_path(backup, 3) == no_path


def test_another_voice_memos_domain_and_folder_case(tmp_path):
    old = _audio(tmp_path, "old.m4a")
    backup = _library(tmp_path, {("AppDomain-com.apple.VoiceMemos", f"Library/recordings/{OLD}"): old})
    assert VoiceMemoExtractor().get_audio_path(backup, 2) == old


@pytest.mark.parametrize("domain, path", [
    ("AppDomain-com.example.recorder", f"Documents/Recordings/{OLD}"),        # another app's recordings
    (MEDIA_DOMAIN, f"Media/Recordings/Sub/{OLD}"),                           # a subfolder
    (MEDIA_DOMAIN, f"Media/Recordings/x.composition/{OLD}"),                 # an edit's pieces
    (MEDIA_DOMAIN, f"Media/Other/{OLD}"),                                    # not a Recordings folder
    (MEDIA_DOMAIN, f"Media/Recordings/{OLD}.waveform"),                      # not audio
])
def test_places_that_arent_recordings_are_not_used(tmp_path, domain, path):
    backup = _library(tmp_path, {(domain, path): _audio(tmp_path, "decoy.m4a")})
    memo = _by_id(VoiceMemoExtractor().list_voice_memos(backup))[2]
    assert memo["audio_available"] is False and memo["audio_missing_reason"] == "not_in_backup"


def test_the_databases_folder_comes_first(tmp_path):
    here = _audio(tmp_path, "here.m4a")
    backup = _library(tmp_path, {
        (VOICE_MEMOS_DOMAIN, f"Recordings/{OLD}"): here,
        (MEDIA_DOMAIN, f"Media/Recordings/{OLD}"): _audio(tmp_path, "there.m4a"),
    })
    assert VoiceMemoExtractor().get_audio_path(backup, 2) == here


def test_one_query_elsewhere_for_the_whole_listing(tmp_path):
    backup = _library(tmp_path, {(MEDIA_DOMAIN, f"Media/Recordings/{OLD}"): _audio(tmp_path, "old.m4a")})
    VoiceMemoExtractor().list_voice_memos(backup)
    elsewhere = [q for q in backup.queries if q[0] is None and q[1] and q[1].lower() == "%recordings/%"]
    assert len(elsewhere) == 1


def test_no_query_elsewhere_when_every_file_is_beside_the_database(tmp_path):
    files = {(VOICE_MEMOS_DOMAIN, VOICE_MEMOS_DB_PATH): _store(_db_file(tmp_path), recordings=_rows()[:1]),
             (VOICE_MEMOS_DOMAIN, f"Recordings/{NEW}"): _audio(tmp_path, "new.m4a")}
    backup = _CountingBackup(files)
    VoiceMemoExtractor().list_voice_memos(backup)
    assert not [q for q in backup.queries if q[1] and q[1].lower() == "%recordings/%"]


def test_recordings_kept_in_icloud_only_are_not_looked_for_elsewhere(tmp_path):
    rows = [{"Z_PK": 1, "ZDATE": 1.0, "ZUNIQUEID": "0A1B2C3D-1111", "ZPATH": OLD, "ZFLAGS": 0x2}]
    backup = _CountingBackup({(VOICE_MEMOS_DOMAIN, VOICE_MEMOS_DB_PATH): _store(_db_file(tmp_path), recordings=rows)})
    memo = VoiceMemoExtractor().list_voice_memos(backup)["voice_memos"][0]
    assert memo["audio_missing_reason"] == "in_icloud_only"
    assert not [q for q in backup.queries if q[1] and q[1].lower() == "%recordings/%"]


def test_a_copy_that_cant_be_had_falls_back_to_another(tmp_path):
    """Listed beside the database but not extractable there; the old place has it."""
    old = _audio(tmp_path, "old.m4a")
    backup = _library(tmp_path, {(MEDIA_DOMAIN, f"Media/Recordings/{OLD}"): old},
                      unreadable={(VOICE_MEMOS_DOMAIN, f"Recordings/{OLD}")})
    audio = VoiceMemoExtractor().audio(backup)
    assert audio.memo(2)["audio_available"] is True
    assert audio.fetch(2) == (old, None)


def test_why_a_listed_file_cant_be_had(tmp_path):
    backup = _library(tmp_path, {}, unreadable={(VOICE_MEMOS_DOMAIN, f"Recordings/{OLD}")})
    audio = VoiceMemoExtractor().audio(backup)
    assert audio.memo(2)["audio_available"] is True
    # The fake backup has no folder to look in: it can't say the file is missing, so it's unreadable.
    assert audio.fetch(2) == (None, "unreadable")
    assert audio.fetch(3) == (None, "not_in_backup")
    assert audio.fetch(999) == (None, "not_found")
    assert audio.fetch("../x") == (None, "not_found")


def test_no_room_to_decrypt_is_said_as_such(tmp_path):
    """OE-270: an encrypted backup's recording that couldn't be decrypted for want of room on the
    computer is "no_space", which the user can fix, not "unreadable"."""

    class _FullTempFolder(_CountingBackup):
        def file_error(self, relative_path, domain="HomeDomain"):
            return "no_space" if relative_path == f"Recordings/{OLD}" else None

    files = {(VOICE_MEMOS_DOMAIN, VOICE_MEMOS_DB_PATH): _store(_db_file(tmp_path), recordings=_rows())}
    backup = _FullTempFolder(files, unreadable={(VOICE_MEMOS_DOMAIN, f"Recordings/{OLD}")})
    audio = VoiceMemoExtractor().audio(backup)
    assert audio.fetch(2) == (None, "no_space")


def test_a_whole_save_asks_the_manifest_a_fixed_number_of_times(tmp_path):
    rows = [{"Z_PK": pk, "ZUNIQUEID": f"{pk:08X}-1111-4222-8333-444455556666", "ZDATE": float(pk),
             "ZPATH": f"20250101 0000{pk:02d}-{pk:08X}.m4a", "ZFLAGS": 0x4} for pk in range(1, 41)]
    files = {(VOICE_MEMOS_DOMAIN, VOICE_MEMOS_DB_PATH): _store(_db_file(tmp_path), recordings=rows)}
    for row in rows:
        files[(VOICE_MEMOS_DOMAIN, f"Recordings/{row['ZPATH']}")] = _audio(tmp_path, f"{row['Z_PK']}.m4a")
    backup = _CountingBackup(files)
    audio = VoiceMemoExtractor().audio(backup)
    before = len(backup.queries)
    assert all(audio.path(pk) for pk in range(1, 41))
    assert len(backup.queries) == before  # fetching asks the manifest nothing more


def test_transcript_through_the_reading(tmp_path):
    from tests.test_voice_memos import WALK_TRANSCRIPT
    backup = _library(tmp_path, {})
    backup.files[(VOICE_MEMOS_DOMAIN, f"Recordings/{NEW}")] = _audio(tmp_path, "t.m4a", _m4a(WALK_TRANSCRIPT))
    audio = VoiceMemoExtractor().audio(backup)
    assert audio.transcript(1)["text"] == "Check the north stairwell."
    assert audio.transcript(2) is None


# ---------------------------------------------------------------------------
# Real backup folders: a file missing from the folder, and one that won't decrypt
# ---------------------------------------------------------------------------

def _real(tmp_path, password):
    db = _store(_db_file(tmp_path), recordings=_rows())
    device = Device(name="Test iPhone", product_type="iPhone15,4", product_name="iPhone 15",
                    ios="27.0.1", build="25A100", phone_number="+1 555 0100")
    writer = BackupWriter(tmp_path / "out", device, datetime(2026, 12, 1, tzinfo=timezone.utc),
                          "17.3", password=password, seed=5)
    writer.add_file(VOICE_MEMOS_DOMAIN, VOICE_MEMOS_DB_PATH, Path(db).read_bytes())
    writer.add_file(VOICE_MEMOS_DOMAIN, f"Recordings/{NEW}", _m4a())
    writer.add_file(VOICE_MEMOS_DOMAIN, f"Recordings/{OLD}", _m4a())
    writer.add_file(VOICE_MEMOS_DOMAIN, "Recordings/20230102 030405-77778888.m4a", _m4a())
    return writer.finalize()


def _stored(backup_dir, path):
    fid = file_id(VOICE_MEMOS_DOMAIN, path)
    return Path(backup_dir) / fid[:2] / fid


@pytest.mark.parametrize("password", [None, "pw"])
def test_a_file_missing_from_the_backups_folder(tmp_path, password):
    backup_dir = _real(tmp_path, password)
    _stored(backup_dir, f"Recordings/{OLD}").unlink()
    accessor = open_local_backup(str(backup_dir), password=password)
    try:
        audio = VoiceMemoExtractor().audio(accessor)
        assert audio.memo(2)["audio_available"] is True  # the manifest lists it
        assert audio.fetch(2) == (None, "missing_from_folder")
        assert audio.fetch(1)[0] and audio.fetch(3)[0]
    finally:
        accessor.cleanup()


def test_a_file_that_wont_decrypt_is_unreadable(tmp_path):
    backup_dir = _real(tmp_path, "pw")
    stored = _stored(backup_dir, f"Recordings/{OLD}")
    stored.write_bytes(stored.read_bytes()[:-5])  # no longer whole AES blocks
    accessor = open_local_backup(str(backup_dir), password="pw")
    try:
        audio = VoiceMemoExtractor().audio(accessor)
        assert audio.memo(2)["audio_available"] is True
        assert audio.fetch(2) == (None, "unreadable")
        path, why = audio.fetch(1)
        assert why is None and Path(path).read_bytes() == _m4a()
    finally:
        accessor.cleanup()
