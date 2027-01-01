"""
Phone number normalization and contact resolution.

Merged from contacts.py (ContactResolver class) and calls.py
(_clean_phone_number, _resolve_contact). Logging removed; all timing
instrumentation stripped — library should be silent.
"""

import math
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

from ios_backup_core.db import connect_readonly, get_database, is_io_error, is_other_layout, open_database

if TYPE_CHECKING:
    from ios_backup_core.backup import BackupAccessor


UNREADABLE = "Contacts are in this backup but could not be read. The backup may be incomplete or damaged."
SOME_UNREADABLE = "Some contact details could not be read. The backup may be incomplete or damaged."

# ABMultiValue.property: what kind of value a row holds (AddressBook's ABPropertyID):
# 3 phone numbers, 4 email addresses, 5 postal addresses.
_ADDRESS = 5

# The parts of a postal address, by their ABMultiValueEntryKey name (lowercased), and the
# key list_contacts gives each. Every address has every key, "" where the card has none.
_ADDRESS_PARTS = {
    "street": "street",
    "sublocality": "sub_locality",
    "city": "city",
    "subadministrativearea": "sub_administrative_area",
    "state": "state",
    "zip": "postal_code",
    "country": "country",
    "countrycode": "country_code",
}

_COCOA_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
# Contacts keeps a birthday saved without a year in 1604, as Calendar's Birthdays do.
_UNKNOWN_YEAR = 1604
# A birthday stored at local midnight east of UTC falls on the evening before in UTC.
_EVENING_HOUR = 13


def birthday_from_column(value) -> Optional[str]:
    """ABPerson.Birthday as "YYYY-MM-DD", or "--MM-DD" (vCard's form) when the card has no year.

    The column holds seconds since 2001-01-01 UTC, as text. Inferred, not yet seen in a
    real backup: what time of day the date is kept at. Midnight and noon UTC both read as
    that UTC day; a time from 13:00 UTC on can only be midnight east of UTC, so it is the
    next day. Anything that isn't a number gives None.
    """
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds):
        return None
    try:
        when = _COCOA_EPOCH + timedelta(seconds=seconds)
        if when.hour >= _EVENING_HOUR:
            when += timedelta(days=1)
    except (OverflowError, ValueError):
        return None
    if when.year == _UNKNOWN_YEAR:
        return f"--{when.month:02d}-{when.day:02d}"
    return f"{when.year:04d}-{when.month:02d}-{when.day:02d}"


def multivalue_label(label) -> str:
    """A phone, email or address label as Contacts shows it: "_$!<Home>!$_" is "Home"."""
    text = str(label or "").strip()
    if text.startswith("_$!<") and text.endswith(">!$_"):
        return text[4:-4]
    return text


def _address_key(name) -> str:
    return re.sub(r"[^a-z]", "", str(name or "").lower())


def read_addresses(conn: sqlite3.Connection) -> dict[int, list[dict]]:
    """Every card's postal addresses, by ABPerson ROWID, in the order the card lists them.

    An address is one ABMultiValue row (property 5) with no value of its own; its parts
    (Street, City, State, ZIP, Country, ...) are ABMultiValueEntry rows. An address with
    no parts filled in is left out. A database without those tables gives {}.
    """
    try:
        return _addresses(conn.execute(_ADDRESS_ROWS, (_ADDRESS,)).fetchall())
    except sqlite3.Error:
        return {}


_ADDRESS_ROWS = """
    SELECT mv.UID AS uid, mv.record_id AS record_id, l.value AS label,
           k.value AS key, e.value AS value
    FROM ABMultiValue mv
    LEFT JOIN ABMultiValueLabel l ON l.ROWID = mv.label
    LEFT JOIN ABMultiValueEntry e ON e.parent_id = mv.UID
    LEFT JOIN ABMultiValueEntryKey k ON k.ROWID = e.key
    WHERE mv.property = ?
    ORDER BY mv.record_id, mv.identifier, mv.UID
"""


def _addresses(rows) -> dict[int, list[dict]]:
    by_uid: dict[int, tuple[int, dict]] = {}
    for row in rows:
        uid, record_id, label, key, value = (row[0], row[1], row[2], row[3], row[4])
        if uid not in by_uid:
            address = {"label": multivalue_label(label)}
            address.update({part: "" for part in _ADDRESS_PARTS.values()})
            by_uid[uid] = (record_id, address)
        part = _ADDRESS_PARTS.get(_address_key(key))
        if part and value is not None:
            by_uid[uid][1][part] = str(value).strip()

    addresses: dict[int, list[dict]] = {}
    for record_id, address in by_uid.values():
        if any(address[part] for part in _ADDRESS_PARTS.values()):
            addresses.setdefault(record_id, []).append(address)
    return addresses


