"""
The Files app's own files: what a person keeps under "On My iPhone".

Where they are
--------------
Domain ``AppDomainGroup-group.com.apple.FileProvider.LocalStorage`` (iPhone,
iPad and iPod touch alike), folder ``File Provider Storage``. There is no
database to read: each file is in the manifest under its own name and folders,
so the listing comes from the manifest alone and never opens a file (which in
an encrypted backup would mean decrypting every one). The folder is in a real
iOS 15.3.1 backup, empty; no public backup we hold has files in it.

What isn't here
---------------
- Files in iCloud Drive or another service (Dropbox, Google Drive). iCloud's
  aren't in a backup.
- The folders other apps show under On My iPhone (a video player's, say). Each
  is that app's own ``Documents`` folder in its own domain, and nothing in a
  backup says which apps show theirs in Files, so they can't be told apart
  from apps that keep private data there.

What each file says
-------------------
``id`` is the name the backup stores the file under (its hash), which stays
the same from one backup of the phone to the next while the file isn't moved.
``size``, ``modified`` and ``created`` come from the manifest's record of the
file and are None when it has none. ``folder`` is the folder it's in ("" for
the top, "Trips/Italy" below it).

A file in the hidden ``.Trash`` folder is in Recently Deleted: ``is_deleted``,
with ``folder`` counted from there. ``.DS_Store`` files (a Mac's folder
settings) are left out; nothing else is.
"""

import os
import posixpath
import sys
from datetime import datetime, timezone

FILES_DOMAIN = "AppDomainGroup-group.com.apple.FileProvider.LocalStorage"
STORAGE_FOLDER = "File Provider Storage"
TRASH_FOLDER = ".Trash"

_IGNORED = {".DS_Store"}


def _log(message: str) -> None:
    print(f"[files] {message}", file=sys.stderr, flush=True)


def _iso(stamp) -> str | None:
    """A manifest record's Unix time as UTC ISO 8601; None for none, 0 or one no date can hold."""
    if not isinstance(stamp, int) or isinstance(stamp, bool) or stamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _in_backup_folder(backup, file_hash: str) -> bool:
    """Whether the backup's folder has the file stored under ``file_hash``; True when that can't be told."""
    folder = getattr(backup, "backup_dir", None)
    if not folder or not file_hash:
        return True
    return any(os.path.isfile(os.path.join(folder, *parts))
               for parts in ((file_hash[:2], file_hash), (file_hash,)))


class FilesExtractor:
    """Lists the files kept in the Files app under On My iPhone, and gets each one out."""

    def list_files(self, backup) -> dict:
        """``{"files": [...]}``, by folder then name; with ``empty_reason`` "no_files" when there are none.

        Each: ``id``, ``name``, ``folder``, ``extension`` (lower case, no dot,
        or None), ``size``, ``modified``, ``created``, ``is_deleted``.
        """
        files = [record for record, _path in self._read(backup)]
        return {"files": files} if files else {"files": [], "empty_reason": "no_files"}

    def reading(self, backup) -> "FilesReading":
        """The files read once, for a save that then fetches each."""
        return FilesReading(backup, self._read(backup))

    @staticmethod
    def _read(backup) -> list:
        """(record, path in the domain) of each file, by folder then name."""
        prefix = STORAGE_FOLDER + "/"
        found = []
        for entry in backup.list_files(domain=FILES_DOMAIN, path_like=f"{prefix}%", details=True) or []:
            path = entry.get("path") or ""
            # LIKE ignores case, and an empty name would be the folder itself
            inside = path[len(prefix):] if path.startswith(prefix) else ""
            name = posixpath.basename(inside)
            if not name or name in _IGNORED:
                continue
            parts = posixpath.dirname(inside).split("/") if "/" in inside else []
            deleted = bool(parts) and parts[0] == TRASH_FOLDER
            extension = posixpath.splitext(name)[1].lower().lstrip(".")
            found.append(({
                "id": entry.get("hash"),
                "name": name,
                "folder": "/".join(parts[1:] if deleted else parts),
                "extension": extension or None,
                "size": entry.get("size"),
                "modified": _iso(entry.get("modified")),
                "created": _iso(entry.get("created")),
                "is_deleted": deleted,
            }, path))
        found.sort(key=lambda pair: (pair[0]["is_deleted"], pair[0]["folder"].casefold(), pair[0]["name"].casefold(),
                                     pair[1]))
        return found


class FilesReading:
    """The files, read once (``result``, as list_files answers), and a way to get each one."""

    def __init__(self, backup, read: list):
        self._backup = backup
        files = [record for record, _path in read]
        self.result = {"files": files} if files else {"files": [], "empty_reason": "no_files"}
        self._paths = {record["id"]: path for record, path in read}

    def fetch(self, file_id) -> tuple:
        """``(path on disk, None)``, or ``(None, why)`` when the file can't be had.

        Why: ``"not_found"`` (no such file), ``"missing_from_folder"`` (the
        manifest lists it, but the backup's folder doesn't have it),
        ``"no_space"`` (no room on this computer to decrypt it) or
        ``"unreadable"`` (it's there but couldn't be read or decrypted).
        """
        path = self._paths.get(file_id) if isinstance(file_id, str) else None
        if path is None:
            return None, "not_found"
        try:
            copy = self._backup.get_file(path, domain=FILES_DOMAIN)
        except Exception as e:  # noqa: BLE001  one file's problem is never the whole save's
            _log(f"fetching {file_id} failed: {type(e).__name__}: {e}")
            copy = None
        if copy and os.path.isfile(copy):
            return copy, None
        file_error = getattr(self._backup, "file_error", None)
        if callable(file_error) and file_error(path, FILES_DOMAIN) == "no_space":
            return None, "no_space"
        # Named by its hash: a file's own name is private
        there = _in_backup_folder(self._backup, file_id)
        _log(f"{file_id} couldn't be had from the backup ({'it is in its folder' if there else 'not in its folder'})")
        return None, "unreadable" if there else "missing_from_folder"
