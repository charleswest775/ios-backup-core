"""An encrypted backup's decrypted copies are kept to a budget, and a full temp folder isn't "missing".

In-app report OE-270: on Linux, where /tmp was a 3.7 GB memory disk, saving 167
voice memos from an encrypted backup decrypted each one into /tmp and kept every
copy, so the last 20 failed with "[Errno 122] Disk quota exceeded". Each failure
was remembered as "not in the backup" for the rest of the session, so the
WhatsApp photos opened later in it were all "not in this backup" too.

Each backup here is built by hand with backupgen's BackupWriter; every value is made up.
A "small drive" stands in for the full temp folder: it refuses a write that
would take the temp folder past its size, as the kernel does.
"""

import errno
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
from ios_backup_core import backup as backup_module  # noqa: E402
from ios_backup_core.backup import open_local_backup  # noqa: E402

PASSWORD = "lantern harbour"
MEMOS = "AppDomainGroup-group.com.apple.VoiceMemos.shared"
SIZE = 1000  # bytes in each recording
RECORDINGS = [f"Recordings/2023071{i} 0948{i:02d}-9EB4C9D{i}.m4a" for i in range(10)]
DB = ("HomeDomain", "Library/Kettle/kettle.sqlite")


def _sqlite_bytes(tmp_path) -> bytes:
    path = tmp_path / "kettle.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (?)", ("x" * 5000,))
    conn.commit()
    conn.close()
    return path.read_bytes()


@pytest.fixture(scope="module")
def backup_dir(tmp_path_factory) -> Path:
    tmp = tmp_path_factory.mktemp("decrypted-copies")
    device = Device(name="Harbour iPhone", product_type="iPhone15,4", product_name="iPhone 15",
                    ios="17.3", build="21D50", phone_number="+44 7700 900417")
    writer = BackupWriter(tmp / "out", device, datetime(2024, 5, 19, 8, 47, tzinfo=timezone.utc), "17.3",
                          password=PASSWORD, seed=41)
    for i, path in enumerate(RECORDINGS):
        writer.add_file(MEMOS, path, bytes([65 + i]) * SIZE)
    writer.add_file(DB[0], DB[1], _sqlite_bytes(tmp))
    return writer.finalize()


