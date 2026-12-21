"""ContactResolver.list_contacts: birthdays and postal addresses (openextract OE-348)."""

import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from ios_backup_core.contacts import (  # noqa: E402
    ContactResolver, birthday_from_column, multivalue_label, read_addresses,
)

_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)


def cocoa(year, month, day, hour=0, minute=0):
    """Seconds since 2001-01-01 UTC, as ABPerson.Birthday keeps them (as text)."""
    return str((datetime(year, month, day, hour, minute, tzinfo=timezone.utc) - _EPOCH).total_seconds())


class FakeBackup:
    """Minimal BackupAccessor serving one AddressBook.sqlitedb."""

    udid = "fake-udid"

    def __init__(self, db_path):
        self.db_path = db_path

    def get_file(self, rel_path, domain="HomeDomain"):
        return self.db_path if rel_path == ContactResolver.ADDRESS_BOOK_PATH else None


# The tables list_contacts reads, with the columns they have on iOS 13 to 26.
_SCHEMA = """
CREATE TABLE ABPerson (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, First TEXT, Last TEXT,
    Organization TEXT, Department TEXT, Note TEXT, Birthday TEXT, guid TEXT);
CREATE TABLE ABMultiValue (UID INTEGER PRIMARY KEY, record_id INTEGER, property INTEGER,
    identifier INTEGER, label INTEGER, value TEXT, guid TEXT);
CREATE TABLE ABMultiValueLabel (value TEXT, UNIQUE(value));
CREATE TABLE ABMultiValueEntryKey (value TEXT, UNIQUE(value));
CREATE TABLE ABMultiValueEntry (parent_id INTEGER, key INTEGER, value TEXT, UNIQUE(parent_id, key));
"""


class Book:
    """Builds an AddressBook.sqlitedb card by card."""

    def __init__(self, path, schema=_SCHEMA):
        self.path = path
        self.conn = sqlite3.connect(path)
        self.conn.executescript(schema)
        self._next_id = {}

    def _row_id(self, table, value):
        row = self.conn.execute(f"SELECT ROWID FROM {table} WHERE value = ?", (value,)).fetchone()
        if row:
            return row[0]
        return self.conn.execute(f"INSERT INTO {table} (value) VALUES (?)", (value,)).lastrowid

    def card(self, first="", last="", birthday=None, phones=(), emails=(), addresses=()):
        """``addresses``: (label, {key: value}) pairs, keys as ABMultiValueEntryKey names them."""
        pid = self.conn.execute(
            "INSERT INTO ABPerson (First, Last, Birthday) VALUES (?, ?, ?)",
            (first or None, last or None, birthday)).lastrowid
        identifier = 0
        for prop, values in ((3, phones), (4, emails)):
            for value in values:
                self.conn.execute(
                    "INSERT INTO ABMultiValue (record_id, property, identifier, label, value) VALUES (?, ?, ?, ?, ?)",
                    (pid, prop, identifier, self._row_id("ABMultiValueLabel", "_$!<Mobile>!$_"), value))
                identifier += 1
        for label, parts in addresses:
            uid = self.conn.execute(
                "INSERT INTO ABMultiValue (record_id, property, identifier, label, value) VALUES (?, 5, ?, ?, NULL)",
                (pid, identifier, self._row_id("ABMultiValueLabel", label) if label else None)).lastrowid
            identifier += 1
            for key, value in parts.items():
                self.conn.execute("INSERT INTO ABMultiValueEntry (parent_id, key, value) VALUES (?, ?, ?)",
                                  (uid, self._row_id("ABMultiValueEntryKey", key), value))
        return pid

    def contacts(self):
        self.conn.commit()
        self.conn.close()
        return {c["first_name"] or c["display_name"]: c
                for c in ContactResolver().list_contacts(FakeBackup(self.path))["contacts"]}


@pytest.fixture
def book():
    with tempfile.TemporaryDirectory() as tmp:
        yield Book(os.path.join(tmp, "AddressBook.sqlitedb"))


class TestBirthdayFromColumn:
    def test_midnight_utc(self):
        assert birthday_from_column(cocoa(1984, 7, 9)) == "1984-07-09"

    def test_noon_utc(self):
        assert birthday_from_column(cocoa(1984, 7, 9, 12)) == "1984-07-09"

    def test_local_midnight_west_of_utc(self):
        # Midnight in UTC-8 is 08:00 UTC the same day.
        assert birthday_from_column(cocoa(1984, 7, 9, 8)) == "1984-07-09"

    def test_local_midnight_east_of_utc_is_the_next_day(self):
        # Midnight on 10 July in UTC+2 is 22:00 UTC on 9 July.
        assert birthday_from_column(cocoa(1984, 7, 9, 22)) == "1984-07-10"

    def test_new_years_eve_evening_rolls_into_the_next_year(self):
        assert birthday_from_column(cocoa(1990, 12, 31, 23)) == "1991-01-01"

    def test_before_2001_is_negative(self):
        assert float(cocoa(1962, 2, 28)) < 0
        assert birthday_from_column(cocoa(1962, 2, 28)) == "1962-02-28"

    def test_no_year_is_kept_in_1604(self):
        assert birthday_from_column(cocoa(1604, 11, 3)) == "--11-03"

    def test_no_year_from_the_evening_before(self):
        assert birthday_from_column(cocoa(1604, 11, 2, 23)) == "--11-03"

    def test_leap_day_without_a_year(self):
        assert birthday_from_column(cocoa(1604, 2, 29)) == "--02-29"

    def test_whole_number_text(self):
        assert birthday_from_column(str(int(float(cocoa(2010, 5, 1))))) == "2010-05-01"

    def test_a_number_not_text(self):
        assert birthday_from_column(float(cocoa(2010, 5, 1))) == "2010-05-01"

    @pytest.mark.parametrize("value", [None, "", "  ", "soon", "nan", "inf", "1e30", b"\x00"])
    def test_not_a_date(self, value):
        assert birthday_from_column(value) is None


