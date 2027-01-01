"""
BackupAccessor protocol and LocalBackupAccessor implementation.

Adapted from openextract/python/backup.py (OpenBackup class, lines 66-220).
Electron/sidecar-specific pieces removed. Logging stripped — library is silent.

The BackupReader high-level API wires all extractors together for convenience.
"""

import contextlib
import errno
import hashlib
import os
import plistlib
import posixpath
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Protocol, runtime_checkable

from ios_backup_core.db import connect_readonly, folder_reachable, is_io_error
from ios_backup_core.legacy_crypto import LegacyEncryptedBackup, passphrase_key_without_dpsl
from ios_backup_core.mbdb import MbdbError, build_files_db

# iphone_backup_decrypt is a soft dependency — only needed for encrypted backups.
# Its pycryptodome raises OSError, not ImportError, when it can't load one of its
# native libraries (e.g. Windows' Smart App Control blocking an unsigned DLL);
# that must not stop unencrypted backups from opening.
try:
    from iphone_backup_decrypt import EncryptedBackup  # type: ignore[import]
    _HAS_DECRYPT = True
except (ImportError, OSError):
    _HAS_DECRYPT = False

MANIFEST_DB = "Manifest.db"
# The file list of backups made by iOS 9 and earlier (see ios_backup_core.mbdb).
MANIFEST_MBDB = "Manifest.mbdb"

DAMAGED_MBDB_MESSAGE = (
    "This backup was made by iOS 9 or earlier, and its list of files "
    "(Manifest.mbdb) is damaged or incomplete, so it can't be opened."
)
DAMAGED_MANIFEST_MESSAGE = (
    "This backup's list of files (Manifest.db) is damaged or can't be read, so the backup can't be opened."
)


# An encrypted backup's files are decrypted into a temp folder ("iosbackup_<process
# id>-<random>" in the system's temp folder) to be read, and each copy is kept for
# the next time it's asked for. Copies used to be kept until the backup was
# closed, however many there were, so a long session or a big save could fill the
# temp folder's drive, and on Linux, where /tmp is often a few GB of memory, it
# did: every file after that "wasn't in the backup" (in-app report OE-270). Now:
#
# - Copies are kept to DECRYPTED_BUDGET_BYTES. Past that, the copies handed out
#   longest ago are deleted (and decrypted again if asked for), never a database
#   (it may be open) nor one handed out in the last IN_USE_SECONDS: the app may be
#   playing it, or have just given it to another app.
# - Copies made inside transient_copies() (a save, which is done with each file
#   once it's written) can go once they're JUST_HANDED_OUT_SECONDS old.
# - When a file can't be decrypted for want of room, every copy not handed out in
#   the last JUST_HANDED_OUT_SECONDS (nor held with hold()) is deleted, and the file
#   is tried once more.
# - A file that couldn't be had for a reason that can pass (no room, a drive that
#   went away, a file it can't read) isn't remembered as missing: it's tried again
#   when asked for again, and file_error() says why it failed.
DECRYPTED_BUDGET_BYTES = 1024 ** 3
IN_USE_SECONDS = 10 * 60
JUST_HANDED_OUT_SECONDS = 2
TEMP_DIR_PREFIX = "iosbackup_"


def temp_dir_prefix() -> str:
    """The start of this process's temp folder name: "iosbackup_<process id>-".

    An app that stops its engine by killing it can remove folders whose process
    has ended, which hold decrypted files from that engine's backups.
    """
    return f"{TEMP_DIR_PREFIX}{os.getpid()}-"


def manifest_format(backup_dir: str) -> Optional[str]:
    """How a backup folder lists its files: "db" (iOS 10 and later), "mbdb" (iOS 9 and earlier), or None."""
    if os.path.exists(os.path.join(backup_dir, MANIFEST_DB)):
        return "db"
    if os.path.exists(os.path.join(backup_dir, MANIFEST_MBDB)):
        return "mbdb"
    return None


# ---------------------------------------------------------------------------
# BackupAccessor protocol — the interface all extractors depend on
# ---------------------------------------------------------------------------

@runtime_checkable
class BackupAccessor(Protocol):
    """Minimal interface for reading files out of an iPhone backup."""

    @property
    def backup_dir(self) -> str: ...

    @property
    def udid(self) -> str: ...

    @property
    def info(self) -> dict: ...

    @property
    def encrypted(self) -> bool: ...

    def get_file(
        self, relative_path: str, domain: str = "HomeDomain"
    ) -> Optional[str]:
        """Extract a file and return its local path, or None if not present."""
        ...

    def list_files(
        self,
        domain: Optional[str] = None,
        path_like: Optional[str] = None,
    ) -> list[dict]:
        """Return a list of file manifest entries matching the filters.

        Each entry is a dict with keys: 'hash', 'domain', 'path'.
        """
        ...


# ---------------------------------------------------------------------------
# LocalBackupAccessor — reads backups directly from disk
# ---------------------------------------------------------------------------

