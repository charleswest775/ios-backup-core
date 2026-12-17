"""
Message extraction from sms.db.

Extracted from openextract/python/messages.py:MessageExtractor.
Changes:
  - Imports replaced with ios_backup_core.* equivalents
  - Export methods (_export_*, get_attachment) removed — UI concern
  - _pragma_cache moved from a module-level dict into an instance
    attribute to avoid cross-instance state
  - _count_cache moved into instance
  - _tlog() calls removed — library is silent
  - Backup parameter typed as BackupAccessor protocol
"""

import plistlib
import re
import sqlite3
from typing import Optional

from ios_backup_core.contacts import resolve_contact
from ios_backup_core.db import connect_readonly, get_database, reopens_after_io_error
from ios_backup_core.schema import detect_message_schema, is_legacy_sms_db
from ios_backup_core.text import (
    _type_from_bundle_id,
    file_placeholders,
    parse_attributed_body,
    parse_link_payload,
    clean_message_text,
)
from ios_backup_core.timestamps import apple_date_range_sql, apple_to_iso

# What list_conversations says for an sms.db from iOS 5 or earlier.
LEGACY_SMS_DB_MESSAGE = (
    "Messages from iOS 5 and earlier use an older format that can't be read yet."
)

# Group chats have identifiers like "chat644566139839284925". Match the whole thing:
# a 1:1 chat with an email handle such as chatham@example.com isn't a group.
_GROUP_CHAT_IDENTIFIER = re.compile(r"chat\d+", re.IGNORECASE)

# Group changes sms.db records as a row with no text, by (item_type,
# group_action_type): the message_type we give it, then its words when we know
# who did it and when we don't. Apple doesn't document these values; they
# match imessage-exporter's reading of Messages (imessage-database
# GroupAction). item_type 2 (conversation renamed) is handled on its own, and
# anything not listed keeps its old type ("system", or "location" for
# item_type 3) so callers can say they don't know what it was.
_GROUP_EVENTS = {
    (1, 0): ("group_member_added", "{actor} added {other} to the conversation",
             "{other} was added to the conversation"),
    (1, 1): ("group_member_removed", "{actor} removed {other} from the conversation",
             "{other} was removed from the conversation"),
    (3, 0): ("group_member_left", "{actor} left the conversation",
             "Someone left the conversation"),
    (3, 1): ("group_photo_changed", "{actor} changed the group photo",
             "The group photo was changed"),
    (3, 2): ("group_photo_removed", "{actor} removed the group photo",
             "The group photo was removed"),
}


def _summary_info(blob) -> dict:
    """message_summary_info as a dict ({} when missing or unreadable)."""
    if not blob:
        return {}
    try:
        info = plistlib.loads(bytes(blob))
    except Exception:
        return {}
    return info if isinstance(info, dict) else {}


def _group_event(item_type: int, action: int, actor: str, other: str,
                 title: str, unattributed: bool) -> Optional[tuple[str, str]]:
    """(message_type, words) for a group change, or None if we can't name it.

    ``actor`` is who did it ("You", a contact name or handle, "" if sms.db
    doesn't say). ``unattributed`` is Messages' own flag for a change it
    doesn't credit to anyone; it never applies to someone leaving.
    """
    if item_type == 2:
        if title:
            event = ("group_renamed", '{actor} named the conversation "{title}"',
                     'The conversation was named "{title}"')
        else:
            event = ("group_name_removed", "{actor} removed the conversation name",
                     "The conversation name was removed")
    else:
        event = _GROUP_EVENTS.get((item_type, action))
        if event is None:
            return None
    message_type, named, unnamed = event
    if message_type == "group_member_left":
        unattributed = False
    words = unnamed if unattributed or not actor else named
    return message_type, words.format(actor=actor, other=other or "someone", title=title)


def _own_address(row, schema: dict) -> str:
    """The phone's own number or email a message was sent from, "" if sms.db
    doesn't say.

    destination_caller_id holds this phone's address in a message, the one
    it went out from or came in to (an iOS 15 backup has the owner's number
    there on every sent message). It isn't in every sms.db.
    """
    if not schema.get('has_destination_caller_id'):
        return ""
    value = row["destination_caller_id"]
    return value.strip() if isinstance(value, str) else ""


def _sender_handle(row, handle: str, schema: dict) -> str:
    """The number or email of whoever sent a message: the other person's
    handle, or the phone's own address for a message sent from this phone.

    Not the message's handle for one of mine: in a one-to-one chat that is
    the person it went to.
    """
    return _own_address(row, schema) if row["is_from_me"] else handle


def _attachment_not_in_backup() -> dict:
    """An attachment sms.db no longer has a record of, so no id, name or type."""
    return {
        "attachment_id": None,
        "filename": "",
        "mime_type": None,
        "transfer_name": "",
        "total_bytes": None,
        "available": False,
    }


