"""A picture, drawing or scan in a note reads as a word, not a stray symbol.

Notes keeps each attachment as U+FFFC (the object replacement character) in the
note's text, with the attachment's type in the attribute run over it. Reading
only the text left that character in: the Notes screen and every save showed a
box or an odd symbol where the picture was (OE-240).
"""

import gzip
import os
import random
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backupgen.writers.notes import ATTACHMENT, note_data  # noqa: E402
from ios_backup_core.extractors.notes import NoteExtractor, attachment_marker, note_text  # noqa: E402

EDITED = datetime(2026, 3, 1, tzinfo=timezone.utc)
A = ATTACHMENT


def data(lines, attachments=()):
    return note_data([(line, None, None) for line in lines], EDITED, random.Random(1), tuple(attachments))


def text(lines, attachments=(), alt_texts=None):
    return note_text(gzip.decompress(data(lines, attachments)), alt_texts)


def test_a_picture_and_a_drawing_read_as_words():
    got = text(["Garden", f"Before {A} after", A],
               [("P1", "public.jpeg"), ("D1", "com.apple.drawing.2")])
    assert ATTACHMENT not in got
    assert got == "Garden\nBefore [Picture] after\n[Drawing]"


def test_each_kind_of_attachment_has_its_word():
    kinds = {
        "public.heic": "[Picture]", "public.png": "[Picture]", "com.compuserve.gif": "[Picture]",
        "com.apple.paper": "[Drawing]", "com.apple.drawing": "[Drawing]",
        "com.apple.notes.gallery": "[Scanned document]", "com.apple.paper.doc.scan": "[Scanned document]",
        "com.apple.notes.table": "[Table]", "public.url": "[Link]", "com.adobe.pdf": "[PDF]",
        "com.apple.quicktime-movie": "[Video]", "public.mpeg-4": "[Video]",
        "com.apple.m4a-audio": "[Audio recording]", "public.vcard": "[Contact card]",
        "com.example.something-new": "[Attachment]", None: "[Attachment]",
    }
    for uti, word in kinds.items():
        assert attachment_marker(uti) == word, uti


def test_an_inline_tag_keeps_its_text_and_an_unknown_one_goes():
    got = text(["Trip", f"Packing {A} {A}"],
               [("T1", "com.apple.notes.inlinetextattachment.hashtag"),
                ("T2", "com.apple.notes.inlinetextattachment.mention")],
               alt_texts={"T1": "#holiday"})
    assert got == "Trip\nPacking #holiday "


def test_a_note_without_attachments_is_unchanged():
    assert text(["Groceries", "eggs, milk"]) == "Groceries\neggs, milk"


def test_notes_from_a_notestore_have_no_stray_symbols(tmp_path):
    path = str(tmp_path / "NoteStore.sqlite")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE ZICCLOUDSYNCINGOBJECT (Z_PK INTEGER PRIMARY KEY, ZTITLE1 TEXT, ZSNIPPET TEXT,
            ZCREATIONDATE3 REAL, ZMODIFICATIONDATE1 REAL, ZIDENTIFIER TEXT, ZALTTEXT TEXT, ZTYPEUTI TEXT);
        CREATE TABLE ZICNOTEDATA (Z_PK INTEGER PRIMARY KEY, ZNOTE INTEGER, ZDATA BLOB);
    """)
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (1, 'Holiday', NULL, 1.0, 1.0, 'N1', NULL, NULL)")
    conn.execute("INSERT INTO ZICNOTEDATA (ZNOTE, ZDATA) VALUES (1, ?)",
                 (data(["Holiday", f"Beach {A}", f"Sketch {A} {A}"],
                       [("P1", "public.jpeg"), ("D1", "com.apple.paper"),
                        ("T1", "com.apple.notes.inlinetextattachment.hashtag")]),))
    # The picture's and the tag's own rows (the tag's row holds the text it shows)
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (2, NULL, NULL, NULL, NULL, 'P1', NULL, 'public.jpeg')")
    conn.execute("INSERT INTO ZICCLOUDSYNCINGOBJECT VALUES (3, NULL, NULL, NULL, NULL, 'T1', '#summer', NULL)")
    conn.commit()
    conn.close()
    bodies = {n["note_id"]: n["body"] for n in NoteExtractor()._parse_notestore(path)}
    assert bodies == {1: "Holiday\nBeach [Picture]\nSketch [Drawing] #summer"}