class LocalBackupAccessor:
    """Default implementation for reading backups from disk.

    Supports both encrypted (via iphone-backup-decrypt) and unencrypted
    iTunes/Finder backups. Adapted from OpenExtract's OpenBackup class;
    Electron-specific pieces removed.
    """

    def __init__(
        self,
        backup_dir: str,
        udid: str,
        info: dict,
        encrypted: bool,
        decrypted_backup=None,
    ):
        self._backup_dir = backup_dir
        self._udid = udid
        self._info = info
        self._encrypted = encrypted
        self._decrypted_backup = decrypted_backup
        self._manifest_db_path: Optional[str] = None
        self._manifest_conn: Optional[sqlite3.Connection] = None
        self._temp_dir = tempfile.mkdtemp(prefix=temp_dir_prefix())
        self._file_cache: dict[str, Optional[str]] = {}
        # Why a file couldn't be had this time, by cache key, when that can pass
        # ("no_space", "missing_from_folder", "unreadable"); see file_error().
        self._file_errors: dict[str, str] = {}
        # The decrypted copies that can be deleted to make room, the one handed out
        # longest ago first (databases aren't here: they may be open).
        self._copies: "OrderedDict[str, _Copy]" = OrderedDict()
        self._copies_bytes = 0
        self._held: dict[str, float] = {}  # path -> until when (time.monotonic()) hold() keeps it
        self._transient = 0  # how deep in transient_copies()
        self.budget_bytes = DECRYPTED_BUDGET_BYTES

    # -- Protocol properties -------------------------------------------------

    @property
    def backup_dir(self) -> str:
        return self._backup_dir

    @property
    def udid(self) -> str:
        return self._udid

    @property
    def info(self) -> dict:
        return self._info

    @property
    def encrypted(self) -> bool:
        return self._encrypted

    # -- Core file access ----------------------------------------------------

    def get_file(self, relative_path: str, domain: str = "HomeDomain") -> Optional[str]:
        """Extract a file from the backup and return its path on disk.

        For unencrypted backups, looks up the SHA-1 hash in Manifest.db and
        returns the direct path (no copy needed).
        For encrypted backups, delegates to iphone_backup_decrypt.
        Results are cached to avoid redundant extractions.
        """
        cache_key = f"{domain}:{relative_path}"
        if cache_key in self._file_cache:
            cached = self._file_cache[cache_key]
            if not cached:
                return None
            if os.path.exists(cached):
                self._touch(cached)
                return cached
            # Found before, gone now: a temp copy removed by a cleaner, or the
            # drive holding the backup unplugged. Look it up again instead of
            # handing out a path that can't be opened.
            del self._file_cache[cache_key]
            self._forget_copy(cached)

        output_path = os.path.join(self._temp_dir, _temp_name(domain, relative_path))

        if self._encrypted and self._decrypted_backup:
            self._file_errors.pop(cache_key, None)
            error = self._decrypt(relative_path, domain, output_path)
            if error is not None and _out_of_space(error) and self._make_room(urgent=True):
                error = self._decrypt(relative_path, domain, output_path)
            if error is not None:
                print(
                    f"[backup.get_file] extract_file failed for {domain}:{relative_path}: {error}",
                    file=sys.stderr, flush=True,
                )
                why = _why_not_had(error, self._backup_dir)
                if why:
                    # It may be had later (room freed, a drive plugged back in): don't remember it as missing.
                    self._file_errors[cache_key] = why
                else:
                    self._file_cache[cache_key] = None
                return None
            if os.path.exists(output_path):
                self._file_cache[cache_key] = output_path
                self._track(cache_key, output_path)
                self._make_room(keep=output_path)
                return output_path
        else:
            # Unencrypted: look up file hash in Manifest.db
            file_hash = self._lookup_file_hash(relative_path, domain)
            if file_hash:
                source = self.locate_file(file_hash)
                if source:
                    self._file_cache[cache_key] = source
                    return source
            if not folder_reachable(self):
                # Its drive is away (unplugged, asleep): no proof the file isn't there, so look again next time.
                return None

        self._file_cache[cache_key] = None
        return None

    def file_error(self, relative_path: str, domain: str = "HomeDomain") -> Optional[str]:
        """Why the last get_file of this file in an encrypted backup came back None, when that can pass.

        "no_space": there was no room to decrypt it, even after deleting older
        copies. "missing_from_folder": the backup lists it but its folder doesn't
        have it (or the drive went away). "unreadable": any other error reading it.
        None when it was had, wasn't asked for, or isn't in the backup at all.
        """
        return self._file_errors.get(f"{domain}:{relative_path}")

    @contextlib.contextmanager
    def transient_copies(self):
        """Inside this, newly decrypted copies are only needed until the caller is done with each.

        For a save, which writes each file before asking for the next: past the
        budget, its copies go as soon as they're JUST_HANDED_OUT_SECONDS old, so it
        needs room for about one file, not all it saves. A copy that was already
        kept before (a photo on screen) is left as it was.
        """
        self._transient += 1
        try:
            yield self
        finally:
            self._transient -= 1

    def hold(self, path: str, seconds: float = IN_USE_SECONDS) -> None:
        """Keep the decrypted copy at ``path`` for ``seconds``, even when room is short.

        For a copy handed to something outside this process, which reads it later
        or as it goes: a video the app plays straight from the temp folder.
        """
        if path in self._copies:
            self._held[path] = time.monotonic() + seconds

    def drop_copy(self, path: str) -> bool:
        """Delete the decrypted copy at ``path`` now and forget it; get_file decrypts it again if asked.

        False if ``path`` isn't one of this backup's deletable copies, or can't be
        deleted (on Windows, while something has it open).
        """
        if path not in self._copies:
            return False
        return self._drop(path)

    def locate_file(self, file_hash: str) -> Optional[str]:
        """Where an unencrypted backup keeps the file stored under *file_hash*, or None.

        iOS 10 and later keep it at <hash[:2]>/<hash>; iOS 9 and earlier
        (Manifest.mbdb backups) at <hash>, directly in the backup folder.
        """
        for source in (
            os.path.join(self._backup_dir, file_hash[:2], file_hash),
            os.path.join(self._backup_dir, file_hash),
        ):
            if os.path.isfile(source):
                return source
        return None

    def get_database(self, relative_path: str, domain: str = "HomeDomain") -> Optional[str]:
        """Return a path to a SQLite database, with its -wal beside it if it has one.

        In an unencrypted backup every file is stored under its own hash, so a
        database's -wal never sits next to it and SQLite would ignore it. When
        the backup has a non-empty -wal, both are copied into the temp dir
        under matching names; the backup itself is never written to. Decrypted
        files already land side by side in the temp dir.

        None too for a file that's empty and that the backup lists with something in it, as a copy
        that failed leaves one: SQLite opens it as a database where there's nothing.
        """
        db_path = self.get_file(relative_path, domain)
        if not db_path or (os.path.getsize(db_path) == 0 and self._listed_size(relative_path, domain)):
            return None
        wal_path = self.get_file(relative_path + "-wal", domain)
        if not wal_path or wal_path == db_path + "-wal" or os.path.getsize(wal_path) == 0:
            return db_path
        cache_key = f"db:{domain}:{relative_path}"
        copy = self._file_cache.get(cache_key)
        if copy and not (os.path.isfile(copy) and os.path.isfile(copy + "-wal")):
            # The copy went from the temp dir since it was made: copy again.
            del self._file_cache[cache_key]
        if cache_key not in self._file_cache:
            name = os.path.basename(relative_path) or "database"
            self._file_cache[cache_key] = self._copy_with_wal(db_path, wal_path, name)
        return self._file_cache[cache_key] or db_path

    def _listed_size(self, relative_path: str, domain: str) -> Optional[int]:
        """How big the backup's own list says a file is, or None when it doesn't say."""
        return next((f["size"] for f in self.list_files(domain=domain, path_like=relative_path, details=True)
                     if f["path"] == relative_path), None)

    def list_files(
        self,
        domain: Optional[str] = None,
        path_like: Optional[str] = None,
        domain_like: Optional[str] = None,
        details: bool = False,
    ) -> list[dict]:
        """List files in the backup matching optional filters.

        ``domain_like`` is an SQL LIKE pattern for the domain ("%net.whatsapp.%"),
        for reading every domain of one app in a single query. It isn't part of
        the BackupAccessor protocol: callers fall back to one ``domain`` at a time
        for an accessor that doesn't take it.

        ``details`` leaves out folders and links, and gives each file ``size`` in
        bytes, ``modified`` and ``created`` (Unix seconds), read from the
        manifest's own record of it: None for what the record doesn't say. It
        isn't part of the protocol either.
        """
        if details:
            return self._list_file_details(domain, path_like, domain_like)
        if self._encrypted and self._decrypted_backup:
            try:
                query = "SELECT fileID, domain, relativePath FROM Files WHERE flags=1"
                params: list = []
                if domain:
                    query += " AND domain = ?"
                    params.append(domain)
                if domain_like:
                    query += " AND domain LIKE ?"
                    params.append(domain_like)
                if path_like:
                    query += " AND relativePath LIKE ?"
                    params.append(path_like)
                with self._decrypted_backup.manifest_db_cursor() as cur:
                    cur.execute(query, params)
                    return [
                        {"hash": row[0], "domain": row[1], "path": row[2]}
                        for row in cur.fetchall()
                    ]
            except Exception as e:
                print(
                    f"[backup.list_files] encrypted manifest query failed: {e}",
                    file=sys.stderr, flush=True,
                )
                return []

        try:
            manifest = self._get_manifest_db()
            if not manifest:
                return []
            conn = connect_readonly(manifest, self)
            query = "SELECT fileID, domain, relativePath FROM Files WHERE 1=1"
            params = []
            if domain:
                query += " AND domain = ?"
                params.append(domain)
            if domain_like:
                query += " AND domain LIKE ?"
                params.append(domain_like)
            if path_like:
                query += " AND relativePath LIKE ?"
                params.append(path_like)

            cursor = conn.execute(query, params)
            results = [
                {"hash": row[0], "domain": row[1], "path": row[2]}
                for row in cursor.fetchall()
            ]
            conn.close()
            return results
        except Exception:
            return []

    def _list_file_details(self, domain, path_like, domain_like) -> list[dict]:
        query = "SELECT fileID, domain, relativePath, file{} FROM Files WHERE flags = 1"
        params = []
        for clause, value in (("domain = ?", domain), ("domain LIKE ?", domain_like),
                              ("relativePath LIKE ?", path_like)):
            if value:
                query += f" AND {clause}"
                params.append(value)

        def read(run) -> list[dict]:
            # A manifest built from an old backup's Manifest.mbdb has the size and date as columns instead
            columns = {row[1] for row in run("PRAGMA table_info(Files)", ()).fetchall()}
            built = {"size", "mtime"} <= columns
            found = []
            for row in run(query.format(", size, mtime" if built else ""), params).fetchall():
                record = {"size": row[4], "modified": row[5], "created": None} if built else _file_details(row[3])
                found.append({"hash": row[0], "domain": row[1], "path": row[2], **record})
            return found

        try:
            if self._encrypted and self._decrypted_backup:
                with self._decrypted_backup.manifest_db_cursor() as cur:
                    def run(sql, values):
                        cur.execute(sql, values)
                        return cur
                    return read(run)
            manifest = self._get_manifest_db()
            if not manifest:
                return []
            conn = connect_readonly(manifest, self)
            try:
                return read(conn.execute)
            finally:
                conn.close()
        except Exception as e:
            print(f"[backup.list_files] manifest query with details failed: {e}", file=sys.stderr, flush=True)
            return []

    def check_manifest(self) -> None:
        """Read the backup's list of files now, so a damaged one fails at open, not on first use.

        For a backup made by iOS 9 or earlier its Manifest.mbdb is turned into a
        database. Raises ValueError, with a message for people, if the list can't
        be read: every kind of data would look like it was never in the backup.
        An encrypted backup's list was read with its password.
        """
        if self._encrypted:
            return
        try:
            manifest = self._get_manifest_db()
        except (MbdbError, OSError) as e:
            raise ValueError(DAMAGED_MBDB_MESSAGE) from e
        if not manifest:
            return
        try:
            with contextlib.closing(connect_readonly(manifest, self)) as conn:
                conn.execute("SELECT fileID FROM Files LIMIT 1").fetchone()
        except sqlite3.Error as e:
            raise ValueError(DAMAGED_MANIFEST_MESSAGE) from e

    def cleanup(self) -> None:
        """Remove the temporary directory used for extracted files."""
        if os.path.exists(self._temp_dir):
            shutil.rmtree(self._temp_dir, ignore_errors=True)
        if getattr(self, "_copies", None):  # (not there in __del__ of an accessor whose __init__ failed)
            self._copies.clear()  # gone with the folder; get_file sees that and decrypts again
            self._copies_bytes = 0
            self._held.clear()

    def __del__(self):
        try:
            self.cleanup()
        except Exception:
            pass

    # -- Internal helpers ----------------------------------------------------

    def _ensure_temp_dir(self) -> None:
        """Make the temp dir again if something removed it while the backup was open.

        Temp-folder cleaners can do that, and copies made before it are then
        gone too (get_file and get_database notice and make them again).
        """
        os.makedirs(self._temp_dir, exist_ok=True)

    def _decrypt(self, relative_path: str, domain: str, output_path: str) -> Optional[Exception]:
        """Decrypt one file to ``output_path``; the error if it couldn't be, else None."""
        try:
            self._ensure_temp_dir()
            self._decrypted_backup.extract_file(
                relative_path=relative_path,
                domain_like=domain,
                output_filename=output_path,
            )
            return None
        except Exception as e:
            # A write that ran out of room leaves what it had written (it would only take up space).
            with contextlib.suppress(OSError):
                os.remove(output_path)
            return e

    def _track(self, cache_key: str, path: str) -> None:
        """Count a new decrypted copy toward the budget, unless it's a database (it may be open)."""
        if path in self._copies or _is_database(path):
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        self._copies[path] = _Copy(cache_key, size, time.monotonic(), self._transient > 0)
        self._copies_bytes += size

    def _touch(self, path: str) -> None:
        """A copy was handed out again: it's now the last to go. Outside a save it's no longer transient."""
        copy = self._copies.get(path)
        if copy is None:
            return
        copy.used = time.monotonic()
        if not self._transient:
            copy.transient = False
        self._copies.move_to_end(path)

    def _forget_copy(self, path: str) -> None:
        copy = self._copies.pop(path, None)
        if copy is not None:
            self._copies_bytes -= copy.size
        self._held.pop(path, None)

    def _drop(self, path: str) -> bool:
        copy = self._copies.get(path)
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError:
            return False  # open elsewhere (Windows won't delete it): leave it
        self._forget_copy(path)
        if copy is not None and self._file_cache.get(copy.key) == path:
            del self._file_cache[copy.key]
        return True

    def _make_room(self, keep: Optional[str] = None, urgent: bool = False) -> bool:
        """Delete copies, the one handed out longest ago first, to get back within the budget.

        ``urgent`` (a file couldn't be decrypted for want of room): delete every
        copy that may go, budget or not. True if anything was deleted.
        """
        now = time.monotonic()
        freed = False
        for path, copy in list(self._copies.items()):
            if not urgent and self._copies_bytes <= self.budget_bytes:
                break
            if path == keep or self._held.get(path, 0) > now:
                continue
            in_use = JUST_HANDED_OUT_SECONDS if (urgent or copy.transient) else IN_USE_SECONDS
            if now - copy.used < in_use:
                continue
            freed = self._drop(path) or freed
        return freed

    def _get_manifest_db(self) -> Optional[str]:
        """Path to the backup's file list as a Manifest.db-shaped SQLite database.

        For a backup made by iOS 9 or earlier that is a database built in the
        temp dir from its Manifest.mbdb (raises MbdbError if that can't be read).
        """
        if self._manifest_db_path and os.path.exists(self._manifest_db_path):
            return self._manifest_db_path
        manifest_path = os.path.join(self._backup_dir, MANIFEST_DB)
        if not os.path.exists(manifest_path):
            mbdb_path = os.path.join(self._backup_dir, MANIFEST_MBDB)
            if not os.path.exists(mbdb_path):
                return None
            built = os.path.join(self._temp_dir, MANIFEST_DB)
            self._ensure_temp_dir()
            build_files_db(mbdb_path, built)
            self._manifest_db_path = built
            return built
        wal_path = manifest_path + "-wal"
        if os.path.isfile(wal_path) and os.path.getsize(wal_path) > 0:
            # Finder left changes in the WAL (an interrupted backup, say).
            copy = self._copy_with_wal(manifest_path, wal_path, "Manifest.db")
            manifest_path = copy or manifest_path
        self._manifest_db_path = manifest_path
        return manifest_path

    def _copy_with_wal(self, db_path: str, wal_path: str, name: str) -> Optional[str]:
        """Copy a database and its WAL into the temp dir as <name> and <name>-wal."""
        dest_dir = None
        try:
            self._ensure_temp_dir()
            dest_dir = tempfile.mkdtemp(prefix="db_", dir=self._temp_dir)
            dest = os.path.join(dest_dir, name)
            shutil.copyfile(db_path, dest)
            shutil.copyfile(wal_path, dest + "-wal")
        except OSError as e:
            print(
                f"[backup] could not copy {name} to read its WAL, reading it without: {e}",
                file=sys.stderr, flush=True,
            )
            if dest_dir:
                shutil.rmtree(dest_dir, ignore_errors=True)
            return None
        return dest

    def _get_manifest_conn(self) -> Optional[sqlite3.Connection]:
        if self._manifest_conn is not None:
            return self._manifest_conn
        try:
            manifest = self._get_manifest_db()
            if not manifest:
                return None
            conn = connect_readonly(manifest, self)
            conn.execute("PRAGMA cache_size = -10000")
            conn.execute("PRAGMA temp_store = MEMORY")
            self._manifest_conn = conn
            return conn
        except Exception:
            return None

    def _close_manifest_conn(self) -> None:
        conn, self._manifest_conn = self._manifest_conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:  # one that lost its file may not close cleanly
                pass

    def _lookup_file_hash(self, relative_path: str, domain: str) -> Optional[str]:
        """Manifest.db's fileID for a file, or None if it isn't listed or Manifest.db can't be read.

        Manifest.db stays open between lookups. A connection that fails with
        "disk I/O error" (the backup's drive dropped out) is closed: it would go
        on failing once the drive is back (in-app report OE-337). While the
        backup's folder is there, the lookup is then tried once more on a new one.
        """
        for attempt in (1, 2):
            conn = self._get_manifest_conn()
            if not conn:
                return None
            try:
                row = conn.execute(
                    "SELECT fileID FROM Files WHERE relativePath = ? AND domain = ?",
                    (relative_path, domain),
                ).fetchone()
                return row[0] if row else None
            except Exception as e:
                if not is_io_error(e):
                    return None
                self._close_manifest_conn()
                if attempt == 2 or not folder_reachable(self):
                    return None
                print(f"[backup] Manifest.db: {e}; looking up again on a new connection",
                      file=sys.stderr, flush=True)
        return None