def normalize_phone(phone: str) -> str:
    """Normalize a phone number for matching (strip everything but digits).

    For US numbers, compares last 10 digits.
    Source: ContactResolver.normalize_phone() in contacts.py.
    """
    digits = re.sub(r"[^\d]", "", phone)
    if len(digits) >= 10:
        return digits[-10:]
    return digits


# Most national numbering plans outside North America have 9-digit subscriber
# numbers (FR, ES, PT, BE, ...), so the "last 10 digits" rule above can't match
# "+33 6 12 34 56 78" against "06 12 34 56 78". As a last resort we compare the
# last 9 digits. Keys are prefixed with "~" so they never collide with real
# identifiers; a suffix shared by two different contacts is stored as "" and
# never matched.
_SUFFIX_DIGITS = 9


def phone_suffix_key(phone: str) -> str:
    """Return the last-9-digits lookup key for *phone*, or "" if too short."""
    digits = re.sub(r"[^\d]", "", phone or "")
    if len(digits) < _SUFFIX_DIGITS:
        return ""
    return "~" + digits[-_SUFFIX_DIGITS:]


def add_phone_suffix_key(contacts: dict, phone: str, name: str) -> None:
    """Index *phone* by suffix in *contacts*, blanking keys that are ambiguous."""
    key = phone_suffix_key(phone)
    if not key:
        return
    existing = contacts.get(key)
    if existing is None:
        contacts[key] = name
    elif existing != name:
        contacts[key] = ""


def clean_phone_number(address) -> str:
    """Strip non-numeric characters for better matching, except '+'.

    Accepts non-strings: SQLite's dynamic typing means CallHistory's ZADDRESS
    comes back as an int for all-digit addresses such as SMS short codes.

    Source: CallExtractor._clean_phone_number() in calls.py.
    """
    if address is None or address == "":
        return ""
    return ''.join(c for c in str(address) if c.isdigit() or c == '+')


def resolve_contact(identifier: str, contacts: dict) -> str:
    """Look up a display name for a phone/email identifier.

    Merged from contacts.py:resolve_contact() and calls.py:_resolve_contact().
    Handles: exact match, normalized match, +1 prefix toggling, email
    case-insensitive match. An email address is only ever matched as an
    address, never by the digits in it ("mike86@…" isn't the contact saved
    as "*86"). Returns empty string (not 'Unknown') when not found so callers
    can apply their own fallback.
    """
    if identifier is None or identifier == "":
        return ""
    identifier = str(identifier)

    # Exact match
    if identifier in contacts:
        return contacts[identifier]

    # An email (FaceTime, iMessage, invitations): case-insensitive, nothing else.
    if "@" in identifier:
        return contacts.get(identifier.lower()) or ""

    clean = clean_phone_number(identifier)

    if not clean:
        # Normalized phone fallback
        norm = normalize_phone(identifier)
        if norm and norm in contacts:
            return contacts[norm]
        return ""

    # Clean match (keep + prefix)
    if clean in contacts:
        return contacts[clean]

    # Normalized (digits-only, last 10)
    norm = normalize_phone(identifier)
    if norm and norm in contacts:
        return contacts[norm]

    # US country code variants
    if len(clean) == 10 and f"+1{clean}" in contacts:
        return contacts[f"+1{clean}"]
    if clean.startswith("+1") and clean[2:] in contacts:
        return contacts[clean[2:]]

    # 10-digit normalized match against +1 prefixed keys
    if norm and len(norm) == 10 and f"+1{norm}" in contacts:
        return contacts[f"+1{norm}"]

    # International vs. national format (e.g. +33 6… vs 06…): last 9 digits
    return contacts.get(phone_suffix_key(identifier)) or ""


