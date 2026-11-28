"""open_local_backup has iphone-backup-decrypt look each file up by its path.

iphone-backup-decrypt finds one file with "relativePath = ? AND domain LIKE ? AND flags=1", which
can use Manifest.db's index on relativePath or its index on flags (FilesFlagsIdx). With no
statistics SQLite picks flags, which nearly every row has, so each lookup reads every row.
open_local_backup drops FilesFlagsIdx from the decrypted temporary copy of Manifest.db, never from
the backup itself, and a backup still opens, more slowly, if it can't.

Each backup here is built by hand with backupgen's BackupWriter; every value is made up.
"""

import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, ROOT)

from backupgen.container import BackupWriter, Device  # noqa: E402
from ios_backup_core import backup  # noqa: E402
from ios_backup_core.backup import open_local_backup  # noqa: E402

PASSWORD = "copper kettle"
FILES = {
    ("HomeDomain", "Library/Preferences/com.example.kettle.plist"): b"kettle settings",
    ("MediaDomain", "Media/DCIM/117APPLE/IMG_6619.HEIC"): b"not really a photo",
    ("AppDomain-com.example.atlas", "Documents/maps/route-9.json"): b'{"stops": 4}',
}


@pytest.fixture
def backup_dir(tmp_path) -> Path:
    device = Device(name="Garden iPhone", product_type="iPhone15,4", product_name="iPhone 15",
                    ios="17.3", build="21D50", phone_number="+44 7700 900863")
    writer = BackupWriter(tmp_path / "out", device, datetime(2024, 5, 19, 8, 47, tzinfo=timezone.utc), "17.3",
                          password=PASSWORD, seed=23)
    for (domain, path), data in FILES.items():
        writer.add_file(domain, path, data)
    return writer.finalize()


def _look_up(accessor, domain: str, path: str) -> tuple[bytes, str]:
    """The file's bytes, and the plan of the query iphone-backup-decrypt ran to find it."""
    library = accessor._decrypted_backup
    ran = []
    library._temp_manifest_db_conn.set_trace_callback(ran.append)
    try:
        local = accessor.get_file(path, domain)
    finally:
        library._temp_manifest_db_conn.set_trace_callback(None)
    lookup = [sql for sql in ran if "relativePath" in sql and "LIMIT 1" in sql]
    assert local and lookup, ran
    with library.manifest_db_cursor() as cur:
        plan = " | ".join(row[-1] for row in cur.execute("EXPLAIN QUERY PLAN " + lookup[-1].strip().rstrip(";")))
    return Path(local).read_bytes(), plan


def _has_flags_index(accessor) -> bool:
    with accessor._decrypted_backup.manifest_db_cursor() as cur:
        found = cur.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'FilesFlagsIdx'").fetchone()
    return found is not None


def test_a_files_lookup_goes_by_its_path(backup_dir):
    manifest = (backup_dir / "Manifest.db").read_bytes()
    accessor = open_local_backup(str(backup_dir), password=PASSWORD)
    try:
        assert not _has_flags_index(accessor)
        for (domain, path), data in FILES.items():
            found, plan = _look_up(accessor, domain, path)
            assert found == data
            assert "FilesRelativePathIdx" in plan and "FilesFlagsIdx" not in plan, plan
    finally:
        accessor.cleanup()
    assert (backup_dir / "Manifest.db").read_bytes() == manifest  # only the decrypted copy changes


def test_a_backup_still_opens_if_lookups_cant_be_sped_up(backup_dir, monkeypatch, capsys):
    real = backup.EncryptedBackup.manifest_db_cursor
    calls = []

    def flaky(self):
        calls.append(1)
        if len(calls) == 1:  # the password check works; the speed-up after it doesn't
            return real(self)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(backup.EncryptedBackup, "manifest_db_cursor", flaky)
    accessor = open_local_backup(str(backup_dir), password=PASSWORD)
    try:
        assert len(calls) == 2
        assert "couldn't speed up file lookups" in capsys.readouterr().err
        monkeypatch.undo()
        assert _has_flags_index(accessor)  # left as it was: slower, still working
        for (domain, path), data in FILES.items():
            assert _look_up(accessor, domain, path)[0] == data
    finally:
        accessor.cleanup()