_SQLITE_COMPANIONS = ("-wal", "-shm", "-journal")
_SQLITE_HEADER = b"SQLite format 3\x00"


@dataclass
class _Copy:
    """A decrypted copy that may be deleted to make room."""
    key: str  # its key in _file_cache
    size: int
    used: float  # time.monotonic() when last handed out
    transient: bool  # made inside transient_copies() and not handed out since outside it


def _file_details(blob) -> dict:
    """Size, modified and created from Manifest.db's record of a file (an archived MBFile)."""
    details = {"size": None, "modified": None, "created": None}
    try:
        archive = plistlib.loads(bytes(blob))
        record = archive["$objects"][archive["$top"]["root"].data]
        for key, name in (("size", "Size"), ("modified", "LastModified"), ("created", "Birth")):
            value = record.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                details[key] = value
    except Exception:  # noqa: BLE001  the file is still listed, without them
        pass
    return details


def _is_database(path: str) -> bool:
    """A SQLite database or one of its companion files, which stay: a connection may have them open."""
    if path.endswith(_SQLITE_COMPANIONS):
        return True
    try:
        with open(path, "rb") as f:
            return f.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


def _out_of_space(error: BaseException) -> bool:
    """The drive (or the user's quota on it) had no room to write the file."""
    # ERROR_HANDLE_DISK_FULL (39) and ERROR_DISK_FULL (112) on Windows; Python maps 112 to ENOSPC.
    return isinstance(error, OSError) and (
        error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))
        or getattr(error, "winerror", None) in (39, 112))


