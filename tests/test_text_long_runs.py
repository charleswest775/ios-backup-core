"""clean_message_text on long runs of one kind of character (in-app report OE-354).

Two of its patterns took time growing with the square of such a run when the
run wasn't followed by what they need: a 20,000-digit message took 3.7 seconds
and one ten times as long about six minutes, in the engine's only thread. They
now start a match only where a run starts. These check that they're quick, and
that they find exactly what the patterns before them found.
"""

import os
import random
import re
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core import text
from ios_backup_core.text import clean_message_text

# The patterns as they were before.
OLD_MEDIA_FILE = re.compile(
    r'[\d_A-Fa-f\-]+(\.fullsizerender)*\.(jpeg|jpg|heic|heif|png|gif|mov|mp4|m4a|caf|pdf|doc|docx)',
    re.IGNORECASE,
)
OLD_JUNK_END = re.compile(r'[ \n"\uFFFD\uFFFC]+$')

# What a run is made of, and what can end or interrupt one, file name extensions included.
PIECES = (
    list("0123456789abcdefABCDEF_-") * 3
    + list('. \n"\ufffd\ufffcxgzZé٣')
    + ["jpg", "JPEG", "heic", "HEIF", "png", "gif", "mov", "Mp4", "m4a", "caf", "pdf", "doc", "docx", "DOCX",
       ".fullsizerender", ".FullSizeRender", ".jpg", ".heic", ".pdf", ".doc", ".docx", ".mp4", ".m4a", ".caf", ".gif"]
)


def random_texts(count, seed):
    rng = random.Random(seed)
    for _ in range(count):
        yield "".join(rng.choice(PIECES) for _ in range(rng.randint(0, 40)))


def test_the_patterns_find_what_they_found_before():
    for sample in random_texts(30_000, seed=354):
        assert text._RE_MEDIA_FILE.sub("", sample) == OLD_MEDIA_FILE.sub("", sample), repr(sample)
        assert text._RE_JUNK_END.sub("", sample) == OLD_JUNK_END.sub("", sample), repr(sample)


def test_file_names_one_right_after_another_still_all_go():
    # .sub() goes on where the last one ended: right after an extension, inside a run.
    for joined in ("ab12.heicCD34.jpg", "1.pdf2.pdf3.pdf", "0F.m4a0F.mp4", "E.gifE.caf"):
        assert text._RE_MEDIA_FILE.sub("", joined) == OLD_MEDIA_FILE.sub("", joined) == "", joined
    # ".docx" is taken for ".doc", as it always was, which leaves the x.
    assert text._RE_MEDIA_FILE.sub("", "a.docxb.doc") == OLD_MEDIA_FILE.sub("", "a.docxb.doc") == "x"
    assert clean_message_text("see 4A3F.heicBEEF.jpg here") == "see  here"


def test_a_long_run_of_one_kind_of_character_takes_no_time():
    started = time.perf_counter()
    for long in (
        "1" * 200_000,                          # a long number
        "deadbeef" * 25_000 + " the end",       # hex letters, then words
        "+" + "a" * 200_000,                    # what looks like a TypedStream length, then a run
        "__kIMx " + " " * 200_000 + "x",        # spaces after something removed, then more text
        "__kIMx " + '"\ufffd' * 100_000 + "x",
    ):
        clean_message_text(long)
    # Each took minutes before; now all together take milliseconds. A slow machine has lots of room.
    assert time.perf_counter() - started < 5
