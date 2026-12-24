"""The Files app's files (On My iPhone): listing them from the manifest, and getting each one out.

All data is made up.
"""

import os
import plistlib
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device, file_id  # noqa: E402
from backupgen.legacy import generate_legacy  # noqa: E402
from ios_backup_core.backup import BackupReader, open_local_backup  # noqa: E402
from ios_backup_core.extractors.files import FILES_DOMAIN, FilesExtractor  # noqa: E402

MADE = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
FILES = {
    "Lease.pdf": b"%PDF-1.4 lease",
    "Downloads/50%_off (1).PDF": b"%PDF-1.4 coupon",
    "Trips/Italy/Hôtel.txt": "Hôtel".encode(),
    "Trips/Italy/README": b"no extension",
    "empty.txt": b"",
    ".Trash/Old/draft.txt": b"thrown away",
}
NOT_FILES = {
    (FILES_DOMAIN, "File Provider Storage/.DS_Store"): b"x",
    (FILES_DOMAIN, "Library/Preferences/settings.plist"): b"x",
    (FILES_DOMAIN, "file provider storage/other case.txt"): b"x",
    ("AppDomain-com.example.player", "Documents/movie.txt"): b"x",
}


def _backup(tmp_path, password=None, files=None):
    device = Device(name="Test iPhone", product_type="iPhone15,4", product_name="iPhone 15",
                    ios="26.5", build="23F100", phone_number="+1 555 0100")
    writer = BackupWriter(tmp_path / "out", device, MADE, "17.3", password=password, seed=5)
    for path, data in (FILES if files is None else files).items():
        writer.add_file(FILES_DOMAIN, f"File Provider Storage/{path}", data)
    for (domain, path), data in NOT_FILES.items():
        writer.add_file(domain, path, data)
    return writer.finalize()


@pytest.fixture(params=[None, "pw"], ids=["plain", "encrypted"])
def backup(request, tmp_path):
    accessor = open_local_backup(str(_backup(tmp_path, request.param)), password=request.param)
    yield accessor
    accessor.cleanup()


def test_every_file_with_its_folder_size_and_dates(backup):
    result = FilesExtractor().list_files(backup)
    assert "empty_reason" not in result
    assert [(f["folder"], f["name"], f["extension"], f["is_deleted"]) for f in result["files"]] == [
        ("", "empty.txt", "txt", False),
        ("", "Lease.pdf", "pdf", False),
        ("Downloads", "50%_off (1).PDF", "pdf", False),
        ("Trips/Italy", "Hôtel.txt", "txt", False),
        ("Trips/Italy", "README", None, False),
        ("Old", "draft.txt", "txt", True),
    ]
    lease = result["files"][1]
    assert lease["id"] == file_id(FILES_DOMAIN, "File Provider Storage/Lease.pdf")
    assert lease["size"] == len(FILES["Lease.pdf"])
    assert lease["modified"] == lease["created"] == "2026-12-01T09:30:00+00:00"
    assert BackupReader(backup).files() == result


def test_each_file_comes_out_as_it_was(backup):
    reading = FilesExtractor().reading(backup)
    for record in reading.result["files"]:
        path, why = reading.fetch(record["id"])
        folder = (".Trash/" if record["is_deleted"] else "") + (record["folder"] + "/" if record["folder"] else "")
        assert why is None and Path(path).read_bytes() == FILES[folder + record["name"]]


@pytest.mark.parametrize("wrong", [None, 3, "", "nope", ["x"], file_id(FILES_DOMAIN, "Library/Preferences/settings.plist")])
def test_only_a_listed_file_can_be_fetched(backup, wrong):
    assert FilesExtractor().reading(backup).fetch(wrong) == (None, "not_found")


@pytest.mark.parametrize("password", [None, "pw"])
def test_why_a_file_cant_be_had(tmp_path, password):
    folder = _backup(tmp_path, password)
    lease = file_id(FILES_DOMAIN, "File Provider Storage/Lease.pdf")
    (folder / lease[:2] / lease).unlink()
    accessor = open_local_backup(str(folder), password=password)
    try:
        assert FilesExtractor().reading(accessor).fetch(lease) == (None, "missing_from_folder")
    finally:
        accessor.cleanup()


def test_a_file_that_wont_decrypt_is_unreadable(tmp_path):
    folder = _backup(tmp_path, "pw")
    lease = file_id(FILES_DOMAIN, "File Provider Storage/Lease.pdf")
    stored = folder / lease[:2] / lease
    stored.write_bytes(stored.read_bytes()[:-5])  # no longer whole AES blocks
    accessor = open_local_backup(str(folder), password="pw")
    try:
        assert FilesExtractor().reading(accessor).fetch(lease) == (None, "unreadable")
    finally:
        accessor.cleanup()


def test_nothing_in_files(tmp_path):
    accessor = open_local_backup(str(_backup(tmp_path, files={})))
    assert FilesExtractor().list_files(accessor) == {"files": [], "empty_reason": "no_files"}


def test_a_damaged_record_still_lists_its_file(tmp_path):
    folder = _backup(tmp_path)
    conn = sqlite3.connect(folder / "Manifest.db")
    odd = plistlib.dumps({"$objects": ["$null", {"Size": "big", "LastModified": -5, "Birth": 10**30 % 2**63}],
                          "$top": {"root": plistlib.UID(1)}}, fmt=plistlib.FMT_BINARY)
    for path, blob in (("Lease.pdf", b"not a plist"), ("empty.txt", None), ("Trips/Italy/README", odd)):
        conn.execute("UPDATE Files SET file = ? WHERE relativePath = ?", (blob, f"File Provider Storage/{path}"))
    conn.commit()
    conn.close()
    accessor = open_local_backup(str(folder))
    files = {f["name"]: f for f in FilesExtractor().list_files(accessor)["files"]}
    assert len(files) == len(FILES)
    for name in ("Lease.pdf", "empty.txt", "README"):
        assert files[name]["size"] is files[name]["modified"] is files[name]["created"] is None


@pytest.mark.parametrize("password", [None, "pw"])
def test_details_on_an_ios_9_backup(tmp_path, password):
    accessor = open_local_backup(str(generate_legacy(tmp_path, ios="9.3.5", password=password)), password=password)
    try:
        listed = accessor.list_files(domain="HomeDomain", details=True)
        assert listed and all(isinstance(f["size"], int) and f["modified"] for f in listed)
        one = next(f for f in listed if f["size"])
        assert os.path.getsize(accessor.get_file(one["path"], domain="HomeDomain")) == one["size"]
    finally:
        accessor.cleanup()