def _why_not_had(error: BaseException, backup_dir: str) -> Optional[str]:
    """Why decrypting a file failed, if the reason can pass, or None if the file just isn't there.

    The decryptors raise a bare FileNotFoundError (no errno) for a file the
    backup doesn't list; anything else that isn't an OSError (a key that can't be
    unwrapped, a folder or an empty file) won't change either.
    """
    if not isinstance(error, OSError):
        return None
    if _out_of_space(error):
        return "no_space"
    if isinstance(error, FileNotFoundError):
        if error.errno is None:
            return None
        if isinstance(error.filename, str) and _is_inside(error.filename, backup_dir):
            return "missing_from_folder"
    return "unreadable"


def _is_inside(path: str, folder: str) -> bool:
    try:
        folder = os.path.abspath(folder)
        return os.path.commonpath([os.path.abspath(path), folder]) == folder
    except ValueError:  # on another drive
        return False


def _temp_name(domain: str, relative_path: str) -> str:
    """A short file name, legal on every OS, for a backup file copied to the temp dir.

    Backup paths can be long and can hold characters Windows forbids in a file
    name ("How was an iPhone set up?.pdf"), so the name is a SHA-1 of the domain
    and path, plus the original extension for callers that read it. A
    database's -wal, -shm or -journal gets its database's name plus that
    suffix, so it lands beside the database where SQLite looks for it.
    """
    base, companion = relative_path, ""
    for suffix in _SQLITE_COMPANIONS:
        if relative_path.endswith(suffix):
            base, companion = relative_path[: -len(suffix)], suffix
            break
    digest = hashlib.sha1(f"{domain}-{base}".encode()).hexdigest()
    ext = posixpath.splitext(posixpath.basename(base.replace("\\", "/")))[1]
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:16]
    return f"{digest}.{ext}{companion}" if ext else digest + companion


