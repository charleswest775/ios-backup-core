"""Notes locked in Notes are listed with is_locked and no text, and long notes keep all of it.

A locked note (iOS 9.3+) keeps its title in ZTITLE1, but its note data is
encrypted with the note's password, so there's no text to read. Before, such a
note came back with an empty body and nothing said why (in-app report OE-286),
and every note's text was cut at 20,000 characters without a word.
"""

import os
import random
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backupgen.writers.notes import note_data  # noqa: E402
from ios_backup_core.extractors.notes import NoteExtractor  # noqa: E402

EDITED = datetime(2026, 3, 1, tzinfo=timezone.utc)


def data(*lines):
    return note_data([(line, None, None) for line in lines], EDITED, random.Random(1))


def note_store(path, with_lock_column=True):
    conn = sqlite3.connect(path)
    lock = ", ZISPASSWORDPROTECTED INTEGER" if with_lock_column else ""
    conn.executescript(f"""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (Z_PK INTEGER PRIMARY KEY, ZTITLE1 TEXT, ZSNIPPET TEXT,
            ZCREATIONDATE3 REAL, ZMODIFICATIONDATE1 REAL{lock});
        CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB);
    """)
    return conn


def test_a_locked_note_is_listed_with_its_title_and_no_text(tmp_path):
    path = str(tmp_path / "NoteStore.sqlite")
    conn = note_store(path)
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (1, 'Groceries', 'eggs', 1.0, 2.0, 0)")
    conn.execute("INSERT INTO ZICNOTEDATA (ZNOTE, ZDATA) VALUES (1, ?)", (data("Groceries", "eggs, milk"),))
    # Encrypted data: random bytes, here with a gzip header in them, which must not be read as text
    secret = random.Random(7).randbytes(200) + b"\x1f\x8b\x08" + random.Random(8).randbytes(50)
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (2, 'Bank codes', NULL, 1.0, 1.0, 1)")
    conn.execute("INSERT INTO ZICNOTEDATA (ZNOTE, ZDATA) VALUES (2, ?)", (secret,))
    conn.commit()
    conn.close()
    notes = NoteExtractor()._parse_notestore(path)
    assert [(n["title"], n["body"], n["is_locked"]) for n in notes] == [
        ("Groceries", "Groceries\neggs, milk", False),
        ("Bank codes", "", True),
    ]


def test_a_store_without_the_column_has_no_locked_notes(tmp_path):
    path = str(tmp_path / "NoteStore.sqlite")
    conn = note_store(path, with_lock_column=False)
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (1, 'Old', 'text', 1.0, 1.0)")
    conn.commit()
    conn.close()
    [note] = NoteExtractor()._parse_notestore(path)
    assert (note["body"], note["is_locked"]) == ("text", False)


def test_a_long_note_keeps_all_its_text(tmp_path):
    path = str(tmp_path / "NoteStore.sqlite")
    conn = note_store(path)
    lines = ["Journal"] + [f"Day {i}: " + "words " * 20 for i in range(1, 400)]
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (1, 'Journal', NULL, 1.0, 1.0, 0)")
    conn.execute("INSERT INTO ZICNOTEDATA (ZNOTE, ZDATA) VALUES (1, ?)", (data(*lines),))
    conn.commit()
    conn.close()
    [note] = NoteExtractor()._parse_notestore(path)
    assert len(note["body"]) > 40_000
    assert note["body"].endswith("Day 399: " + ("words " * 20).strip())


def test_legacy_notes_keep_all_their_text_and_are_not_locked(tmp_path):
    conn = sqlite3.connect(tmp_path / "notes.sqlite")
    long_text = "x" * 30_000
    conn.executescript(f"""
        CREATE TABLE ZNOTE (Z_PK INTEGER PRIMARY KEY, ZTITLE TEXT, ZCREATIONDATE REAL,
                            ZMODIFICATIONDATE REAL, ZDELETEDFLAG INTEGER);
        CREATE TABLE ZNOTEBODY (Z_PK INTEGER PRIMARY KEY, ZOWNER INTEGER, ZCONTENT TEXT);
        INSERT INTO ZNOTE VALUES (1, 'Long', 1.0, 1.0, 0);
        INSERT INTO ZNOTEBODY VALUES (1, 1, '<div>{long_text}</div>');
    """)
    conn.commit()
    conn.close()
    [note] = NoteExtractor()._parse_legacy_notes(str(tmp_path / "notes.sqlite"))
    assert (len(note["body"]), note["is_locked"]) == (30_000, False)
