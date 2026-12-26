"""Photo kinds: a Live Photo or a screenshot is a still (ZKIND 0) told apart by ZKINDSUBTYPE.

In Photos.sqlite ZKIND is 0 for every still and 1 for every video; ZKINDSUBTYPE then says
which kind of still: 2 for a Live Photo, 10 for a screenshot (0 for a plain photo, 1 for a
panorama). Reading ZKIND alone listed every Live Photo and screenshot as a plain photo, so
the app's Live Photos and Screenshots filters were always empty.
"""

import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.photos import PhotoExtractor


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


def _photos(tmp_path, *kinds, subtype_column=True):
    """A Photos.sqlite with one asset per (ZKIND, ZKINDSUBTYPE) in ``kinds``."""
    path = str(tmp_path / "Photos.sqlite")
    conn = sqlite3.connect(path)
    subtype = "ZKINDSUBTYPE INTEGER," if subtype_column else ""
    conn.executescript(
        f"""
        CREATE TABLE ZASSET (
            Z_PK INTEGER PRIMARY KEY, ZUUID VARCHAR, ZFILENAME VARCHAR, ZDIRECTORY VARCHAR, ZKIND INTEGER,
            {subtype} ZDATECREATED TIMESTAMP, ZTRASHEDSTATE INTEGER
        );
        CREATE TABLE ZGENERICALBUM (Z_PK INTEGER PRIMARY KEY, ZTITLE VARCHAR, ZKIND INTEGER);
        """
    )
    for pk, (kind, kind_subtype) in enumerate(kinds, start=1):
        values = [pk, f"A-{pk}", f"IMG_{pk:04}.HEIC", "DCIM/100APPLE", kind]
        if subtype_column:
            values.append(kind_subtype)
        values += [705_373_000.0 + pk, 0]
        conn.execute(f"INSERT INTO ZASSET VALUES ({', '.join('?' * len(values))})", values)
    conn.commit()
    conn.close()
    return _FakeBackup(path)


def _kinds(backup):
    photos = PhotoExtractor().list_photos(backup)["photos"]
    return {p["uuid"]: p["kind"] for p in photos}


def test_live_photo_is_a_still_with_subtype_2(tmp_path):
    backup = _photos(tmp_path, (0, 0), (0, 2))
    assert _kinds(backup) == {"A-1": "photo", "A-2": "live_photo"}


def test_screenshot_is_a_still_with_subtype_10(tmp_path):
    backup = _photos(tmp_path, (0, 10), (0, 1))
    assert _kinds(backup) == {"A-1": "screenshot", "A-2": "photo"}  # 1 is a panorama


def test_videos_stay_videos_whatever_their_subtype(tmp_path):
    # 101 and 102 are slow-motion and time-lapse videos
    backup = _photos(tmp_path, (1, 0), (1, 101), (1, 102))
    assert set(_kinds(backup).values()) == {"video"}


def test_a_null_subtype_is_a_plain_photo(tmp_path):
    backup = _photos(tmp_path, (0, None), (None, None))
    assert _kinds(backup) == {"A-1": "photo", "A-2": "photo"}


def test_without_the_subtype_column_the_kind_comes_from_zkind(tmp_path):
    backup = _photos(tmp_path, (0, None), (1, None), subtype_column=False)
    assert _kinds(backup) == {"A-1": "photo", "A-2": "video"}
