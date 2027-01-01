"""
Read-only access to the SQLite databases in a backup.

A backup must never change, and it may sit on a read-only disk or in a folder
this process can't write to. A plain sqlite3.connect() breaks both rules on a
WAL-mode database, which most iOS databases are (Manifest.db included): SQLite
needs a -shm file beside the database, so the first query fails in a
read-only folder ("unable to open database file"), and in a writable one it
leaves new files in the backup.
"""

import functools
import os
import sqlite3
import sys
from typing import Optional
from urllib.parse import quote


def get_database(backup, relative_path: str, domain: str = "HomeDomain") -> Optional[str]:
    """Return a local path to a database in the backup, with its -wal beside it if any.

    Uses the accessor's get_database() when it has one (LocalBackupAccessor
    does). Otherwise falls back to get_file(), extracting the -wal too.
    """
    get_db = getattr(backup, "get_database", None)
    if callable(get_db):
        return get_db(relative_path, domain=domain)
    db_path = backup.get_file(relative_path, domain=domain)
    if db_path:
        backup.get_file(relative_path + "-wal", domain=domain)
    return db_path


def is_listed(backup, relative_path: str, domain: str = "HomeDomain") -> bool:
    """Whether the backup's own list of files names this one.

    A database that's listed and can't be had (get_database gives None) is missing from the
    backup's folder, or can't be read there. One that isn't listed was never in the backup.
    """
    try:
        return any(f.get("path") == relative_path for f in backup.list_files(domain=domain, path_like=relative_path))
    except Exception:
        return False


def is_other_apps(domain: Optional[str]) -> bool:
    """Whether a domain belongs to an app that isn't Apple's.

    Apps name files as they like: LINE keeps a settings file called ``..._CallHistory.db``, which
    is no call history of the iPhone's, and no damaged one either.
    """
    return (domain or "").startswith("AppDomain") and "com.apple." not in domain.lower()


def open_database(backup, relative_path: str, domain: str = "HomeDomain") -> Optional[sqlite3.Connection]:
    """A connection to a database in the backup, or None when the backup has no such file.

    Raises sqlite3.Error when it has, but the file can't be read, so that a caller never takes a
    damaged database for one the iPhone didn't have.
    """
    db_path = get_database(backup, relative_path, domain=domain)
    if db_path:
        return connect_readonly(db_path, backup)
    if is_listed(backup, relative_path, domain):
        raise sqlite3.DatabaseError("listed in the backup, but its file can't be had")
    return None


def is_other_layout(error: BaseException) -> bool:
    """Whether a SQLite error says a table or column isn't there: another iOS version's layout, not damage."""
    return isinstance(error, sqlite3.OperationalError) and str(error).startswith("no such ")


def connect_readonly(db_path: str, backup=None, ignore_wal: bool = False) -> sqlite3.Connection:
    """Open a SQLite database for reading, without writing to it or beside it.

    A file inside the backup folder (``backup.backup_dir``) is opened
    "immutable": SQLite then takes no locks and never creates -wal, -shm or
    -journal files. Elsewhere (a file decrypted or copied into the temp dir),
    a non-empty -wal beside the database is merged by opening it "mode=ro",
    which creates its -shm there. ``ignore_wal`` opens it immutable anyway:
    a last try that reads the database as of its last checkpoint.

    Raises sqlite3.Error if the file can't be read as a database.
    """
    uri = _file_uri(db_path)
    uris = [f"{uri}?mode=ro&immutable=1"]
    wal_path = db_path + "-wal"
    in_backup = _is_within(db_path, getattr(backup, "backup_dir", None))
    if (not ignore_wal and not in_backup
            and os.path.isfile(wal_path) and os.path.getsize(wal_path) > 0):
        uris.insert(0, f"{uri}?mode=ro")
    error: Optional[sqlite3.Error] = None
    for candidate in uris:
        conn = None
        try:
            conn = sqlite3.connect(candidate, uri=True)
            # SQLite opens lazily, so a bad file only fails on the first query.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.Error as e:
            if conn is not None:
                conn.close()
            error = e
    raise error


# SQLITE_IOERR. Its extended codes (SQLITE_IOERR_READ and the rest) keep it in their low byte.
_SQLITE_IOERR = 10


def is_io_error(error: BaseException) -> bool:
    """Whether a SQLite error says the drive failed a read or write ("disk I/O error").

    As when the drive a backup is on drops out: unplugged, asleep, a network
    share gone. A connection that got one has lost its file, and goes on
    failing with it even once the drive is back.
    """
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)  # Python 3.11 and later
    if isinstance(code, int) and code & 0xFF == _SQLITE_IOERR:
        return True
    return "disk i/o error" in str(error).lower()


def folder_reachable(backup) -> bool:
    """Whether the backup's folder is there now (True for an accessor that names none)."""
    folder = getattr(backup, "backup_dir", None)
    return not folder or os.path.isdir(folder)


def reopens_after_io_error(method):
    """Decorate a reading method ``(self, backup, ...)`` to open its databases again after a drive dropout.

    For an object that keeps SQLite connections open between calls and closes
    them all with ``self.close()``. When the drive a database is on goes away
    for a moment, a query on its connection fails with "disk I/O error", and
    goes on failing so once the drive is back, until it's opened again (in-app
    report OE-337: a backup on another drive, on Windows). On that error the
    connections are closed, so none is used again. Then, if the backup's
    folder is there, the method runs once more, on new connections. If the
    folder isn't there, or it fails again, the error is raised.
    """
    @functools.wraps(method)
    def wrapper(self, backup, *args, **kwargs):
        for attempt in (1, 2):
            try:
                return method(self, backup, *args, **kwargs)
            except sqlite3.OperationalError as e:
                if not is_io_error(e):
                    raise
                self.close()
                if attempt == 2 or not folder_reachable(backup):
                    raise
                print(f"[db] {method.__name__}: {e}; reading again on new connections",
                      file=sys.stderr, flush=True)
    return wrapper


def _file_uri(path: str) -> str:
    """Build a SQLite file: URI for *path* (Windows drive and UNC paths included)."""
    p = os.path.abspath(path).replace(os.sep, "/")
    if not p.startswith("/"):
        p = "/" + p  # C:/x -> /C:/x
    # A UNC path //server/share stays as is: "file://" + "//server/share"
    # leaves the URI authority empty, which is what SQLite requires.
    return "file://" + quote(p, safe="/:")


def _is_within(path: str, directory: Optional[str]) -> bool:
    if not directory:
        return False
    try:
        root = os.path.realpath(directory)
        return os.path.commonpath([os.path.realpath(path), root]) == root
    except ValueError:  # different drives on Windows
        return False
