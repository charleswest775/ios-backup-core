"""Whether a photo was edited, in every Photos library whose tables we have.

iOS 26 has ZADJUSTMENTSSTATE where iOS 17 had ZHASADJUSTMENTS (Photos' index "...FilteredByHasAdjustments"
is on the one and then the other), and every photo there read as never edited.
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.photos import PhotoExtractor, asset_table  # noqa: E402

SCHEMAS = Path(__file__).parent.parent / "backupgen" / "schemas"
VERSIONS = sorted(p.parent.name for p in SCHEMAS.glob("*/Photos.sqlite.json"))


class _Backup:
    def __init__(self, path):
        self.path = path

    def get_file(self, relative_path, domain="HomeDomain"):
        return self.path if relative_path == "Media/PhotoData/Photos.sqlite" else None


def _statements(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "sql" and isinstance(value, str):
                yield value
            else:
                yield from _statements(value)
    elif isinstance(node, list):
        for value in node:
            yield from _statements(value)


def _edited(tmp_path, version, states):
    """{file name: has_adjustments} for a photo with each of ``states`` in the version's own column."""
    path = str(tmp_path / "Photos.sqlite")
    conn = sqlite3.connect(path)
    for sql in _statements(json.loads((SCHEMAS / version / "Photos.sqlite.json").read_text(encoding="utf-8"))):
        if sql.startswith(("CREATE TABLE ZASSET ", "CREATE TABLE ZGENERICASSET ", "CREATE TABLE ZGENERICALBUM ")):
            conn.execute(sql)
    table = asset_table(conn)
    columns = {c[1] for c in conn.execute(f"PRAGMA table_info({table})")}
    column, = columns & {"ZHASADJUSTMENTS", "ZADJUSTMENTSSTATE"}
    for name, state in states.items():
        conn.execute(f"INSERT INTO {table} (ZFILENAME, ZDIRECTORY, ZKIND, ZTRASHEDSTATE, {column})"
                     " VALUES (?, 'DCIM/100APPLE', 0, 0, ?)", (name, state))
    conn.commit()
    conn.close()
    return {p["filename"]: p["has_adjustments"] for p in PhotoExtractor().list_photos(_Backup(path))["photos"]}


@pytest.mark.parametrize("version", VERSIONS)
def test_an_edited_photo_is_told_from_one_that_is_not(tmp_path, version):
    edited = 2 if version == "ios-26.5" else 1
    assert _edited(tmp_path, version, {"as-taken": 0, "edited": edited, "unsaid": None}) == {
        "as-taken": False, "edited": True, "unsaid": False}


def test_a_change_the_camera_made_by_itself_counts_too(tmp_path):
    # PHAssetAdjustmentsState in Apple's PhotosTypes.h: 0 none, 2 the user's, 3 the camera's own
    assert _edited(tmp_path, "ios-26.5", {"camera": 3}) == {"camera": True}
