"""Web history: what is folded into one visit, and what never is.

A page opened again within two minutes (a reload, a jump to a place in it) is listed once, and so
are the stops of a redirect. Two pages are two pages, also when a site gives both the same title. Every value is made up.
"""

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.extractors.browser_history import BrowserHistoryExtractor  # noqa: E402

SCHEMAS = Path(__file__).parent.parent / "backupgen" / "schemas"
VERSIONS = sorted(p.parent.name for p in SCHEMAS.glob("*/History.db.json"))
NOON = 800_000_000  # seconds since 2001, as Safari keeps them
SAFARI = BrowserHistoryExtractor.SAFARI_HISTORY_PATH
PLACES = BrowserHistoryExtractor.FIREFOX_PLACES_PATHS[0]
SHOP = "https://shop.example"


class _Backup:
    def __init__(self, files):
        self.files = files

    def get_file(self, relative_path, domain="HomeDomain"):
        return self.files.get((domain, relative_path))

    def list_files(self, domain=None, path_like=None):
        return []


def _statements(version):
    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "sql" and isinstance(value, str):
                    yield value
                else:
                    yield from walk(value)
        elif isinstance(node, list):
            for value in node:
                yield from walk(value)
    wanted = ("CREATE TABLE history_items ", "CREATE TABLE history_visits ")
    return [s for s in walk(json.loads((SCHEMAS / version / "History.db.json").read_text(encoding="utf-8")))
            if s.startswith(wanted)]


def _safari(tmp_path, visits, version=VERSIONS[-1]):
    """visits: (seconds after noon, url, title[, the visit it was redirected from, counted from 1])."""
    path = tmp_path / "History.db"
    conn = sqlite3.connect(path)
    for statement in _statements(version):
        conn.execute(statement)
    items = {}
    for n, (second, url, title, *source) in enumerate(visits, start=1):
        if url not in items:
            items[url] = conn.execute(
                "INSERT INTO history_items (url, visit_count, daily_visit_counts, should_recompute_derived_visit_counts,"
                " visit_count_score) VALUES (?, 1, x'', 0, 0)", (url,)).lastrowid
        conn.execute("INSERT INTO history_visits (id, history_item, visit_time, title) VALUES (?, ?, ?, ?)",
                     (n, items[url], NOON + second, title))
        for came_from in source:
            conn.execute("UPDATE history_visits SET redirect_source = ? WHERE id = ?", (came_from, n))
            conn.execute("UPDATE history_visits SET redirect_destination = ? WHERE id = ?", (n, came_from))
    conn.commit()
    conn.close()
    return {("HomeDomain", SAFARI): str(path)}


def _firefox(tmp_path, visits):
    path = tmp_path / "places.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT, title TEXT, hidden INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE moz_historyvisits (id INTEGER PRIMARY KEY, place_id INTEGER, visit_date INTEGER)")
    for n, (second, url, title) in enumerate(visits, start=1):
        conn.execute("INSERT INTO moz_places (id, url, title) VALUES (?, ?, ?)", (n, url, title))
        conn.execute("INSERT INTO moz_historyvisits VALUES (?, ?, ?)", (n, n, (NOON + 978_307_200 + second) * 1000))
    conn.commit()
    conn.close()
    return {(BrowserHistoryExtractor.FIREFOX_DOMAINS[0], PLACES): str(path)}


def _listed(files, browser="all"):
    """The addresses listed, oldest first."""
    result = BrowserHistoryExtractor().list_browser_history(_Backup(files), browser)
    assert result["total"] == len(result["visits"])
    assert all(set(v) == {"visit_id", "url", "title", "domain", "visit_date", "browser", "visit_count"}
               for v in result["visits"])
    return [v["url"] for v in reversed(result["visits"])]


# ── Two pages that look alike ────────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
def test_two_pages_with_one_title_a_minute_apart_are_both_listed(tmp_path, version):
    visits = [(0, f"{SHOP}/lamps/7", "Shop"), (60, f"{SHOP}/chairs/12", "Shop")]
    assert _listed(_safari(tmp_path, visits, version)) == [f"{SHOP}/lamps/7", f"{SHOP}/chairs/12"]


@pytest.mark.parametrize("first, second", [
    (f"{SHOP}/item?id=7", f"{SHOP}/item?id=12"),  # only what follows the "?" differs
    (f"{SHOP}/#/item/7", f"{SHOP}/#/item/12"),  # a site that is all one file names its pages after the "#"
    (f"{SHOP}/#!item7", f"{SHOP}/#!item12"),
    (f"{SHOP}/app#id=7", f"{SHOP}/app#id=12"),
    (f"{SHOP}/a", "https://other.example/a"),
    (f"{SHOP}/A", f"{SHOP}/a"),
])
def test_addresses_that_differ_a_little_are_two_pages(tmp_path, first, second):
    assert _listed(_safari(tmp_path, [(0, first, "Shop"), (5, second, "Shop")])) == [first, second]