@pytest.fixture
def accessor(backup_dir):
    opened = open_local_backup(str(backup_dir), password=PASSWORD)
    yield opened
    opened.cleanup()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def wait(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(backup_module.time, "monotonic", fake)
    return fake


def _temp_bytes(accessor) -> int:
    total = 0
    for folder, _, names in os.walk(accessor._temp_dir):
        total += sum(os.path.getsize(os.path.join(folder, name)) for name in names)
    return total


def small_drive(accessor, room: int):
    """Make the temp folder refuse writes that would take it past ``room`` bytes. Returns a setter."""
    library = accessor._decrypted_backup
    extract = library.extract_file
    limit = {"room": room}

    def extract_file(*, relative_path, domain_like=None, output_filename):
        extract(relative_path=relative_path, domain_like=domain_like, output_filename=output_filename)
        if _temp_bytes(accessor) > limit["room"]:
            raise OSError(errno.EDQUOT, "Disk quota exceeded")  # (the half-written file is still there)

    library.extract_file = extract_file
    return lambda new_room: limit.update(room=new_room)


def _get(accessor, i):
    return accessor.get_file(RECORDINGS[i], MEMOS)


def test_temp_folder_is_named_after_this_process(accessor):
    assert os.path.basename(accessor._temp_dir).startswith(f"iosbackup_{os.getpid()}-")
    assert backup_module.temp_dir_prefix() == f"iosbackup_{os.getpid()}-"


def test_a_save_that_fills_the_temp_folder_makes_room_and_goes_on(accessor, clock):
    # Wolfram's save: the temp folder has room for 3.5 recordings, and 10 are saved one after another.
    small_drive(accessor, room=3500)
    accessor.budget_bytes = 10 ** 9  # the budget isn't what saves it here
    for i in range(len(RECORDINGS)):
        path = _get(accessor, i)
        assert path, (i, accessor.file_error(RECORDINGS[i], MEMOS))
        assert Path(path).read_bytes() == bytes([65 + i]) * SIZE
        clock.wait(3)


def test_no_room_even_after_making_room_is_said_and_not_remembered_as_missing(accessor, clock):
    set_room = small_drive(accessor, room=SIZE // 2)  # not even one recording fits
    assert _get(accessor, 0) is None
    assert accessor.file_error(RECORDINGS[0], MEMOS) == "no_space"
    assert not os.listdir(accessor._temp_dir)  # the half-written file isn't left
    set_room(10 ** 9)  # room is freed
    clock.wait(1)
    path = _get(accessor, 0)
    assert path and Path(path).read_bytes() == b"A" * SIZE
    assert accessor.file_error(RECORDINGS[0], MEMOS) is None


def test_a_file_the_backup_does_not_list_is_still_remembered_as_missing(accessor):
    assert accessor.get_file("Recordings/never recorded.m4a", MEMOS) is None
    assert accessor.file_error("Recordings/never recorded.m4a", MEMOS) is None
    assert accessor._file_cache[f"{MEMOS}:Recordings/never recorded.m4a"] is None


def test_copies_are_kept_to_the_budget_once_not_in_use(accessor, clock):
    accessor.budget_bytes = 2500
    paths = []
    for i in range(6):
        paths.append(_get(accessor, i))
        clock.wait(backup_module.IN_USE_SECONDS + 1)
    kept = [p for p in paths if os.path.exists(p)]
    assert kept == paths[-2:]  # the two handed out last (2000 bytes)
    assert accessor._copies_bytes == 2 * SIZE
    # One that went is decrypted again when asked for.
    again = _get(accessor, 0)
    assert again and Path(again).read_bytes() == b"A" * SIZE


def test_copies_in_use_are_kept_past_the_budget(accessor, clock):
    accessor.budget_bytes = 2500
    paths = []
    for i in range(6):
        paths.append(_get(accessor, i))
        clock.wait(5)  # all handed out within the last IN_USE_SECONDS: may be playing
    assert all(os.path.exists(p) for p in paths)


def test_a_saves_own_copies_go_once_past_the_budget(accessor, clock):
    accessor.budget_bytes = 2500
    on_screen = _get(accessor, 9)  # a recording playing before the save
    with accessor.transient_copies():
        for i in range(6):
            assert _get(accessor, i)
            clock.wait(3)
    assert os.path.exists(on_screen)  # made before the save: left as it was
    assert accessor._copies_bytes <= 2500 + SIZE  # about one file past the budget at most, not six


def test_a_copy_used_again_outside_the_save_is_no_longer_transient(accessor, clock):
    accessor.budget_bytes = 0
    with accessor.transient_copies():
        saved = _get(accessor, 0)
    shown = _get(accessor, 0)  # then shown on screen
    assert shown == saved
    clock.wait(3)
    _get(accessor, 1)
    assert os.path.exists(saved)


def test_databases_are_never_deleted_to_make_room(accessor, clock):
    accessor.budget_bytes = 0
    db = accessor.get_file(DB[1], DB[0])
    assert db and Path(db).read_bytes().startswith(b"SQLite format 3\x00")
    clock.wait(backup_module.IN_USE_SECONDS + 1)
    with accessor.transient_copies():
        for i in range(3):
            _get(accessor, i)
            clock.wait(3)
    assert accessor._make_room(urgent=True) or True
    assert os.path.exists(db)
    assert db not in accessor._copies


def test_a_held_copy_stays_when_room_runs_out(accessor, clock):
    playing = _get(accessor, 0)
    accessor.hold(playing)
    clock.wait(60)
    other = _get(accessor, 1)
    clock.wait(60)
    assert accessor._make_room(urgent=True)
    assert os.path.exists(playing)
    assert not os.path.exists(other)
    clock.wait(backup_module.IN_USE_SECONDS)
    accessor._make_room(urgent=True)
    assert not os.path.exists(playing)  # held for IN_USE_SECONDS, not for ever


def test_drop_copy_deletes_now_and_get_file_decrypts_again(accessor):
    path = _get(accessor, 3)
    assert accessor.drop_copy(path)
    assert not os.path.exists(path) and accessor._copies_bytes == 0
    again = _get(accessor, 3)
    assert again and Path(again).read_bytes() == b"D" * SIZE
    assert not accessor.drop_copy("/not/a/copy")


def test_a_file_missing_from_the_folder_is_said_and_tried_again(accessor, backup_dir):
    file_id = next(e["hash"] for e in accessor.list_files(domain=MEMOS) if e["path"] == RECORDINGS[5])
    stored = backup_dir / file_id[:2] / file_id
    moved = stored.with_name(stored.name + ".away")
    stored.rename(moved)  # a drive unplugged, or a copy of the folder that left files behind
    try:
        assert _get(accessor, 5) is None
        assert accessor.file_error(RECORDINGS[5], MEMOS) == "missing_from_folder"
    finally:
        moved.rename(stored)
    path = _get(accessor, 5)  # plugged back in
    assert path and Path(path).read_bytes() == b"F" * SIZE


def test_a_copy_removed_by_a_cleaner_is_decrypted_again(accessor):
    path = _get(accessor, 2)
    os.remove(path)
    again = _get(accessor, 2)
    assert again and Path(again).read_bytes() == b"C" * SIZE
    assert accessor._copies_bytes == SIZE


def test_cleanup_forgets_the_copies(accessor):
    _get(accessor, 0)
    accessor.cleanup()
    assert accessor._copies_bytes == 0 and not accessor._copies
    path = _get(accessor, 0)
    assert path and Path(path).read_bytes() == b"A" * SIZE
