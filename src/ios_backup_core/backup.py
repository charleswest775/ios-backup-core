"""
BackupAccessor protocol and LocalBackupAccessor implementation.

Adapted from openextract/python/backup.py (OpenBackup class, lines 66-220).
Electron/sidecar-specific pieces removed. Logging stripped — library is silent.

The BackupReader high-level API wires all extractors together for convenience.
"""

import hashlib
import os
import plistlib
import posixpath
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional, Protocol, runtime_checkable

from ios_backup_core.db import connect_readonly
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
        self._temp_dir = tempfile.mkdtemp(prefix="iosbackup_")
        self._file_cache: dict[str, Optional[str]] = {}
        # The last reason list_files() came back empty, said once on stderr until it changes.
        self._list_files_problem: Optional[str] = None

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
                return cached
            # Found before, gone now: a temp copy removed by a cleaner, or the
            # drive holding the backup unplugged. Look it up again instead of
            # handing out a path that can't be opened.
            del self._file_cache[cache_key]

        output_path = os.path.join(self._temp_dir, _temp_name(domain, relative_path))

        if self._encrypted and self._decrypted_backup:
            try:
                self._ensure_temp_dir()
                self._decrypted_backup.extract_file(
                    relative_path=relative_path,
                    domain_like=domain,
                    output_filename=output_path,
                )
                if os.path.exists(output_path):
                    self._file_cache[cache_key] = output_path
                    return output_path
            except Exception as e:
                print(
                    f"[backup.get_file] extract_file failed for {domain}:{relative_path}: {e}",
                    file=sys.stderr, flush=True,
                )
                self._file_cache[cache_key] = None
                return None
        else:
            # Unencrypted: look up file hash in Manifest.db
            file_hash = self._lookup_file_hash(relative_path, domain)
            if file_hash:
                source = self.locate_file(file_hash)
                if source:
                    self._file_cache[cache_key] = source
                    return source

        self._file_cache[cache_key] = None
        return None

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
        """
        db_path = self.get_file(relative_path, domain)
        if not db_path:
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

    def list_files(
        self,
        domain: Optional[str] = None,
        path_like: Optional[str] = None,
    ) -> list[dict]:
        """List files in the backup matching optional filters."""
        if self._encrypted and self._decrypted_backup:
            try:
                query = "SELECT fileID, domain, relativePath FROM Files WHERE flags=1"
                params: list = []
                if domain:
                    query += " AND domain = ?"
                    params.append(domain)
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
                self._say_list_files_problem(f"no Manifest.db or Manifest.mbdb in {self._backup_dir}")
                return []
            conn = connect_readonly(manifest, self)
            query = "SELECT fileID, domain, relativePath FROM Files WHERE 1=1"
            params = []
            if domain:
                query += " AND domain = ?"
                params.append(domain)
            if path_like:
                query += " AND relativePath LIKE ?"
                params.append(path_like)

            cursor = conn.execute(query, params)
            results = [
                {"hash": row[0], "domain": row[1], "path": row[2]}
                for row in cursor.fetchall()
            ]
            conn.close()
            self._list_files_problem = None
            return results
        except Exception as e:
            self._say_list_files_problem(f"manifest query failed: {type(e).__name__}: {e}")
            return []

    def _say_list_files_problem(self, problem: str) -> None:
        """Say on stderr why list_files() found nothing, once until the reason changes.

        Callers read an empty list as "not in this backup", so without this a
        backup whose folder went away (a drive unplugged) left no trace of why
        every list came back empty. A screen asks many times, hence once.
        """
        if problem != self._list_files_problem:
            self._list_files_problem = problem
            print(f"[backup.list_files] {problem}", file=sys.stderr, flush=True)

    def check_manifest(self) -> None:
        """Read the backup's list of files now, so a damaged one fails at open, not on first use.

        Only a backup made by iOS 9 or earlier has work to do here: its
        Manifest.mbdb is turned into a database. Raises ValueError, with a
        message for people, if that can't be read.
        """
        if self._encrypted:
            return
        try:
            self._get_manifest_db()
        except (MbdbError, OSError) as e:
            raise ValueError(DAMAGED_MBDB_MESSAGE) from e

    def cleanup(self) -> None:
        """Remove the temporary directory used for extracted files."""
        if os.path.exists(self._temp_dir):
            shutil.rmtree(self._temp_dir, ignore_errors=True)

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

    def _lookup_file_hash(self, relative_path: str, domain: str) -> Optional[str]:
        conn = self._get_manifest_conn()
        if not conn:
            return None
        try:
            cursor = conn.execute(
                "SELECT fileID FROM Files WHERE relativePath = ? AND domain = ?",
                (relative_path, domain),
            )
            row = cursor.fetchone()
            return row[0] if row else None
        except Exception:
            return None


_SQLITE_COMPANIONS = ("-wal", "-shm", "-journal")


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
                     decryption fails (wrong password included), or the
                     Manifest.mbdb of a backup made by iOS 9 or earlier is
                     damaged.
        RuntimeError — encrypted backup requested but iphone-backup-decrypt
                       (or, for iOS 9 and earlier, pycryptodome) can't be
                       loaded.
    """
    info = _read_backup_info(backup_dir)
    if not info:
        raise ValueError(f"No valid backup found at: {backup_dir}")

    encrypted = info["encrypted"]
    decrypted_backup = None

    if info["manifest_format"] == "mbdb" and not encrypted:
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
