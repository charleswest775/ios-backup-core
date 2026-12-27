"""What kind of photo an asset is: ZKIND tells a still from a video, ZKINDSUBTYPE the rest.

OpenExtract's Live Photos and Screenshots lists were always empty: the kind came from ZKIND alone,
which is 0 for a photo, a Live Photo and a screenshot alike (in-app report OE-379).
"""

import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.photos import PhotoExtractor, asset_kind


class _FakeBackup:
    encrypted = False

    def __init__(self, photos_db: str):
        self.photos_db = photos_db

    def get_file(self, relative_path, domain="HomeDomain"):
        if (domain, relative_path) == ("CameraRollDomain", "Media/PhotoData/Photos.sqlite"):
            return self.photos_db
        return None

    def list_files(self, domain=None, path_like=None):
        return []


def _library(tmp_path, rows, table="ZASSET", subtype=True):
    """A Photos library with an asset for each (file name, ZKIND, ZKINDSUBTYPE)."""
    path = str(tmp_path / "Photos.sqlite")
    conn = sqlite3.connect(path)
    conn.execute(
        f"CREATE TABLE {table} (Z_PK INTEGER PRIMARY KEY, ZUUID VARCHAR, ZFILENAME VARCHAR, ZDIRECTORY VARCHAR, "
        f"ZKIND INTEGER, {'ZKINDSUBTYPE INTEGER, ' if subtype else ''}ZDATECREATED TIMESTAMP, ZTRASHEDSTATE INTEGER)"
    )
    conn.execute("CREATE TABLE ZGENERICALBUM (Z_PK INTEGER PRIMARY KEY, ZTITLE VARCHAR, ZKIND INTEGER)")
    for pk, (name, kind, sub) in enumerate(rows, start=1):
        values = [pk, f"A-{pk}", name, "DCIM/100APPLE", kind, *([sub] if subtype else []), 705_373_000.0 + pk, 0]
        conn.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(values))})", values)
    conn.commit()
    conn.close()
    return _FakeBackup(path)


ROWS = [
    ("IMG_0001.HEIC", 0, 0),
    ("IMG_0002.HEIC", 0, 2),
    ("IMG_0003.PNG", 0, 10),
    ("IMG_0004.MOV", 1, 0),
    ("IMG_0005.HEIC", 0, None),
]


@pytest.mark.parametrize("table", ["ZASSET", "ZGENERICASSET"])
def test_live_photos_and_screenshots_are_told_from_photos(tmp_path, table):
    photos = PhotoExtractor().list_photos(_library(tmp_path, ROWS, table))["photos"]
    assert {p["filename"]: p["kind"] for p in photos} == {
        "IMG_0001.HEIC": "photo",
        "IMG_0002.HEIC": "live_photo",
        "IMG_0003.PNG": "screenshot",
        "IMG_0004.MOV": "video",
        "IMG_0005.HEIC": "photo",
    }


def test_a_library_without_the_subtype_lists_stills_as_photos(tmp_path):
    photos = PhotoExtractor().list_photos(_library(tmp_path, ROWS, subtype=False))["photos"]
    assert sorted(p["kind"] for p in photos) == ["photo", "photo", "photo", "photo", "video"]


def test_a_video_stays_a_video_whatever_its_subtype():
    # Slow motion, time-lapse and screen recordings are ZKIND 1 with subtypes of their own.
    assert {asset_kind(1, subtype) for subtype in (None, 0, 2, 10, 101, 102, 103)} == {"video"}


def test_kinds_it_does_not_know():
    assert asset_kind(None) == "photo"
    assert asset_kind(0, 1) == "photo"  # a panorama is still a photo
    assert asset_kind(7, 2) == "unknown"