# ---------------------------------------------------------------------------
# Factory helpers
# ---------------------------------------------------------------------------

def _status_date(backup_dir: str) -> Optional[datetime]:
    """The date in the last Status.plist the iPhone wrote (UTC, as plistlib reads it), or None.

    None too when the backup may not have finished, since Status.plist's date is then the try's,
    or pymobiledevice3's own: it writes a Status.plist saying "finished", in the computer's local
    time, before the iPhone sends anything. So only a Status.plist that says "finished", in a
    folder with no Snapshot (the iPhone removes it at the very end) and a Manifest.plist that
    isn't empty (pymobiledevice3 empties it first; the iPhone writes it near the end), counts.
    """
    try:
        with open(os.path.join(backup_dir, "Status.plist"), "rb") as f:
            status = plistlib.load(f)
        if status.get("SnapshotState") != "finished":
            return None
        if os.path.isdir(os.path.join(backup_dir, "Snapshot")):
            return None
        if os.path.getsize(os.path.join(backup_dir, "Manifest.plist")) == 0:
            return None
    except Exception:  # missing, empty or damaged
        return None
    date = status.get("Date")
    return date if isinstance(date, datetime) else None


def _read_backup_info(backup_dir: str) -> Optional[dict]:
    """Read metadata from a backup directory. Returns None if not a valid backup.

    A backup is a folder with a Manifest.db, or with a Manifest.mbdb for one
    made by iOS 9 or earlier; ``manifest_format`` says which ("db" or "mbdb").
    Info.plist and Manifest.plist have the same keys in both.
    """
    fmt = manifest_format(backup_dir)
    if fmt is None:
        return None

    info_plist = os.path.join(backup_dir, "Info.plist")
    manifest_plist = os.path.join(backup_dir, "Manifest.plist")

    info: dict = {}
    if os.path.exists(info_plist):
        try:
            with open(info_plist, "rb") as f:
                plist = plistlib.load(f)
            info = {
                "udid": plist.get("Unique Identifier", os.path.basename(backup_dir)),
                "device_name": plist.get("Device Name", "Unknown"),
                "product_type": plist.get("Product Type", "Unknown"),
                "product_version": plist.get("Product Version", "Unknown"),
                "serial_number": plist.get("Serial Number", ""),
                "phone_number": plist.get("Phone Number", ""),
                # A backup made with pymobiledevice3 (OpenExtract's) has no "Last Backup Date" in
                # Info.plist; the last Status.plist, which the iPhone writes, still has the date.
                "last_backup": plist.get("Last Backup Date") or _status_date(backup_dir) or "",
            }
            if isinstance(info["last_backup"], datetime):
                info["last_backup"] = info["last_backup"].isoformat()
        except Exception:
            info = {
                "udid": os.path.basename(backup_dir),
                "device_name": "Unknown",
                "product_type": "Unknown",
                "product_version": "Unknown",
            }
    else:
        info = {
            "udid": os.path.basename(backup_dir),
            "device_name": "Unknown",
            "product_type": "Unknown",
            "product_version": "Unknown",
            "serial_number": "",
            "phone_number": "",
            "last_backup": "",
        }

    encrypted = False
    if os.path.exists(manifest_plist):
        try:
            with open(manifest_plist, "rb") as f:
                manifest = plistlib.load(f)
            encrypted = manifest.get("IsEncrypted", False)
        except Exception:
            pass

    info["encrypted"] = encrypted
    info["backup_dir"] = backup_dir
    info["manifest_format"] = fmt
    return info