class MessageExtractor:
    """Extracts messages and conversations from iOS sms.db."""

    SMS_DB_PATH = "Library/SMS/sms.db"

    def __init__(self):
        # Persistent SQLite connections keyed by db_path. The methods that read
        # them open them again after a drive dropout (reopens_after_io_error).
        self._connections: dict[str, sqlite3.Connection] = {}
        # Cache total message counts per (db_path, chat_id)
        self._count_cache: dict[tuple, int] = {}
        # Cache of sms.db column sets, keyed by db_path
        self._pragma_cache: dict[str, dict] = {}
        # Whether chat_message_join's dates can page each chat, per (db_path, chat_id)
        self._join_order_cache: dict[tuple, bool] = {}

    def _get_sms_db(self, backup) -> Optional[str]:
        # Brings sms.db-wal along, so SQLite merges recent uncommitted writes
        return get_database(backup, self.SMS_DB_PATH, domain="HomeDomain")

    def _get_conn(self, db_path: str, backup=None) -> sqlite3.Connection:
        # Read-only: the backup must never change. sms.db already indexes what
        # the queries here need (message.date, chat_message_join's primary key).
        if db_path not in self._connections:
            conn = connect_readonly(db_path, backup)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA cache_size = -50000")
            conn.execute("PRAGMA temp_store = MEMORY")
            self._connections[db_path] = conn
        return self._connections[db_path]

    def close(self) -> None:
        """Close the cached database connections and forget what was read from them.

        Windows can't delete a file that is still open, so call this before
        removing a temp folder that holds an sms.db this extractor has read.
        The extractor stays usable: the next call opens a new connection.
        """
        connections = list(self._connections.values())
        self._connections.clear()
        self._count_cache.clear()
        self._pragma_cache.clear()
        self._join_order_cache.clear()
        for conn in connections:
            try:
                conn.close()
            except sqlite3.Error:  # one that lost its file (see reopens_after_io_error) may not close cleanly
                pass

    def _schema(self, db_path: str, conn: sqlite3.Connection) -> dict:
        """sms.db's optional columns (see detect_message_schema), read once per database."""
        if db_path not in self._pragma_cache:
            self._pragma_cache[db_path] = detect_message_schema(conn)
        return self._pragma_cache[db_path]

    # ── The order a conversation reads in ────────────────────────────────────
    #
    # get_messages pages a chat newest first by date (message.date), then by
    # ROWID for messages with the same date, and get_message_offset counts in
    # the same order. Not by ROWID alone: ROWIDs follow the order messages
    # reached the phone, which isn't the order they were sent when a phone
    # downloads its history from Messages in iCloud. Paging by ROWID then
    # opened a chat on old messages and left some of a day's messages on a
    # page not yet loaded.
    #
    # Raw dates sort in time order even in an sms.db that holds both units:
    # every seconds date is below NANOSECOND_THRESHOLD and every nanosecond
    # date above it, and seconds were only written before nanoseconds were
    # (iOS 10 and older). A missing date sorts as the oldest (SQLite puts NULL
    # first).

    def _pages_by_join_date(self, db_path: str, conn: sqlite3.Connection, chat_id: int) -> bool:
        """Whether this chat can page by chat_message_join.message_date.

        iOS 11 and later keep each message's date in chat_message_join too,
        indexed with the chat, so a conversation reads in date order without
        sorting all of it for every page. It is used when every one of the chat's rows there
        has its message and the same date as it, so it pages in exactly the
        message.date order; otherwise the chat pages by message.date itself
        (slower on a long chat). Checked once per chat.
        """
        key = (db_path, chat_id)
        if key not in self._join_order_cache:
            usable = bool(self._schema(db_path, conn).get("has_join_message_date"))
            if usable:
                usable = conn.execute("""
                    SELECT 1 FROM chat_message_join cmj
                    LEFT JOIN message m ON m.ROWID = cmj.message_id
                    WHERE cmj.chat_id = ? AND (m.ROWID IS NULL OR cmj.message_date IS NOT m.date)
                    LIMIT 1
                """, (chat_id,)).fetchone() is None
            self._join_order_cache[key] = usable
        return self._join_order_cache[key]

    @reopens_after_io_error
    def get_message_offset(self, backup, chat_id: int, message_id: int) -> dict:
        """Where one message sits in its conversation: ``{"offset", "found"}``.

        ``offset`` is how many of the chat's messages come before it in
        get_messages' order (newest first), which is the offset of the page
        that starts at it. ``found`` is False when the message isn't in that
        chat (offset 0).
        """
        db_path = self._get_sms_db(backup)
        if not db_path:
            return {"error": "sms.db not found"}
        conn = self._get_conn(db_path, backup)
        in_chat = "m.ROWID IN (SELECT message_id FROM chat_message_join WHERE chat_id = ?)"
        row = conn.execute(
            f"SELECT m.date FROM message m WHERE m.ROWID = ? AND {in_chat}", (message_id, chat_id)
        ).fetchone()
        if row is None:
            return {"offset": 0, "found": False}
        date = row[0]
        if date is None:
            # NULL sorts oldest: every dated message is newer, and the undated ones with a higher ROWID
            newer = conn.execute(
                f"SELECT COUNT(*) FROM message m WHERE {in_chat} AND (m.date IS NOT NULL OR m.ROWID > ?)",
                (chat_id, message_id),
            ).fetchone()[0]
        else:
            newer = conn.execute(
                f"SELECT COUNT(*) FROM message m WHERE {in_chat} AND (m.date > ? OR (m.date = ? AND m.ROWID > ?))",
                (chat_id, date, date, message_id),
            ).fetchone()[0]
        return {"offset": newer, "found": True}

    @reopens_after_io_error
    def list_conversations(self, backup, contacts: dict) -> dict:
        """List all conversations with preview info."""
        db_path = self._get_sms_db(backup)
        if not db_path:
            return {"conversations": [], "error": "sms.db not found"}

        conn = self._get_conn(db_path, backup)
        if is_legacy_sms_db(conn):
            return {"conversations": [], "error": LEGACY_SMS_DB_MESSAGE, "empty_reason": "unsupported_format"}
        schema = self._schema(db_path, conn)
        display_name_col = "c.display_name" if schema["has_chat_display_name"] else "NULL"
        conversations = []
        try:
            rows = conn.execute(f"""
                WITH ranked_msgs AS (
                    SELECT
                        cmj.chat_id,
                        COALESCE(m.text, '[Message contents hidden]') AS text,
                        m.date,
                        ROW_NUMBER() OVER (
                            PARTITION BY cmj.chat_id ORDER BY m.date DESC
                        ) AS rn
                    FROM chat_message_join cmj
                    JOIN message m ON m.ROWID = cmj.message_id
                ),
                last_msg AS (
                    SELECT chat_id, text, date FROM ranked_msgs WHERE rn = 1
                ),
                msg_counts AS (
                    SELECT chat_id, COUNT(*) AS message_count
                    FROM chat_message_join
                    GROUP BY chat_id
                )
                SELECT
                    c.ROWID          AS chat_id,
                    c.chat_identifier,
                    {display_name_col} AS display_name,
                    c.service_name,
                    mc.message_count,
                    lm.date          AS last_message_date,
                    lm.text          AS last_message_text
                FROM chat c
                JOIN last_msg   lm ON lm.chat_id = c.ROWID
                JOIN msg_counts mc ON mc.chat_id = c.ROWID
                ORDER BY lm.date DESC
            """).fetchall()

            all_chat_ids = [row["chat_id"] for row in rows]
            participants_map: dict[int, list[str]] = {}
            if all_chat_ids:
                placeholders = ",".join("?" * len(all_chat_ids))
                part_rows = conn.execute(f"""
                    SELECT chj.chat_id, h.id
                    FROM chat_handle_join chj
                    JOIN handle h ON h.ROWID = chj.handle_id
                    WHERE chj.chat_id IN ({placeholders})
                """, all_chat_ids).fetchall()
                for pr in part_rows:
                    participants_map.setdefault(pr["chat_id"], []).append(pr["id"])

            for row in rows:
                chat_identifier = row["chat_identifier"] or ""
                display_name = row["display_name"] or ""
                participant_count = len(participants_map.get(row["chat_id"], []))
                is_group = participant_count > 1 or bool(_GROUP_CHAT_IDENTIFIER.fullmatch(chat_identifier))

                if not display_name:
                    if is_group and row["chat_id"] in participants_map:
                        handles = participants_map[row["chat_id"]]
                        resolved = [(resolve_contact(h, contacts), h) for h in handles]
                        resolved.sort(key=lambda x: (not x[0], x[1]))
                        names = [name or handle for name, handle in resolved]
                        if len(names) <= 3:
                            display_name = ", ".join(names)
                        else:
                            display_name = f"{names[0]} + {len(names) - 1}"
                    else:
                        display_name = resolve_contact(chat_identifier, contacts)

                conversations.append({
                    "chat_id": row["chat_id"],
                    "chat_identifier": chat_identifier,
                    "display_name": display_name or chat_identifier,
                    "service": row["service_name"] or "iMessage",
                    "message_count": row["message_count"],
                    "last_message_date": apple_to_iso(row["last_message_date"]),
                    "last_message_preview": (row["last_message_text"] or "")[:100],
                    "is_group": is_group,
                })
        except Exception:
            raise

        return {"conversations": conversations}

    @reopens_after_io_error
    def get_messages(
        self,
        backup,
        chat_id: int,
        contacts: dict,
        offset: int = 0,
        limit: int = 100,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> dict:
        """One page of a conversation, oldest first.

        ``offset`` counts back from the newest message, in date order (see
        "The order a conversation reads in"); ``next_offset`` is the offset of
        the next, older page.
        """
        db_path = self._get_sms_db(backup)
        if not db_path:
            return {"messages": [], "error": "sms.db not found"}

        conn = self._get_conn(db_path, backup)
        messages = []

        try:
            schema = self._schema(db_path, conn)

            has_attributed_body   = schema['has_attributed_body']
            has_payload_data      = schema['has_payload_data']
            has_balloon_bundle_id = schema['has_balloon_bundle_id']
            has_audio_message     = schema['has_audio_message']
            has_item_type         = schema['has_item_type']
            has_share_status      = schema['has_share_status']
            has_share_direction   = schema['has_share_direction']
            has_uncanonicalized   = schema['has_uncanonicalized']
            has_group_action_type = schema['has_group_action_type']
            has_other_handle      = schema['has_other_handle']
            has_group_title       = schema['has_group_title']
            has_error             = schema['has_error']
            has_summary_info      = schema['has_summary_info']
            has_date_retracted    = schema['has_date_retracted']

            select_parts = [
                'm.ROWID AS message_id',
                'm.text',
                'm.date',
                'm.is_from_me',
                'm.cache_has_attachments',
                ('m.associated_message_type' if schema['has_associated_type']
                 else 'NULL AS associated_message_type'),
                'm.handle_id AS handle_rowid',
                'h.id AS handle_id_str',
            ]
            if has_attributed_body:   select_parts.append('m.attributedBody')
            if has_payload_data:      select_parts.append('m.payload_data')
            if has_balloon_bundle_id: select_parts.append('m.balloon_bundle_id')
            if has_audio_message:     select_parts.append('m.is_audio_message')
            if has_item_type:         select_parts.append('m.item_type')
            if has_share_status:      select_parts.append('m.share_status')
            if has_share_direction:   select_parts.append('m.share_direction')
            if has_uncanonicalized:   select_parts.append('h.uncanonicalized_id')
            if has_group_action_type: select_parts.append('m.group_action_type')
            if has_other_handle:      select_parts += ['m.other_handle', 'oh.id AS other_handle_id_str']
            if has_other_handle and has_uncanonicalized:
                select_parts.append('oh.uncanonicalized_id AS other_uncanonicalized_id')
            if has_group_title:       select_parts.append('m.group_title')
            if has_error:             select_parts.append('m.error')
            if has_summary_info:      select_parts.append('m.message_summary_info')
            if has_date_retracted:    select_parts.append('m.date_retracted')
            if schema.get('has_message_service'):
                select_parts.append('m.service AS message_service')
            if schema.get('has_destination_caller_id'):
                select_parts.append('m.destination_caller_id')
            other_handle_join = "LEFT JOIN handle oh ON oh.ROWID = m.other_handle" if has_other_handle else ""

            date_clauses = []
            date_params: list = [chat_id]
            # Seconds or nanoseconds, row by row (apple_date_range_sql)
            date_sql, range_params = apple_date_range_sql("m.date", date_from, date_to)
            if date_sql:
                date_clauses.append(date_sql)
                date_params += range_params
            where_extra = (" AND " + " AND ".join(date_clauses)) if date_clauses else ""

            # The page: the chat's messages newest first by date, then ROWID
            # (see "The order a conversation reads in" above). The date clauses
            # are on the page's own message rows, so LIMIT/OFFSET page the
            # messages in the date range, not the whole chat.
            page_date_sql, _ = apple_date_range_sql("pm.date", date_from, date_to)
            page_where = f" AND {page_date_sql}" if page_date_sql else ""
            if self._pages_by_join_date(db_path, conn, chat_id):
                page_join = "INNER JOIN message pm ON pm.ROWID = cmj.message_id" if page_where else ""
                page_sql = f"""
                    SELECT DISTINCT cmj.message_id
                    FROM chat_message_join cmj
                    {page_join}
                    WHERE cmj.chat_id = ?{page_where}
                    ORDER BY cmj.message_date DESC, cmj.message_id DESC
                    LIMIT ? OFFSET ?
                """
            else:
                page_sql = f"""
                    SELECT pm.ROWID
                    FROM message pm
                    WHERE pm.ROWID IN (SELECT message_id FROM chat_message_join WHERE chat_id = ?){page_where}
                    ORDER BY pm.date DESC, pm.ROWID DESC
                    LIMIT ? OFFSET ?
                """

            rows = conn.execute(f"""
                SELECT {', '.join(select_parts)}
                FROM message m
                LEFT JOIN handle h ON h.ROWID = m.handle_id
                {other_handle_join}
                WHERE m.ROWID IN ({page_sql})
                ORDER BY m.date DESC, m.ROWID DESC
            """, (*date_params, limit, offset)).fetchall()

            rows = list(rows)[::-1]

            # Batch-fetch attachment metadata (N+1 → 1 query)
            attachment_ids_needed = [
                row["message_id"] for row in rows if bool(row["cache_has_attachments"])
            ]
            attachments_by_msg: dict[int, list] = {}
            transfer_name_col = "a.transfer_name" if schema['has_transfer_name'] else "NULL"
            total_bytes_col = "a.total_bytes" if schema['has_total_bytes'] else "NULL"
            if attachment_ids_needed:
                placeholders = ','.join('?' * len(attachment_ids_needed))
                for att in conn.execute(f"""
                    SELECT
                        maj.message_id,
                        a.ROWID AS attachment_id,
                        a.filename,
                        a.mime_type,
                        {transfer_name_col} AS transfer_name,
                        {total_bytes_col} AS total_bytes
                    FROM attachment a
                    JOIN message_attachment_join maj ON maj.attachment_id = a.ROWID
                    WHERE maj.message_id IN ({placeholders})
                """, attachment_ids_needed).fetchall():
                    transfer_name = att["transfer_name"] or ""
                    filename = att["filename"] or ""
                    if transfer_name.endswith('.pluginPayloadAttachment'):
                        continue
                    if filename.endswith('.pluginPayloadAttachment'):
                        continue
                    mid = att["message_id"]
                    attachments_by_msg.setdefault(mid, []).append({
                        "attachment_id": att["attachment_id"],
                        "filename": filename,
                        "mime_type": att["mime_type"],
                        "transfer_name": transfer_name,
                        "total_bytes": att["total_bytes"],
                    })

            # Pre-fetch the primary contact name for this chat
            chat_contact_name = ""
            chat_handle_row = conn.execute("""
                SELECT h.id FROM handle h
                INNER JOIN chat_handle_join chj ON chj.handle_id = h.ROWID
                WHERE chj.chat_id = ?
                LIMIT 1
            """, (chat_id,)).fetchone()
            if chat_handle_row:
                chat_contact_name = resolve_contact(chat_handle_row[0], contacts) or chat_handle_row[0]

            def handle_name(handle_str, uncanonicalized):
                """Contact name for a handle, else the handle itself ("" if none)."""
                return (
                    (resolve_contact(handle_str, contacts) if handle_str else "")
                    or (resolve_contact(uncanonicalized, contacts) if uncanonicalized else "")
                    or handle_str
                    or ""
                )

            for row in rows:
                handle = row["handle_id_str"] or ""
                sender_name = handle_name(handle, row["uncanonicalized_id"] if has_uncanonicalized else None)
                if not sender_name:
                    sender_name = chat_contact_name

                bundle_type = _type_from_bundle_id(row["balloon_bundle_id"] if has_balloon_bundle_id else None)
                is_audio    = bool(row["is_audio_message"]) if has_audio_message else False
                item_type   = (row["item_type"]      or 0)  if has_item_type     else 0
                share_status    = (row["share_status"]    or 0) if has_share_status    else 0
                share_direction = (row["share_direction"] or 0) if has_share_direction else 0
                summary_info = _summary_info(row["message_summary_info"]) if has_summary_info else {}

                group_event = None
                if item_type in (1, 2, 3) and has_group_action_type and has_other_handle and has_group_title:
                    # Who did it: only the row's own handle, never the chat's
                    # first member, so nobody is credited with what they didn't do.
                    actor = "You" if row["is_from_me"] else (handle_name(
                        handle, row["uncanonicalized_id"] if has_uncanonicalized else None))
                    action = row["group_action_type"] or 0
                    other_rowid = row["other_handle"] or 0
                    # item_type 1 names who was added or removed in other_handle.
                    # When it's the sender's own handle Messages means something
                    # else (a changed phone number), so leave that unnamed.
                    if item_type != 1 or (other_rowid and other_rowid != row["handle_rowid"]):
                        group_event = _group_event(
                            item_type, action, actor,
                            other=handle_name(
                                row["other_handle_id_str"],
                                row["other_uncanonicalized_id"] if has_uncanonicalized else None,
                            ),
                            title=(row["group_title"] or "").strip(),
                            unattributed=bool(summary_info.get("uat")),
                        )
                event_text = None

                msg_text = row["text"]
                if bundle_type == "location":
                    msg_type = "hidden"
                elif bundle_type:
                    msg_type = bundle_type
                elif is_audio:
                    msg_type = "audio"
                elif item_type == 4:
                    if share_direction == 0 and share_status == 1:
                        msg_type = "location_stopped_by_me"
                    elif share_direction == 0:
                        msg_type = "location_started_by_me"
                    elif share_direction == 1 and share_status == 1:
                        msg_type = "location_stopped_by_them"
                    elif share_direction == 1:
                        msg_type = "location_started_by_them"
                    else:
                        msg_type = "location"
                elif group_event:
                    msg_type, event_text = group_event
                    # Messages marks a group change that didn't go through
                    # with an error code in the low 32 bits.
                    if has_error and (row["error"] or 0) & 0xFFFFFFFF:
                        event_text += " (failed)"
                elif item_type == 3:
                    # Other item_type 3 rows keep the type they always had.
                    msg_type = "location"
                elif item_type == 6:
                    # A FaceTime call or SharePlay session in the conversation.
                    # conversationAVMode 0 is SharePlay without a call.
                    msg_type = "facetime"
                    event_text = "SharePlay session" if summary_info.get("conversationAVMode") == 0 else "FaceTime call"
                else:
                    msg_type = "text"

                # Recover the visible body from attributedBody when needed.
                #
                # URLBalloonProvider rows are typed "link" above before we get
                # here. Their SQL text is often NULL and payload_data may be
                # missing too — the URL still lives in attributedBody. The old
                # guard (msg_type == "text" only) skipped those blobs and left
                # exporters with a bare "[Link]" placeholder.
                #
                # Rules:
                # - Skip hidden location balloons (dropped below).
                # - Parse when SQL text is empty, or when type is still "text"
                #   (prefer attributedBody over a contaminated text column).
                # - Keep balloon/item/audio types already chosen; only let the
                #   blob change type when we are still on generic "text".
                sql_text_empty = not (msg_text and str(msg_text).strip())
                if (
                    has_attributed_body
                    and row["attributedBody"]
                    and msg_type != "hidden"
                    and (sql_text_empty or msg_type == "text")
                ):
                    attr_text, attr_type = parse_attributed_body(row["attributedBody"])
                    cleaned_attr = clean_message_text(attr_text) if attr_text else ""
                    if cleaned_attr:
                        msg_text = attr_text
                        if msg_type == "text" and attr_type != "text":
                            msg_type = attr_type

                if msg_text:
                    msg_text = clean_message_text(msg_text)

                if msg_type == "hidden":
                    continue

                # Use post-filter joins (not cache_has_attachments). Plugin-only
                # rows like URLBalloonProvider keep their balloon type above;
                # stale flags with no real media become "system", not "attachment".
                real_attachments = attachments_by_msg.get(row["message_id"], [])

                if not msg_text and msg_type == "text":
                    msg_type = "attachment" if real_attachments else "system"
                    msg_text = ""

                # Unsending (iOS 16+) leaves the row with no text and lists the
                # retracted parts under "rp" in message_summary_info.
                # date_retracted is checked too, though real backups leave it 0.
                if msg_type == "system" and not msg_text and (
                    summary_info.get("rp")
                    or (has_date_retracted and row["date_retracted"])
                ):
                    msg_type = "unsent"
                    event_text = f"{'You' if row['is_from_me'] else sender_name or 'Someone'} unsent a message"

                # A photo or file whose attachment record iOS removed (with its
                # file) while keeping the message: the body is nothing but the
                # files' placeholders. Each is an attachment that isn't in the
                # backup, marked the way a file the backup lacks is
                # ("available": False), with no id: sms.db has no record of it.
                if msg_type == "system" and not msg_text and not real_attachments and has_attributed_body:
                    gone = file_placeholders(row["attributedBody"])
                    if gone:
                        msg_type = "attachment"
                        real_attachments = [_attachment_not_in_backup() for _ in range(gone)]

                link_preview = None
                if msg_type == "link" and has_payload_data and row["payload_data"]:
                    link_preview = parse_link_payload(row["payload_data"]) or None

                messages.append({
                    "message_id": row["message_id"],
                    "text": msg_text,
                    "message_type": msg_type,
                    # What happened, in words, for a group change, an unsent
                    # message or a FaceTime call (e.g. "Karin added Theo to
                    # the conversation"); None for everything else.
                    "event_text": event_text,
                    "link_preview": link_preview,
                    "date": apple_to_iso(row["date"]),
                    "is_from_me": bool(row["is_from_me"]),
                    "sender": "me" if row["is_from_me"] else sender_name,
                    # The sender's number or email; for one of mine, the
                    # phone's own, or "" when sms.db doesn't say.
                    "sender_handle": _sender_handle(row, handle, schema),
                    # How this one message went: "iMessage", "SMS" or "RCS".
                    # A conversation can mix them, so it can differ from the
                    # conversation's service. None when sms.db doesn't say.
                    "service": (row["message_service"] or None) if schema.get('has_message_service') else None,
                    "has_attachments": bool(real_attachments),
                    "attachments": real_attachments,
                    "is_reaction": row["associated_message_type"] is not None and row["associated_message_type"] != 0,
                })

            # Total count — use cache when no date filters are applied
            count_key = (db_path, chat_id)
            if not date_from and not date_to and count_key in self._count_cache:
                total = self._count_cache[count_key]
            else:
                total = conn.execute(
                    f"""SELECT COUNT(DISTINCT cmj.message_id) FROM chat_message_join cmj
                        INNER JOIN message m ON m.ROWID = cmj.message_id
                        WHERE cmj.chat_id = ?{where_extra}""",
                    tuple(date_params)
                ).fetchone()[0]
                if not date_from and not date_to:
                    self._count_cache[count_key] = total

        except Exception:
            raise

        return {
            "messages": messages,
            "total": total,
            "next_offset": offset + len(rows),
            "offset": offset,
            "limit": limit,
        }

    @reopens_after_io_error
    def list_chat_media(
        self,
        backup,
        chat_id: int,
        contacts: dict,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> dict:
        """Every file sent in one conversation, newest first: ``{"items", "total"}``.

        For showing a chat's photos, videos, voice messages and documents
        together. One item per file, in the order the conversation reads
        backwards (get_messages' order: date, then ROWID), a message's own
        files in the order they were added. Each item is::

            {"message_id", "date", "is_from_me", "sender", "sender_handle",
             "message_type", "attachment"}

        where ``attachment`` has get_messages' attachment keys and
        ``message_type`` is "audio" for a voice message, else "attachment".
        A file whose record iOS removed while keeping its message is an
        attachment with no id and ``available`` False, as get_messages gives
        it. Left out, as get_messages leaves them out or shows them as
        something else: an iMessage app's own data
        (.pluginPayloadAttachment), a shared location, a group change (a new
        group photo), and tapbacks. ``date_from``/``date_to`` (ISO,
        inclusive) keep the files sent between them.
        """
        db_path = self._get_sms_db(backup)
        if not db_path:
            return {"items": [], "total": 0, "error": "sms.db not found"}
        conn = self._get_conn(db_path, backup)
        if is_legacy_sms_db(conn):
            return {"items": [], "total": 0, "error": LEGACY_SMS_DB_MESSAGE, "empty_reason": "unsupported_format"}
        schema = self._schema(db_path, conn)

        columns = [
            "m.ROWID AS message_id",
            "m.text",
            "m.date",
            "m.is_from_me",
            "h.id AS handle_id_str",
            "h.uncanonicalized_id" if schema['has_uncanonicalized'] else "NULL AS uncanonicalized_id",
            "m.is_audio_message" if schema['has_audio_message'] else "0 AS is_audio_message",
            "m.balloon_bundle_id" if schema['has_balloon_bundle_id'] else "NULL AS balloon_bundle_id",
            "m.item_type" if schema['has_item_type'] else "0 AS item_type",
            ("m.associated_message_type" if schema['has_associated_type']
             else "NULL AS associated_message_type"),
            ("m.destination_caller_id" if schema.get('has_destination_caller_id')
             else "NULL AS destination_caller_id"),
        ]
        date_sql, date_params = apple_date_range_sql("m.date", date_from, date_to)
        in_chat = "cmj.chat_id = ?" + (f" AND {date_sql}" if date_sql else "")
        params = [chat_id, *date_params]
        message_from = f"""
            FROM chat_message_join cmj
            JOIN message m ON m.ROWID = cmj.message_id
            LEFT JOIN handle h ON h.ROWID = m.handle_id
        """
        transfer_name_col = "a.transfer_name" if schema['has_transfer_name'] else "NULL"
        total_bytes_col = "a.total_bytes" if schema['has_total_bytes'] else "NULL"
        with_files = conn.execute(f"""
            SELECT {', '.join(columns)},
                   a.ROWID AS attachment_id,
                   a.filename,
                   a.mime_type,
                   {transfer_name_col} AS transfer_name,
                   {total_bytes_col} AS total_bytes
            {message_from}
            JOIN message_attachment_join maj ON maj.message_id = m.ROWID
            JOIN attachment a ON a.ROWID = maj.attachment_id
            WHERE {in_chat}
        """, params).fetchall()

        # A message whose files' records are gone: no join rows, and nothing
        # in its attributedBody but the files' placeholders (file_placeholders).
        # The blob must name a file transfer, which the SQL checks first so
        # only those few bodies are read.
        gone = []
        if schema['has_attributed_body']:
            unsent_columns = [
                "m.message_summary_info" if schema['has_summary_info'] else "NULL AS message_summary_info",
                "m.date_retracted" if schema['has_date_retracted'] else "NULL AS date_retracted",
            ]
            gone = conn.execute(f"""
                SELECT {', '.join(columns + unsent_columns)}, m.attributedBody
                {message_from}
                WHERE {in_chat}
                  AND m.attributedBody IS NOT NULL
                  AND instr(m.attributedBody, ?) > 0
                  AND NOT EXISTS (SELECT 1 FROM message_attachment_join maj
                                  JOIN attachment a ON a.ROWID = maj.attachment_id
                                  WHERE maj.message_id = m.ROWID
                                    AND COALESCE(a.filename, '') NOT LIKE '%.pluginPayloadAttachment'
                                    AND COALESCE({transfer_name_col}, '') NOT LIKE '%.pluginPayloadAttachment')
            """, [*params, b"__kIMFileTransferGUIDAttributeName"]).fetchall()

        chat_contact_name = ""
        first = conn.execute("""
            SELECT h.id FROM handle h
            INNER JOIN chat_handle_join chj ON chj.handle_id = h.ROWID
            WHERE chj.chat_id = ?
            LIMIT 1
        """, (chat_id,)).fetchone()
        if first:
            chat_contact_name = resolve_contact(first[0], contacts) or first[0]

        def shown(row) -> bool:
            """Whether get_messages shows this message as itself, with its files."""
            if row["associated_message_type"] not in (None, 0):
                return False  # a tapback
            if (row["item_type"] or 0) != 0:
                return False  # a group change or other event: its picture isn't something sent
            return _type_from_bundle_id(row["balloon_bundle_id"]) != "location"

        def item(row, attachment: dict) -> dict:
            handle = row["handle_id_str"] or ""
            if row["is_from_me"]:
                sender = "me"
            else:
                sender = (
                    (resolve_contact(handle, contacts) if handle else "")
                    or (resolve_contact(row["uncanonicalized_id"], contacts) if row["uncanonicalized_id"] else "")
                    or handle
                    or chat_contact_name
                )
            return {
                "message_id": row["message_id"],
                "date": apple_to_iso(row["date"]),
                "is_from_me": bool(row["is_from_me"]),
                "sender": sender,
                "sender_handle": _sender_handle(row, handle, schema),
                "message_type": "audio" if row["is_audio_message"] else "attachment",
                "attachment": attachment,
            }

        found: list[tuple] = []  # (date, message ROWID, attachment order, item)
        seen: set = set()
        for row in with_files:
            name = row["transfer_name"] or ""
            filename = row["filename"] or ""
            if name.endswith('.pluginPayloadAttachment') or filename.endswith('.pluginPayloadAttachment'):
                continue
            key = (row["message_id"], row["attachment_id"])
            if key in seen or not shown(row):
                continue
            seen.add(key)
            found.append((row["date"], row["message_id"], row["attachment_id"], item(row, {
                "attachment_id": row["attachment_id"],
                "filename": filename,
                "mime_type": row["mime_type"],
                "transfer_name": name,
                "total_bytes": row["total_bytes"],
            })))
        for row in gone:
            if not shown(row) or row["is_audio_message"] or row["balloon_bundle_id"]:
                continue
            if row["text"] and clean_message_text(row["text"]):
                continue
            if _summary_info(row["message_summary_info"]).get("rp") or row["date_retracted"]:
                continue  # unsent: get_messages says so, with no files
            for n in range(file_placeholders(row["attributedBody"])):
                found.append((row["date"], row["message_id"], n, item(row, _attachment_not_in_backup())))

        # Newest first, like get_messages' pages (a missing date is the oldest);
        # a message's own files in the order they were added
        found.sort(key=lambda f: f[2])
        found.sort(key=lambda f: (f[0] is not None, f[0] or 0, f[1]), reverse=True)
        items = [f[3] for f in found]
        return {"items": items, "total": len(items)}

    @reopens_after_io_error
    def search_messages(
        self,
        backup,
        query: str,
        contacts: dict,
        chat_id: Optional[int] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 500,
    ) -> dict:
        """Search messages by text content, optionally filtered by chat and date range."""
        db_path = self._get_sms_db(backup)
        if not db_path:
            return {"results": []}

        conn = self._get_conn(db_path, backup)
        if is_legacy_sms_db(conn):
            return {"results": [], "query": query}

        # Detect nanosecond timestamps for date conversion
        schema = self._schema(db_path, conn)
        own_col = ("m.destination_caller_id" if schema.get('has_destination_caller_id')
                   else "NULL AS destination_caller_id")

        results = []
        try:
            sql = f"""
                SELECT
                    m.ROWID AS message_id,
                    m.text,
                    m.date,
                    m.is_from_me,
                    h.id AS handle_id_str,
                    {own_col},
                    cmj.chat_id
                FROM message m
                LEFT JOIN handle h ON h.ROWID = m.handle_id
                INNER JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
                WHERE m.text LIKE ?
            """
            params: list = [f"%{query}%"]

            if chat_id:
                sql += " AND cmj.chat_id = ?"
                params.append(chat_id)

            date_sql, range_params = apple_date_range_sql("m.date", date_from, date_to)
            if date_sql:
                sql += " AND " + date_sql
                params += range_params

            sql += f" ORDER BY m.date ASC LIMIT {int(limit)}"

            rows = conn.execute(sql, params).fetchall()
            for row in rows:
                handle = row["handle_id_str"] or ""
                results.append({
                    "message_id": row["message_id"],
                    "text": row["text"],
                    "date": apple_to_iso(row["date"]),
                    "is_from_me": bool(row["is_from_me"]),
                    "sender": "me" if row["is_from_me"] else (resolve_contact(handle, contacts) or handle),
                    "sender_handle": _sender_handle(row, handle, schema),
                    "chat_id": row["chat_id"],
                })
        except Exception:
            raise

        return {"results": results, "query": query}