class TestMultivalueLabel:
    def test_built_in_label(self):
        assert multivalue_label("_$!<Home>!$_") == "Home"

    def test_custom_label(self):
        assert multivalue_label("Cabin") == "Cabin"

    def test_none(self):
        assert multivalue_label(None) == ""


class TestListContacts:
    def test_birthday_and_no_birthday(self, book):
        book.card("Ada", "Example", birthday=cocoa(1984, 7, 9))
        book.card("Bo", "Example", birthday=cocoa(1604, 12, 25))
        book.card("Cy", "Example")
        cards = book.contacts()
        assert cards["Ada"]["birthday"] == "1984-07-09"
        assert cards["Bo"]["birthday"] == "--12-25"
        assert cards["Cy"]["birthday"] is None

    def test_address_parts(self, book):
        book.card("Ada", "Example", addresses=[("_$!<Home>!$_", {
            "Street": "12 Sample Lane\nApt 3", "City": "Springfield", "State": "IL",
            "ZIP": "62701", "Country": "United States", "CountryCode": "us",
        })])
        [address] = book.contacts()["Ada"]["addresses"]
        assert address == {
            "label": "Home", "street": "12 Sample Lane\nApt 3", "sub_locality": "", "city": "Springfield",
            "sub_administrative_area": "", "state": "IL", "postal_code": "62701",
            "country": "United States", "country_code": "us",
        }

    def test_sub_locality_and_sub_administrative_area(self, book):
        book.card("Ada", addresses=[("_$!<Work>!$_", {
            "Street": "4 Example Road", "SubLocality": "Northside", "City": "Exampleton",
            "SubAdministrativeArea": "Sample County", "ZIP": "AB1 2CD",
        })])
        [address] = book.contacts()["Ada"]["addresses"]
        assert address["sub_locality"] == "Northside"
        assert address["sub_administrative_area"] == "Sample County"
        assert address["postal_code"] == "AB1 2CD"
        assert address["label"] == "Work"

    def test_several_addresses_keep_the_cards_order(self, book):
        book.card("Ada", phones=["555-0100"], addresses=[
            ("_$!<Home>!$_", {"Street": "1 First Street"}),
            ("Cabin", {"City": "Lakeview"}),
            ("_$!<Work>!$_", {"Street": "3 Third Street"}),
        ])
        addresses = book.contacts()["Ada"]["addresses"]
        assert [a["label"] for a in addresses] == ["Home", "Cabin", "Work"]
        assert [a["street"] or a["city"] for a in addresses] == ["1 First Street", "Lakeview", "3 Third Street"]

    def test_every_cards_addresses_stay_with_it(self, book):
        book.card("Ada", addresses=[("_$!<Home>!$_", {"City": "Springfield"})])
        book.card("Bo", addresses=[("_$!<Home>!$_", {"City": "Shelbyville"})])
        book.card("Cy")
        cards = book.contacts()
        assert [a["city"] for a in cards["Ada"]["addresses"]] == ["Springfield"]
        assert [a["city"] for a in cards["Bo"]["addresses"]] == ["Shelbyville"]
        assert cards["Cy"]["addresses"] == []

    def test_an_address_with_no_label(self, book):
        book.card("Ada", addresses=[(None, {"City": "Springfield"})])
        [address] = book.contacts()["Ada"]["addresses"]
        assert address["label"] == ""

    def test_an_empty_address_is_left_out(self, book):
        book.card("Ada", addresses=[("_$!<Home>!$_", {}), ("_$!<Work>!$_", {"Street": "  "})])
        assert book.contacts()["Ada"]["addresses"] == []

    def test_unknown_parts_are_ignored(self, book):
        book.card("Ada", addresses=[("_$!<Home>!$_", {"City": "Springfield", "Mystery": "x"})])
        [address] = book.contacts()["Ada"]["addresses"]
        assert "Mystery" not in address and "mystery" not in address
        assert address["city"] == "Springfield"

    def test_phones_and_emails_are_not_addresses(self, book):
        book.card("Ada", phones=["555-0100"], emails=["ada@example.com"])
        ada = book.contacts()["Ada"]
        assert ada["phones"] == ["555-0100"]
        assert ada["emails"] == ["ada@example.com"]
        assert ada["addresses"] == []


class TestOlderDatabases:
    def test_no_entry_tables_still_lists_cards(self):
        schema = _SCHEMA.split("CREATE TABLE ABMultiValueEntryKey")[0]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "AddressBook.sqlitedb")
            conn = sqlite3.connect(path)
            conn.executescript(schema)
            conn.execute("INSERT INTO ABPerson (First, Birthday) VALUES ('Ada', ?)", (cocoa(1984, 7, 9),))
            conn.commit()
            conn.close()
            [ada] = ContactResolver().list_contacts(FakeBackup(path))["contacts"]
        assert ada["addresses"] == []
        assert ada["birthday"] == "1984-07-09"

    def test_no_birthday_column(self):
        schema = _SCHEMA.replace(" Birthday TEXT,", "")
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "AddressBook.sqlitedb")
            conn = sqlite3.connect(path)
            conn.executescript(schema)
            conn.execute("INSERT INTO ABPerson (First) VALUES ('Ada')")
            conn.commit()
            conn.close()
            [ada] = ContactResolver().list_contacts(FakeBackup(path))["contacts"]
        assert ada["birthday"] is None
        assert ada["first_name"] == "Ada"

    def test_read_addresses_without_tables(self):
        conn = sqlite3.connect(":memory:")
        assert read_addresses(conn) == {}