def open_local_backup(
    backup_dir: str,
    password: Optional[str] = None,
) -> "LocalBackupAccessor":
    """Open an on-disk backup and return a LocalBackupAccessor.

    A backup made by iOS 9 or earlier (Manifest.mbdb) is decrypted by
    ios_backup_core.legacy_crypto, since iphone-backup-decrypt reads only the
    encryption of iOS 10.2 and later. For one made by iOS 10.0 or 10.1,
    legacy_crypto derives the key from the password and iphone-backup-decrypt
    decrypts with it.

    Raises:
        ValueError — backup_dir does not contain a valid backup, or
                     decryption fails (wrong password included), or its list
                     of files (Manifest.db, Manifest.mbdb) is damaged.
        RuntimeError — encrypted backup requested but iphone-backup-decrypt
                       (or, for iOS 9 and earlier, pycryptodome) can't be
                       loaded.
    """
    info = _read_backup_info(backup_dir)
    if not info:
        raise ValueError(f"No valid backup found at: {backup_dir}")

    encrypted = info["encrypted"]
    decrypted_backup = None

    if not encrypted:
        accessor = LocalBackupAccessor(
            backup_dir=backup_dir,
            udid=info.get("udid", os.path.basename(backup_dir)),
            info=info,
            encrypted=False,
        )
        try:
            accessor.check_manifest()
        except ValueError:
            accessor.cleanup()
            raise
        return accessor

    if encrypted:
        if not password:
            raise ValueError(
                "Backup is encrypted. Provide a password or use "
                "LocalBackupAccessor directly with an EncryptedBackup instance."
            )
        if info["manifest_format"] == "mbdb":
            decrypted_backup = _open_legacy_encrypted(backup_dir, password)
            return LocalBackupAccessor(
                backup_dir=backup_dir,
                udid=info.get("udid", os.path.basename(backup_dir)),
                info=info,
                encrypted=True,
                decrypted_backup=decrypted_backup,
            )
        if not _HAS_DECRYPT:
            raise RuntimeError(
                "iphone-backup-decrypt is not installed. "
                "Run: pip install iphone-backup-decrypt"
            )
        try:
            # iOS 10.0 and 10.1 keybags predate the DPSL round iphone-backup-decrypt
            # always runs, so their key is derived here instead.
            passphrase_key = passphrase_key_without_dpsl(backup_dir, password)
            if passphrase_key is None:
                decrypted_backup = EncryptedBackup(
                    backup_directory=backup_dir,
                    passphrase=password,
                )
            else:
                decrypted_backup = EncryptedBackup(
                    backup_directory=backup_dir,
                    passphrase_key=passphrase_key,
                )
            # Validate passphrase early
            with decrypted_backup.manifest_db_cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM Files")
        except Exception as e:
            # Not the password: the keys opened, and the list of files they decrypt is damaged
            if isinstance(e, sqlite3.Error) or any(words in str(e) for words in ("Manifest.db", "CBC padding", "AES decryption length")):
                raise ValueError(DAMAGED_MANIFEST_MESSAGE) from e
            raise ValueError(f"Failed to decrypt backup: {e}") from e
        _look_files_up_by_path(decrypted_backup)

    return LocalBackupAccessor(
        backup_dir=backup_dir,
        udid=info.get("udid", os.path.basename(backup_dir)),
        info=info,
        encrypted=encrypted,
        decrypted_backup=decrypted_backup,
    )