class ContactResolver:
    """Resolves phone numbers and emails to contact names from AddressBook.sqlitedb.

    Source: contacts.py — updated to accept BackupAccessor protocol instead of
    the concrete OpenBackup class; logging removed.
    """

    ADDRESS_BOOK_PATH = "Library/AddressBook/AddressBook.sqlitedb"

    def __init__(self):
        self._cache: dict[str, dict] = {}  # keyed by backup udid

    def clear_cache(self, udid: str | None = None):
        """Clear cached contacts for a specific backup (or all)."""
        if udid:
            self._cache.pop(udid, None)
        else:
            self._cache.clear()

    @staticmethod
    def normalize_phone(phone: str) -> str:
        """Normalize a phone number for matching (strip everything but digits)."""
        digits = re.sub(r"[^\d]", "", phone)
        if len(digits) >= 10:
            return digits[-10:]
        return digits

    def load_contacts(self, backup) -> dict:
        """Load contacts from the backup and return a lookup dict.

        Keys are phone numbers/emails, values are display names.
        Accepts any object with .udid and .get_file() — BackupAccessor protocol.
        """
        udid = backup.udid
        if udid in self._cache:
            return self._cache[udid]

        contacts: dict = {}
        db_path = get_database(backup, self.ADDRESS_BOOK_PATH, domain="HomeDomain")
        if not db_path:
            self._cache[udid] = contacts
            return contacts

        try:
            conn = connect_readonly(db_path, backup)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA cache_size = -10000")
            conn.execute("PRAGMA temp_store = MEMORY")

            # Get all person records
            persons: dict[int, str] = {}
            for row in conn.execute("""
                SELECT ROWID, First, Last, Organization
                FROM ABPerson
            """).fetchall():
                first = row["First"] or ""
                last = row["Last"] or ""
                org = row["Organization"] or ""
                name = f"{first} {last}".strip() or org
                if name:
                    persons[row["ROWID"]] = name

            # Map phone numbers to person names
            for row in conn.execute("""
                SELECT record_id, value
                FROM ABMultiValue
                WHERE property = 3
            """).fetchall():  # property 3 = phone numbers
                person_id = row["record_id"]
                if person_id in persons:
                    phone = row["value"]
                    contacts[phone] = persons[person_id]
                    normalized = self.normalize_phone(phone)
                    if normalized:
                        contacts[normalized] = persons[person_id]
                        contacts[f"+1{normalized}"] = persons[person_id]
                    add_phone_suffix_key(contacts, phone, persons[person_id])

            # Map email addresses to person names
            for row in conn.execute("""
                SELECT record_id, value
                FROM ABMultiValue
                WHERE property = 4
            """).fetchall():  # property 4 = email addresses
                person_id = row["record_id"]
                if person_id in persons:
                    email = row["value"]
                    contacts[email] = persons[person_id]
                    contacts[email.lower()] = persons[person_id]

            conn.close()
        except Exception:
            pass

        self._cache[udid] = contacts
        return contacts

    def list_contacts(self, backup) -> dict:
        """Get full contact list with all details.

        Each card: names, organization, phones, emails, note, guid, ``birthday``
        (birthday_from_column: "YYYY-MM-DD", "--MM-DD" without a year, or None) and
        ``addresses`` (read_addresses: label plus street, sub_locality, city,
        sub_administrative_area, state, postal_code, country, country_code).

        An address book that's in the backup but can't be read is an ``error``. When only some
        of it can, ``incomplete`` says so beside the cards, which then lack what couldn't be read.
        """
        try:
            conn = open_database(backup, self.ADDRESS_BOOK_PATH)
        except sqlite3.Error as e:
            if is_io_error(e):
                raise  # the drive's trouble, which can pass: the caller has words for it
            _log(f"could not open the address book: {e}")
            return {"contacts": [], "error": UNREADABLE}
        if conn is None:
            return {"contacts": []}

        problems = []

        def read(query: str, *params) -> list:
            """The rows; none, and a problem noted, when they can't be read."""
            try:
                return conn.execute(query, params).fetchall()
            except sqlite3.Error as e:
                if is_io_error(e):
                    raise
                if not is_other_layout(e):
                    problems.append(e)
                return []

        try:
            conn.row_factory = sqlite3.Row
            # guid is the card's identifier, which Photos keeps (ZPERSON.ZPERSONURI) for a
            # person in its People album the user linked to the card.
            person_cols = {col[1] for col in read("PRAGMA table_info('ABPerson')")}
            has_guid = "guid" in person_cols
            has_birthday = "Birthday" in person_cols
            persons = read(f"""
                SELECT ROWID, First, Last, Organization, Department, Note,
                       {'guid' if has_guid else 'NULL'} AS guid,
                       {'Birthday' if has_birthday else 'NULL'} AS birthday
                FROM ABPerson
                ORDER BY First, Last
            """)
            if problems:
                _log(f"could not read the address book: {problems[0]}")
                return {"contacts": [], "error": UNREADABLE}
            addresses = _addresses(read(_ADDRESS_ROWS, _ADDRESS))
            values = "SELECT value FROM ABMultiValue WHERE record_id = ? AND property = ?"

            contact_list = []
            for person in persons:
                pid = person["ROWID"]
                first = person["First"] or ""
                last = person["Last"] or ""
                contact_list.append({
                    "id": pid,
                    "first_name": first,
                    "last_name": last,
                    "display_name": f"{first} {last}".strip() or person["Organization"] or "Unknown",
                    "organization": person["Organization"],
                    "phones": [row["value"] for row in read(values, pid, 3)],
                    "emails": [row["value"] for row in read(values, pid, 4)],
                    "note": person["Note"],
                    "guid": person["guid"],
                    "birthday": birthday_from_column(person["birthday"]),
                    "addresses": addresses.get(pid, []),
                })
        finally:
            conn.close()

        if problems:
            _log(f"could not read some of the address book: {problems[0]}")
            return {"contacts": contact_list, "incomplete": SOME_UNREADABLE}
        return {"contacts": contact_list}


def _log(message: str) -> None:
    print(f"[contacts] {message}", file=sys.stderr, flush=True)
