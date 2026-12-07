"""
Why list_files() found nothing is said on stderr, once until the reason changes.

Every extractor reads an empty list_files() as "not in this backup". When the
backup's folder went away while it was open (a drive unplugged, or back under
another name after the computer slept), every list came back empty and nothing
said why (OpenExtract in-app report OE-245: "There are no voice memos in this
backup to save").
"""

import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import unittest

from ios_backup_core.backup import LocalBackupAccessor


def _make_backup(folder: str) -> None:
    os.makedirs(folder)
    con = sqlite3.connect(os.path.join(folder, "Manifest.db"))
    con.execute("CREATE TABLE Files (fileID TEXT PRIMARY KEY, domain TEXT, relativePath TEXT, flags INTEGER, file BLOB)")
    con.execute("INSERT INTO Files VALUES ('ab12', 'HomeDomain', 'Library/SMS/sms.db', 1, NULL)")
    con.commit()
    con.close()


class ListFilesProblems(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.drive = os.path.join(tmp.name, "Volumes", "Backups")
        self.folder = os.path.join(self.drive, "00008110-001A2B3C4D5E6F70")
        _make_backup(self.folder)
        self.backup = LocalBackupAccessor(self.folder, "00008110-001A2B3C4D5E6F70", {}, False)
        self.addCleanup(self.backup.cleanup)

    def _list(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            found = self.backup.list_files(domain="HomeDomain")
        return found, err.getvalue()

    def test_a_readable_backup_lists_its_files_and_says_nothing(self):
        found, said = self._list()
        self.assertEqual([f["path"] for f in found], ["Library/SMS/sms.db"])
        self.assertEqual(said, "")

    def test_a_folder_gone_while_open_is_said_once(self):
        self._list()
        shutil.move(self.drive, self.drive + " 1")
        found, said = self._list()
        self.assertEqual(found, [])
        self.assertIn("[backup.list_files]", said)
        self.assertIn(self.folder, said)
        again, said_again = self._list()
        self.assertEqual(again, [])
        self.assertEqual(said_again, "", "the same reason isn't repeated on every call")

    def test_it_lists_again_once_the_drive_is_back_and_a_new_failure_is_said(self):
        self._list()
        shutil.move(self.drive, self.drive + " 1")
        self._list()
        shutil.move(self.drive + " 1", self.drive)
        found, said = self._list()
        self.assertEqual(len(found), 1)
        self.assertEqual(said, "")
        shutil.move(self.drive, self.drive + " 1")
        _, said = self._list()
        self.assertIn("[backup.list_files]", said)

    def test_a_damaged_manifest_says_what_failed(self):
        with open(os.path.join(self.folder, "Manifest.db"), "wb") as f:
            f.write(b"not a database at all" * 100)
        found, said = self._list()
        self.assertEqual(found, [])
        self.assertIn("manifest query failed", said)


if __name__ == "__main__":
    unittest.main()
