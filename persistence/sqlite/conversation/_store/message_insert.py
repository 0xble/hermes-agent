"""Bounded synchronous message insertion, including the existing FTS triggers.

Every inserter (append batch, flush, compaction, rotation handoff, replace, import) writes through
:func:`insert_message_rows`: one multi-row INSERT per page instead of one Python/SQLite crossing per row,
inside the caller's single write transaction, so a failure on any page rolls back every page."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from hermes_state_write_metrics import add_write_rows, write_phase
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.compaction_display import durable_copy
from persistence.sqlite.conversation._store.display_fold import one_step_rows
from persistence.sqlite.conversation._store.messages_sql import (
    _INSERT_MESSAGE_SQL, _coerce_timestamp, _parse_tool_calls, _tool_calls_count,
)
from persistence.sqlite.conversation._store.rules import stamp_message_uid
from session_rules.turns import MESSAGE_UID

_INSERT_PAGE_ROWS = 200
_INSERT_PAGE_BYTES = 1024 * 1024


def _bound_bytes(params) -> int:
    return sum(len(value.encode("utf-8")) if isinstance(value, str) else len(value)
               if isinstance(value, (bytes, bytearray, memoryview)) else 8 for value in params if value is not None)


def _insert_page(conn, sql: str, session_id: str, page: list[tuple[dict[str, Any], tuple]]) -> None:
    """One multi-row *sql* INSERT for *page* (its FTS triggers run inside it), then its ids stamped on the dicts."""
    # Query actual generated ids rather than assuming a contiguous AUTOINCREMENT
    # range (sqlite_sequence can be ahead of MAX(id)). BEGIN IMMEDIATE excludes
    # other writers, and the shipping triggers never insert messages themselves.
    before = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    prefix, values = sql.split("VALUES", 1)
    with write_phase("insert_sql_fts", thread_cpu=True):
        conn.execute(prefix + "VALUES" + ",".join(values.strip() for _ in page),
                     tuple(value for _, params in page for value in params))
    ids = sorted(one_step_rows(
        conn, "SELECT id, message_uid FROM messages WHERE session_id = ? AND id > ?",
        (session_id, before), ("id", "message_uid")))
    # SQLite allocates increasing rowids in VALUES order. Check both cardinality
    # and logical identities before publishing caller markers. Do not silently
    # adopt ids if an unsupported message-producing trigger changes that contract.
    if len(ids) != len(page) or any(uid != msg[MESSAGE_UID] for (_, uid), (msg, _) in zip(ids, page)):
        raise RuntimeError("message insertion identity mismatch")
    for (row_id, _), (msg, _) in zip(ids, page):
        msg["_row_id"] = row_id


def insert_message_rows(holder: StoreHolder, conn, session_id: str, messages: list[dict[str, Any]], *,
                        originals: dict[str, Any] | None = None, prune_checkpoints: bool = True) -> tuple[int, int]:
    """Insert *messages* in pages (at most ``_INSERT_PAGE_ROWS`` rows, ``_INSERT_PAGE_BYTES`` of bound values,
    and the connection's variable limit) on the caller's transaction -> ``(inserted, tool_call_count)``.
    Never commits: FTS and row publication stay atomic with the caller's other writes."""
    from persistence.sqlite._schema import _disable_fts_automerge_for_writer
    from persistence.sqlite.conversation._store.messages import (
        _message_row_params, _prune_shadowed_checkpoints, _stamp_tool_call_uids,
    )
    from persistence.sqlite.conversation._store.transcript_repair import stamp_inserted_row_snapshots
    if not messages:
        return 0, 0
    now_ts = time.time()
    inserted = tool_calls_total = 0
    batch_tool_index: dict[str, str] = {}
    page: list[tuple[dict[str, Any], tuple]] = []
    page_bytes = 0
    row_limit = min(_INSERT_PAGE_ROWS,
                    conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // _INSERT_MESSAGE_SQL.count("?"))
    if row_limit < 1:
        raise sqlite3.OperationalError("too many SQL variables")
    _disable_fts_automerge_for_writer(holder, conn.cursor())
    for msg in messages:
        with write_phase("insert_prepare", thread_cpu=True):
            role = msg.get("role", "unknown")
            tool_calls = _parse_tool_calls(msg.get("tool_calls"))
            message_timestamp = _coerce_timestamp(msg.get("timestamp"), now_ts)
            # The durable per-message id: kept when the dict carries one (a copy of an already-stored
            # message), minted and stamped on the dict otherwise. Stamped BEFORE the bind so the row and
            # the live dict never disagree. Tool calls get their per-occurrence ids the same way.
            stamp_message_uid(msg)
            _stamp_tool_call_uids(msg, tool_calls, batch_tool_index)
            stored = durable_copy(msg, originals, message_timestamp) if originals else msg
            params = _message_row_params(holder,
                session_id, role, stored, tool_calls, message_timestamp, keep_reasoning=role == "assistant")
            size = _bound_bytes(params)
        if page and (len(page) >= row_limit or page_bytes + size > _INSERT_PAGE_BYTES):
            _insert_page(conn, _INSERT_MESSAGE_SQL, session_id, page)
            page, page_bytes = [], 0
        # Keep the caller's live row aligned with the durable identity. Rows created without an explicit
        # timestamp (notably mid-turn steers) may be carried through several compaction generations; if
        # the generated timestamp exists only in SQLite, every copy receives a new identity and renders
        # as another logical message.
        msg["timestamp"] = message_timestamp
        page.append((msg, params))
        page_bytes += size
        inserted += 1
        tool_calls_total += _tool_calls_count(tool_calls)
        now_ts = max(now_ts, message_timestamp) + 1e-6
    if page:
        _insert_page(conn, _INSERT_MESSAGE_SQL, session_id, page)
    if prune_checkpoints:
        with write_phase("insert_checkpoints", thread_cpu=True):
            _prune_shadowed_checkpoints(holder, conn, session_id, messages)
    # Every inserter gets the new rows' own stored-row digest, so a later re-flush of these dicts takes the
    # versioned rewrite path instead of the legacy one. One batched SELECT; hash the STORED rows (column
    # affinity rewrites bind values).
    with write_phase("insert_snapshots", thread_cpu=True):
        stamp_inserted_row_snapshots(conn, session_id, messages)
    add_write_rows("inserted", inserted)
    return inserted, tool_calls_total
