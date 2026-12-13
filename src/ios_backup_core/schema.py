"""
PRAGMA-based iOS SQLite schema detection.

Extracted from messages.py get_messages() lines 510-535.
Probes column existence once and caches the result — schema never changes
for a given backup.
"""

import sqlite3
from typing import Optional

from ios_backup_core.timestamps import db_uses_nanoseconds


def detect_message_schema(conn: sqlite3.Connection) -> dict:
    """Probe sms.db for optional columns. Returns dict of capability flags.

    Extracted verbatim from the inline _pragma_cache population in
    messages.py:get_messages(). Do not alter — column names are authoritative
    for what iOS versions ship in sms.db.

    Returns:
        has_attributed_body   — 'attributedBody' column present (iOS 9+)
        has_payload_data      — 'payload_data' column present (link previews)
        has_balloon_bundle_id — 'balloon_bundle_id' column present (iMessage extensions)
        has_audio_message     — 'is_audio_message' column present
        has_item_type         — 'item_type' column present (FaceTime, location events)
        has_share_status      — 'share_status' column present (location sharing)
        has_share_direction   — 'share_direction' column present (location sharing)
        has_uncanonicalized   — 'uncanonicalized_id' in handle table (iOS 13+)
        has_group_action_type — 'group_action_type' column present (group changes)
        has_other_handle      — 'other_handle' column present (who was added/removed)
        has_group_title       — 'group_title' column present (conversation renamed)
        has_error             — 'error' column present
        has_summary_info      — 'message_summary_info' column present (unsent, edits)
        has_date_retracted    — 'date_retracted' column present (iOS 16+)
        has_associated_type   — 'associated_message_type' column present
                                (tapbacks; iOS 10+)
        has_message_service   — 'service' column present ("iMessage", "SMS"
                                or "RCS" per message; a chat can mix them)
        has_destination_caller_id — 'destination_caller_id' column present:
                                the phone's own number or email in each
                                message (the one it was sent from or to)
        has_chat_display_name — 'display_name' in chat table (named group
                                chats; not in the oldest sms.db files)
        has_transfer_name     — 'transfer_name' in attachment table (likewise)
        has_total_bytes       — 'total_bytes' in attachment table (likewise)
        has_join_message_date — 'message_date' in chat_message_join (iOS 11+):
                                each message's date beside its chat, indexed
                                with the chat, so a chat reads in date order
        uses_nanoseconds      — timestamps stored as nanoseconds (iOS 14+)
    """
    msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(message)").fetchall()}
    handle_cols = {r[1] for r in conn.execute("PRAGMA table_info(handle)").fetchall()}
    chat_cols = {r[1] for r in conn.execute("PRAGMA table_info(chat)").fetchall()}
    attachment_cols = {r[1] for r in conn.execute("PRAGMA table_info(attachment)").fetchall()}
    join_cols = {r[1] for r in conn.execute("PRAGMA table_info(chat_message_join)").fetchall()}
    return {
        'has_attributed_body':   'attributedBody'     in msg_cols,
        'has_payload_data':      'payload_data'       in msg_cols,
        'has_balloon_bundle_id': 'balloon_bundle_id'  in msg_cols,
        'has_audio_message':     'is_audio_message'   in msg_cols,
        'has_item_type':         'item_type'          in msg_cols,
        'has_share_status':      'share_status'       in msg_cols,
        'has_share_direction':   'share_direction'    in msg_cols,
        'has_uncanonicalized':   'uncanonicalized_id' in handle_cols,
        'has_group_action_type': 'group_action_type'  in msg_cols,
        'has_other_handle':      'other_handle'       in msg_cols,
        'has_group_title':       'group_title'        in msg_cols,
        'has_error':             'error'              in msg_cols,
        'has_summary_info':      'message_summary_info' in msg_cols,
        'has_date_retracted':    'date_retracted'     in msg_cols,
        'has_associated_type':   'associated_message_type' in msg_cols,
        'has_message_service':   'service'            in msg_cols,
        'has_destination_caller_id': 'destination_caller_id' in msg_cols,
        'has_chat_display_name': 'display_name'       in chat_cols,
        'has_transfer_name':     'transfer_name'      in attachment_cols,
        'has_total_bytes':       'total_bytes'        in attachment_cols,
        'has_join_message_date': 'message_date'       in join_cols,
        'uses_nanoseconds':      db_uses_nanoseconds(conn),
    }


def is_legacy_sms_db(conn: sqlite3.Connection) -> bool:
    """True for an sms.db from iOS 5 or earlier, which has no chat_message_join.

    iOS 6 rebuilt sms.db around chats and handles (the schema iOS still
    uses); before that, messages hung off msg_group, which this library
    doesn't read.
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    return "chat_message_join" not in tables


def detect_call_schema(conn: sqlite3.Connection) -> dict:
    """Probe CallHistory.storedata for optional columns.

    Returns:
        has_service_provider — 'ZSERVICE_PROVIDER' column present (iOS 10+)
        has_is_video         — 'ZIS_VIDEO' column present (iOS 10+)
        uses_zcallrecord     — True if using ZCALLRECORD table (modern schema)
    """
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    if 'ZCALLRECORD' not in tables:
        return {
            'has_service_provider': False,
            'has_is_video': False,
            'uses_zcallrecord': False,
        }

    columns = {r[1] for r in conn.execute("PRAGMA table_info(ZCALLRECORD)").fetchall()}
    return {
        'has_service_provider': 'ZSERVICE_PROVIDER' in columns,
        'has_is_video':         'ZIS_VIDEO'         in columns,
        'uses_zcallrecord':     True,
    }


def build_select(columns: list[str], available: set[str]) -> list[str]:
    """Return the subset of *columns* that exist in *available*.

    Useful for constructing SELECT lists that work across iOS versions
    without querying columns that don't exist on older schemas.

    Example:
        select_cols = build_select(
            ['attributedBody', 'balloon_bundle_id', 'text'],
            msg_cols,
        )
    """
    return [col for col in columns if col in available]