def test_pages_without_a_title_on_one_site_are_all_listed(tmp_path):
    # A PDF often has none, and was folded by the site's name
    pages = [f"{SHOP}/bill-may.pdf", f"{SHOP}/bill-june.pdf"]
    assert _listed(_safari(tmp_path, [(0, pages[0], None), (30, pages[1], "")])) == pages


def test_the_same_page_in_two_browsers_is_in_both(tmp_path):
    files = {**_safari(tmp_path, [(0, SHOP, "Shop")]), **_firefox(tmp_path, [(20, SHOP, "Shop")])}
    assert _listed(files) == [SHOP, SHOP]
    assert _listed(files, "firefox") == [SHOP]


def test_firefox_pages_with_one_title_are_both_listed(tmp_path):
    files = _firefox(tmp_path, [(0, f"{SHOP}/1", "Shop"), (30, f"{SHOP}/2", "Shop")])
    assert _listed(files) == [f"{SHOP}/1", f"{SHOP}/2"]


# ── One page, opened again ───────────────────────────────────────────────────


def test_a_reload_within_two_minutes_is_one_visit(tmp_path):
    assert _listed(_safari(tmp_path, [(0, SHOP, "Shop"), (40, SHOP, "Shop"), (110, SHOP, "Shop")])) == [SHOP]


def test_opened_again_later_is_two_visits(tmp_path):
    assert _listed(_safari(tmp_path, [(0, SHOP, "Shop"), (121, SHOP, "Shop")])) == [SHOP, SHOP]


def test_back_to_a_page_within_two_minutes_lists_each_page_once(tmp_path):
    visits = [(0, f"{SHOP}/1", "Shop"), (30, f"{SHOP}/2", "Shop"), (60, f"{SHOP}/1", "Shop")]
    assert _listed(_safari(tmp_path, visits)) == [f"{SHOP}/1", f"{SHOP}/2"]


@pytest.mark.parametrize("first, second", [
    ("http://shop.example/sale", "https://shop.example/sale"),
    ("https://shop.example/sale", "https://www.shop.example/sale/"),
    ("https://shop.example/help", "https://shop.example/help#returns"),
    ("https://shop.example/help#returns", "https://shop.example/help#sizes"),
])
def test_one_page_under_another_form_of_its_address_is_one_visit(tmp_path, first, second):
    assert _listed(_safari(tmp_path, [(0, first, "Shop"), (5, second, "Shop")])) == [first]


def test_the_stops_of_a_redirect_on_one_site_are_one_visit(tmp_path):
    # Signing in: addresses the browser only passed through, without a title, each leading to the next
    visits = [(0, f"{SHOP}/login", ""), (1, f"{SHOP}/session?next=home", "", 1), (2, f"{SHOP}/token", None, 2),
              (3, f"{SHOP}/home", "Home", 3)]
    assert _listed(_safari(tmp_path, visits)) == [f"{SHOP}/login", f"{SHOP}/home"]


def test_where_a_redirect_ends_is_listed_also_without_a_title(tmp_path):
    visits = [(0, f"{SHOP}/download?id=3", ""), (1, f"{SHOP}/files/bill.pdf", "", 1)]
    assert _listed(_safari(tmp_path, visits)) == [f"{SHOP}/download?id=3", f"{SHOP}/files/bill.pdf"]


def test_a_page_that_was_shown_and_then_led_on_is_listed(tmp_path):
    visits = [(0, f"{SHOP}/sale", "Shop"), (4, f"{SHOP}/item/7", "Shop", 1)]
    assert _listed(_safari(tmp_path, visits)) == [f"{SHOP}/sale", f"{SHOP}/item/7"]


def test_a_history_without_the_redirect_columns_still_reads(tmp_path):
    path = tmp_path / "History.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE history_items (id INTEGER PRIMARY KEY, url TEXT, domain_expansion TEXT, visit_count INTEGER)")
    conn.execute("CREATE TABLE history_visits (id INTEGER PRIMARY KEY, history_item INTEGER, visit_time REAL, title TEXT)")
    conn.execute("INSERT INTO history_items VALUES (1, ?, 'shop', 2)", (SHOP,))
    conn.execute("INSERT INTO history_visits VALUES (1, 1, ?, 'Shop')", (NOON,))
    conn.commit()
    conn.close()
    assert _listed({("HomeDomain", SAFARI): str(path)}) == [SHOP]
