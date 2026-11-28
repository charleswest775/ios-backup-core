"""A backup with no "Last Backup Date" in Info.plist is dated by its last Status.plist.

Not every program that makes backups writes "Last Backup Date" in Info.plist (pymobiledevice3,
which OpenExtract backs up with, doesn't). The Status.plist written at the end of a backup still
has the date, but only once the backup has finished: it says "finished", no Snapshot folder is
left and Manifest.plist isn't empty. Before that, its date is the try's, so the backup has none.

Each backup here is built by hand with backupgen's BackupWriter; every value is made up.
"""

import os
import plistlib
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device  # noqa: E402
from ios_backup_core.backup import BackupReader, _read_backup_info, open_local_backup  # noqa: E402

PASSWORD = "lantern"
MADE = datetime(2021, 9, 14, 17, 25, tzinfo=timezone.utc)  # Manifest.plist's date, and Info.plist's if it has one
FINISHED = datetime(2021, 9, 14, 18, 2, 37)                # Status.plist's (plists hold UTC)


def _edit(path: Path, change) -> None:
    """Change a plist in place, keeping its format."""
    raw = path.read_bytes()
    data = plistlib.loads(raw)
    change(data)
    path.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY if raw.startswith(b"bplist") else plistlib.FMT_XML))


def _backup(tmp_path: Path, password=None) -> Path:
    """A finished backup whose Info.plist has no "Last Backup Date" and whose Status.plist has its own date."""
    device = Device(name="Workshop iPhone", product_type="iPhone14,5", product_name="iPhone 13",
                    ios="15.3.1", build="19D52", phone_number="+44 7700 900417")
    writer = BackupWriter(tmp_path / "out", device, MADE, "15.3.1", password=password, seed=7)
    writer.add_file("HomeDomain", "Library/Preferences/com.example.lantern.plist", b"made up")
    backup_dir = writer.finalize()
    _edit(backup_dir / "Info.plist", lambda info: info.pop("Last Backup Date"))
    _edit(backup_dir / "Status.plist", lambda status: status.update(Date=FINISHED))
    return backup_dir


def _last_backup(backup_dir: Path) -> str:
    return _read_backup_info(str(backup_dir))["last_backup"]


@pytest.mark.parametrize("password", [None, PASSWORD], ids=["plain", "encrypted"])
def test_a_backup_without_last_backup_date_is_dated_by_status_plist(tmp_path, password):
    backup_dir = _backup(tmp_path, password)
    assert _last_backup(backup_dir) == FINISHED.isoformat()
    accessor = open_local_backup(str(backup_dir), password=password)
    try:
        assert accessor.info["last_backup"] == FINISHED.isoformat()
    finally:
        accessor.cleanup()
    reader = BackupReader.from_path(str(backup_dir), password=password)
    try:
        assert reader._accessor.info["last_backup"] == FINISHED.isoformat()
    finally:
        reader._accessor.cleanup()


def test_info_plists_date_comes_first(tmp_path):
    backup_dir = _backup(tmp_path)
    in_info = MADE.astimezone(timezone.utc).replace(tzinfo=None)
    _edit(backup_dir / "Info.plist", lambda info: info.update({"Last Backup Date": in_info}))
    assert _last_backup(backup_dir) == in_info.isoformat()
    _edit(backup_dir / "Info.plist", lambda info: info.pop("Last Backup Date"))
    assert _last_backup(backup_dir) == FINISHED.isoformat()


@pytest.mark.parametrize("status", [
    None, b"", b"not a plist", [1], {"SnapshotState": "finished"}, {"SnapshotState": "finished", "Date": "yesterday"},
], ids=["missing", "empty", "not a plist", "not a dictionary", "no date", "a date that isn't one"])
def test_no_date_without_one_in_status_plist(tmp_path, status):
    backup_dir = _backup(tmp_path)
    assert _last_backup(backup_dir) == FINISHED.isoformat()
    if status is None:
        (backup_dir / "Status.plist").unlink()
    else:
        (backup_dir / "Status.plist").write_bytes(status if isinstance(status, bytes) else plistlib.dumps(status))
    info = _read_backup_info(str(backup_dir))
    assert info["last_backup"] == "" and info["udid"] == backup_dir.name


@pytest.mark.parametrize("unfinished", ["uploading", "snapshot folder left", "empty Manifest.plist"])
def test_no_date_from_a_backup_that_may_not_have_finished(tmp_path, unfinished):
    backup_dir = _backup(tmp_path)
    assert _last_backup(backup_dir) == FINISHED.isoformat()
    if unfinished == "uploading":
        _edit(backup_dir / "Status.plist", lambda status: status.update(SnapshotState="uploading"))
    elif unfinished == "snapshot folder left":
        (backup_dir / "Snapshot").mkdir()
    else:
        (backup_dir / "Manifest.plist").write_bytes(b"")
    assert _last_backup(backup_dir) == ""