def _look_files_up_by_path(decrypted_backup) -> None:
    """Make iphone-backup-decrypt find each file by its path rather than by reading every row.

    Its query for one file ("relativePath = ? AND domain LIKE ? AND flags=1 ORDER BY domain,
    relativePath") can use Manifest.db's index on relativePath or the one on flags
    (FilesFlagsIdx). With no statistics to go on, SQLite picks flags, which nearly every row
    has, so each file looked up reads the whole list: in a backup of 400,000 files, 468 ms a
    file on a Windows PC and 154 ms on a Mac (OpenExtract's OE-132, an hour to look up a save of
    8,000 photos). Without that index it uses relativePath, a few hundredths of a millisecond.
    Nothing that asks for files by flags alone gets slower, as that reads nearly every row
    either way.

    Only the decrypted temporary copy of Manifest.db changes, never the backup. If it can't be
    changed, the backup still opens and works, more slowly.
    """
    try:
        with decrypted_backup.manifest_db_cursor() as cur:
            cur.execute("DROP INDEX IF EXISTS FilesFlagsIdx")
    except Exception as e:
        print(f"[backup] couldn't speed up file lookups: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


def _open_legacy_encrypted(backup_dir: str, password: str) -> LegacyEncryptedBackup:
    """Unlock an encrypted backup made by iOS 9 or earlier, with open_local_backup's errors."""
    try:
        return LegacyEncryptedBackup(backup_directory=backup_dir, passphrase=password)
    except MbdbError as e:
        raise ValueError(DAMAGED_MBDB_MESSAGE) from e
    except RuntimeError:
        raise
    except Exception as e:
        raise ValueError(f"Failed to decrypt backup: {e}") from e


# ---------------------------------------------------------------------------
# BackupReader — high-level convenience API
# ---------------------------------------------------------------------------

class BackupReader:
    """High-level API that wires a BackupAccessor to all extractors.

    Usage:
        reader = BackupReader.from_path("/path/to/backup", password="secret")
        contacts = reader.contacts()
        msgs = reader.messages(chat_id=1)
        calls = reader.calls()
    """

    def __init__(self, accessor: BackupAccessor):
        self._accessor = accessor
        self._contacts_cache: Optional[dict] = None

    @classmethod
    def from_path(
        cls,
        backup_dir: str,
        password: Optional[str] = None,
    ) -> "BackupReader":
        """Create a BackupReader from a backup directory path."""
        accessor = open_local_backup(backup_dir, password=password)
        return cls(accessor)

    @property
    def ios_version(self) -> Optional[str]:
        return self._accessor.info.get("product_version")

    def contacts(self) -> dict:
        """Load and cache contacts from the backup. Returns a lookup dict."""
        if self._contacts_cache is None:
            from ios_backup_core.contacts import ContactResolver
            resolver = ContactResolver()
            self._contacts_cache = resolver.load_contacts(self._accessor)
        return self._contacts_cache

    def messages(self, chat_id: Optional[int] = None, **kwargs):
        """List conversations or get messages from a specific chat."""
        from ios_backup_core.extractors.messages import MessageExtractor
        extractor = MessageExtractor()
        contacts = self.contacts()
        try:
            if chat_id is not None:
                return extractor.get_messages(self._accessor, chat_id, contacts, **kwargs)
            return extractor.list_conversations(self._accessor, contacts)
        finally:
            extractor.close()  # so cleanup() can delete a decrypted sms.db on Windows

    def calls(self, **kwargs):
        """List call history records."""
        from ios_backup_core.extractors.calls import CallExtractor
        extractor = CallExtractor()
        contacts = self.contacts()
        return extractor.list_calls(self._accessor, contacts, **kwargs)

    def notes(self, **kwargs):
        """List notes."""
        from ios_backup_core.extractors.notes import NoteExtractor
        extractor = NoteExtractor()
        return extractor.list_notes(self._accessor)

    def browser_history(self, **kwargs):
        """List browser history (Safari + Firefox)."""
        from ios_backup_core.extractors.browser_history import BrowserHistoryExtractor
        extractor = BrowserHistoryExtractor()
        return extractor.list_browser_history(self._accessor, **kwargs)

    def voicemail(self, **kwargs):
        """List voicemails."""
        from ios_backup_core.extractors.voicemail import VoicemailExtractor
        extractor = VoicemailExtractor()
        contacts = self.contacts()
        return extractor.list_voicemails(self._accessor, contacts)

    def whatsapp(self, chat_id: Optional[int] = None, **kwargs):
        """List WhatsApp chats or get messages from one (same shapes as messages())."""
        from ios_backup_core.extractors.whatsapp import WhatsAppExtractor
        extractor = WhatsAppExtractor()
        contacts = self.contacts()
        if chat_id is not None:
            return extractor.get_messages(self._accessor, chat_id, contacts, **kwargs)
        return extractor.list_conversations(self._accessor, contacts)

    def podcasts(self):
        """List the shows in the Apple Podcasts library (followed or not)."""
        from ios_backup_core.extractors.podcasts import PodcastExtractor
        extractor = PodcastExtractor()
        return extractor.list_podcasts(self._accessor)

    def podcast_episodes(
        self,
        podcast_id: Optional[int] = None,
        listened_only: bool = False,
        include_descriptions: bool = False,
    ):
        """List podcast episodes with listening history (all shows, or one)."""
        from ios_backup_core.extractors.podcasts import PodcastExtractor
        extractor = PodcastExtractor()
        return extractor.list_episodes(
            self._accessor,
            podcast_id=podcast_id,
            listened_only=listened_only,
            include_descriptions=include_descriptions,
        )

    def voice_memos(self):
        """List Voice Memos recordings, newest first, with the user's folders.

        Recently Deleted recordings are included with ``is_deleted`` true.
        Recordings kept only in iCloud are listed with ``audio_available``
        false: their audio is never in a backup.
        """
        from ios_backup_core.extractors.voice_memos import VoiceMemoExtractor
        extractor = VoiceMemoExtractor()
        return extractor.list_voice_memos(self._accessor)

    def files(self):
        """List the files kept in the Files app under On My iPhone, Recently Deleted ones marked ``is_deleted``."""
        from ios_backup_core.extractors.files import FilesExtractor
        return FilesExtractor().list_files(self._accessor)

    def calendars(self):
        """List the calendars, each with its account and how many events it holds."""
        from ios_backup_core.extractors.calendar_events import CalendarExtractor
        extractor = CalendarExtractor()
        return extractor.list_calendars(self._accessor)

    def calendar_events(self, calendar_id: Optional[int] = None, include_hidden: bool = False):
        """List calendar events (all calendars, or one); a repeating event is one row with its rule.

        Invitees with no name of their own are named from the backup's contacts.
        """
        from ios_backup_core.extractors.calendar_events import CalendarExtractor
        extractor = CalendarExtractor()
        contacts = self.contacts()
        return extractor.list_events(
            self._accessor,
            calendar_id=calendar_id,
            include_hidden=include_hidden,
            contacts=contacts,
        )
