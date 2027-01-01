"""Each note says which of the iPhone's folders it's in, by name.

Not the standard "Notes" folder, which every account begins with (known by its
identifier, as its name follows the iPhone's language), nor Recently Deleted.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.dirname(__file__))

from ios_backup_core.extractors.notes import NoteExtractor  # noqa: E402
from test_notes_recently_deleted import COLUMNS, note_store  # noqa: E402


def folders(path):
    return [(n["title"], n["folder"]) for n in NoteExtractor()._parse_notestore(path)]


def test_a_note_says_its_folder_but_not_the_standard_one_or_recently_deleted(tmp_path):
    path = note_store(tmp_path / "NoteStore.sqlite", [*COLUMNS, "ZIDENTIFIER TEXT"], [
        {"Z_PK": 1, "ZTITLE2": "Notizen", "ZFOLDERTYPE": 0, "ZIDENTIFIER": "DefaultFolder-CloudKit"},
        {"Z_PK": 2, "ZTITLE2": "Notes", "ZFOLDERTYPE": 0, "ZIDENTIFIER": "4D1E-77"},
        {"Z_PK": 3, "ZTITLE2": "Zuletzt gelöscht", "ZFOLDERTYPE": 1, "ZIDENTIFIER": "TrashFolder-CloudKit"},
        {"Z_PK": 4, "ZTITLE2": " Recipes ", "ZFOLDERTYPE": 0, "ZIDENTIFIER": "9A0C-12"},
        {"Z_PK": 5, "ZTITLE2": None, "ZFOLDERTYPE": 0, "ZIDENTIFIER": None},
        {"Z_PK": 10, "ZTITLE1": "Standard", "ZFOLDER": 1, "ZMODIFICATIONDATE1": 7.0},
        {"Z_PK": 11, "ZTITLE1": "Standard, unmarked", "ZFOLDER": 2, "ZMODIFICATIONDATE1": 6.0},
        {"Z_PK": 12, "ZTITLE1": "Deleted", "ZFOLDER": 3, "ZMODIFICATIONDATE1": 5.0},
        {"Z_PK": 13, "ZTITLE1": "Deleted, still in its folder", "ZFOLDER": 4, "ZMARKEDFORDELETION": 1, "ZMODIFICATIONDATE1": 4.0},
        {"Z_PK": 14, "ZTITLE1": "Meatballs", "ZFOLDER": 4, "ZMODIFICATIONDATE1": 3.0},
        {"Z_PK": 15, "ZTITLE1": "In one without a name", "ZFOLDER": 5, "ZMODIFICATIONDATE1": 2.0},
        {"Z_PK": 16, "ZTITLE1": "In none", "ZMODIFICATIONDATE1": 1.0},
    ])
    assert folders(path) == [
        ("Standard", None), ("Standard, unmarked", None), ("Deleted", None), ("Deleted, still in its folder", None),
        ("Meatballs", "Recipes"), ("In one without a name", None), ("In none", None),
    ]


def test_a_store_without_folder_names_still_lists_its_notes(tmp_path):
    path = note_store(tmp_path / "old.sqlite", ["ZTITLE1 TEXT", "ZSNIPPET TEXT", "ZFOLDER INTEGER", "ZMODIFICATIONDATE1 REAL", "ZCREATIONDATE1 REAL"], [
        {"Z_PK": 1, "ZTITLE1": "Old note", "ZFOLDER": 2, "ZMODIFICATIONDATE1": 1.0},
    ])
    assert folders(path) == [("Old note", None)]
