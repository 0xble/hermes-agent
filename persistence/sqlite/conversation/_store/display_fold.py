"""Display-fold planning, affected-group closure, and the full-fold oracle.

Compaction re-folds display generations (one ``display_order`` slot per logical message) inside its write
transaction. Recomputing a row's display key decodes its payload, and a long topic session retains thousands of
compacted rows. :func:`_display_fold_plan` recomputes every key on a pooled reader snapshot WITHOUT the writer
lock; inside the transaction :func:`_begin_display_fold` proves the snapshot still describes the stored prefix,
and :func:`_reconcile_display_orders` then folds only the affected groups, reading payloads only for rows the
snapshot did not see or that changed since. An unproven snapshot keeps the whole-index fold, and no plan keeps the
full payload fold: every path produces the same fold.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import sqlite3
from typing import Any, Optional

from hermes_state_write_metrics import add_write_rows, timed_write_phase, write_phase
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.identity import _GIL_HELD_HASH_CHUNK
from persistence.sqlite.conversation._store.sql_common import _placeholders
from session_rules.turns import _INFLIGHT_TASK_REPLAY_HEADER, INFLIGHT_TASK_RESTATEMENT, STEER_DISPLAY_KIND

logger = logging.getLogger("hermes_state")
_Freshness = tuple[sqlite3.Connection, int, int]
# The frame's ASCII lead: a JSON-encoded parts list stores the frame's em dash as ``\\u2014``.
_REPLAY_FRAME_GATE = _INFLIGHT_TASK_REPLAY_HEADER.split(" \u2014", 1)[0]
_REPLAY_FRAME_SCAN = len(_INFLIGHT_TASK_REPLAY_HEADER) + 200  # leading whitespace / a JSON list's first part
_VISIBLE = " AND (active = 1 OR compacted = 1)"
# ``api_content`` is read only for a steer row, whose words live in that sidecar (#132165).
_STEER_SIDECAR_SQL = f"CASE WHEN display_kind = '{STEER_DISPLAY_KIND}' THEN api_content END"
_DISPLAY_FOLD_COLUMNS = ("id", "role", "content", "timestamp", "tool_call_id", "tool_calls", "tool_name",
                         "display_kind", "display_metadata", "display_order", "display_identity", "api_content")
_CARRIER_FOLD_COLUMNS = (*_DISPLAY_FOLD_COLUMNS, "message_uid", "absorbed_message_uids", "_compressed_summary", "active")


def _select_columns(columns: tuple[str, ...]) -> str:
    return "SELECT " + ", ".join(
        f"{_STEER_SIDECAR_SQL} AS api_content" if column == "api_content" else column for column in columns
    ) + " FROM messages"


_DISPLAY_FOLD_COLUMNS_SQL = _select_columns(_DISPLAY_FOLD_COLUMNS)
_CARRIER_FOLD_COLUMNS_SQL = _select_columns(_CARRIER_FOLD_COLUMNS)


def _canonical_identity(holder: StoreHolder, row, uid_identity: dict) -> bytes:
    """*row*'s recomputed display identity, the summary-carrier rule applied (rows scanned in id order).

    The key functions are looked up on the transcript module at call time, so the fold and every display read
    share the one definition of a logical message."""
    from persistence.sqlite.conversation._store import messages
    return messages._fold_summary_carrier(
        row, messages._display_identity(messages._display_dedupe_key(holder, row)), uid_identity)


def _row_identity(holder: StoreHolder, row) -> bytes:
    from persistence.sqlite.conversation._store import messages
    return messages._display_identity(messages._display_dedupe_key(holder, row))


def _exact_cell(column: str) -> str:
    """One column as JSON that decodes to the exact value and type ``sqlite3`` returns. REAL goes
    through ``%!.17g`` (the runtime's JSON REAL rendering keeps only 15 digits); a REAL zero is
    flagged because neither form keeps its sign."""
    return (f"CASE typeof({column}) WHEN 'blob' THEN json_object('b', hex({column})) "
            f"WHEN 'real' THEN CASE WHEN {column} = 0 THEN json_object('z', 0) "
            f"ELSE json_object('r', printf('%!.17g', {column})) END "
            f"ELSE json_array({column}) END")


def _decode_cell(cell):
    if isinstance(cell, list):
        return cell[0]
    if "b" in cell:
        return bytes.fromhex(cell["b"])
    return float(cell["r"])


def one_step_rows(conn: sqlite3.Connection, select_sql: str, params, columns: tuple[str, ...]) -> list[tuple]:
    """The rows of *select_sql* (selecting *columns*), fetched in ONE SQLite step, in no set order.

    Each row a cursor yields releases and re-takes the GIL. With the gateway's busy threads every
    re-take waits a switch interval, so the off-lock plan's ~17k rows took 80 s behind a single
    CPU-bound thread (0.5 s alone) and pinned a compression worker past its ceiling, and the
    in-lock 19k-row display index held the writer 5-9 s (2026-10-25). A page holding a REAL zero
    is refetched conventionally to keep the zero's sign.
    """
    cells = ", ".join(_exact_cell(column) for column in columns)
    page = conn.execute(f"SELECT json_group_array(json_array({cells})) FROM ({select_sql})", params).fetchone()[0]
    rows = []
    for raw in json.loads(page):
        if any(isinstance(cell, dict) and "z" in cell for cell in raw):
            return [tuple(row) for row in conn.execute(select_sql, params)]
        rows.append(tuple(map(_decode_cell, raw)))
    return rows


def fold_rows(conn: sqlite3.Connection, select_sql: str, params,
              columns: tuple[str, ...] = _DISPLAY_FOLD_COLUMNS) -> list[dict]:
    """Rows of a ``_DISPLAY_FOLD_COLUMNS_SQL`` query as dicts in id order, in one SQLite step."""
    rows = [dict(zip(columns, row))
            for row in one_step_rows(conn, select_sql, params, columns)]
    rows.sort(key=lambda row: row["id"])
    return rows


_DISPLAY_IDENTITY_INDEX_SQL = ("SELECT id, display_identity, display_order FROM messages "
                              "INDEXED BY idx_messages_display_identity WHERE session_id = ? "
                              "AND display_identity IS NOT NULL" + _VISIBLE)
_DISPLAY_BACKFILL_INDEX_SQL = ("SELECT id, display_identity, display_order FROM messages "
                              "INDEXED BY idx_messages_display_backfill WHERE session_id = ? "
                              "AND (display_order IS NULL OR display_identity IS NULL)" + _VISIBLE)


def _display_prefix_signature(conn, session_id: str, anchor: int) -> bytes | None:
    """Fingerprint the stored display rows at or below the snapshot's high-water mark."""
    signature = hashlib.blake2b(digest_size=16)
    for query, order in (
        (_DISPLAY_IDENTITY_INDEX_SQL, "display_identity, display_order, id"),
        (_DISPLAY_BACKFILL_INDEX_SQL, "id"),
    ):
        # A payload edit can leave a missing identity NULL, so such a row
        # cannot certify the snapshot. Unexpected storage classes also fall back.
        invalid, encoded = conn.execute(
            "SELECT count(*) != count(cell), group_concat(cell, '|') FROM ("
            "SELECT CASE WHEN typeof(display_identity) = 'blob' "
            "AND typeof(display_order) IN ('integer', 'null') THEN "
            "id || ':' || hex(display_identity) || ':' || coalesce(display_order, 'n') END AS cell "
            f"FROM ({query} AND id <= ? ORDER BY {order}))",
            (session_id, anchor),
        ).fetchone()
        if invalid:
            return None
        payload = memoryview((encoded or "").encode("ascii"))
        # Retaking the GIL under load would extend the writer hold after SQL returns.
        for start in range(0, len(payload), _GIL_HELD_HASH_CHUNK):
            signature.update(payload[start:start + _GIL_HELD_HASH_CHUNK])
        signature.update(b"\0")
    return signature.digest()


_PAYLOAD_PAGE_BYTES = 1024 * 1024
_PAYLOAD_SIZE_SQL = " + ".join(
    f"COALESCE(length(CAST(m.{column} AS BLOB)), 0)" for column in _CARRIER_FOLD_COLUMNS
    if column != "api_content") + (
    f" + COALESCE(length(CAST(CASE WHEN m.display_kind = '{STEER_DISPLAY_KIND}' THEN m.api_content END AS BLOB)), 0)")


def _payload_page(conn, where_sql, params, *, by_session=True):
    # Retain only ids and byte counts in SQLite. Stop before reading another payload
    # once the budget is consumed, but always admit one oversized row. Materializing
    # 200 multi-MB messages at once regresses legacy display reads' memory bound.
    index = "INDEXED BY idx_messages_session_id " if by_session else ""
    page = json.loads(conn.execute(
        "WITH RECURSIVE eligible(id) AS MATERIALIZED ("
        "SELECT id FROM messages " + index + "WHERE " + where_sql +
        " ORDER BY id LIMIT 200), page(id, size) AS ("
        f"SELECT m.id, {_PAYLOAD_SIZE_SQL} FROM messages m "
        "WHERE m.id = (SELECT MIN(id) FROM eligible) UNION ALL "
        f"SELECT m.id, page.size + {_PAYLOAD_SIZE_SQL} FROM page JOIN messages m "
        "ON m.id = (SELECT MIN(id) FROM eligible WHERE id > page.id) "
        f"WHERE page.size + {_PAYLOAD_SIZE_SQL} <= ?) "
        "SELECT json_group_array(json_array(id, size)) FROM page",
        (*params, _PAYLOAD_PAGE_BYTES)).fetchone()[0])
    if not page:
        return []
    ids = [row[0] for row in page]
    if len(page) == 1 and page[0][1] > _PAYLOAD_PAGE_BYTES:
        # Do not expand one very large string/BLOB through JSON just to batch one row.
        row = conn.execute(_CARRIER_FOLD_COLUMNS_SQL + " WHERE id = ?", ids).fetchone()
        return [dict(zip(_CARRIER_FOLD_COLUMNS, row))]
    return fold_rows(conn, f"{_CARRIER_FOLD_COLUMNS_SQL} WHERE id IN ({_placeholders(ids)})",
                     ids, _CARRIER_FOLD_COLUMNS)


def _stale_payload_rows(conn, row_ids):
    row_ids = sorted(row_ids)
    for start in range(0, len(row_ids), 200):
        pending = row_ids[start:start + 200]
        while pending:
            rows = _payload_page(conn, f"id IN ({_placeholders(pending)})", pending, by_session=False)
            if not rows:
                break
            yield from rows
            pending = [row_id for row_id in pending if row_id > rows[-1]["id"]]


def _apply_display_updates(conn, updates):
    # One SQLite step per page, not per UPDATE. Bound parameters below the legacy
    # 999-variable limit. UPDATE FROM preserves BLOB identities without JSON/text coercion.
    for start in range(0, len(updates), 200):
        page = updates[start:start + 200]
        values = ",".join("(?,?,?)" for _ in page)
        cursor = conn.execute(
            "UPDATE messages SET display_order = repairs.column1, display_identity = repairs.column2 "
            f"FROM (VALUES {values}) AS repairs WHERE messages.id = repairs.column3",
            tuple(value for row in page for value in row))
        add_write_rows("display_reconciled", cursor.rowcount)


class _DisplaySlots:
    """Share the same UID and legacy slot rules across the snapshot, full and affected folds."""

    def __init__(self, conn, session_id: str):
        self.conn, self.session_id = conn, session_id
        self.first: dict[bytes, int] = {}
        self.owners: dict[int, str] = {}
        self.uid_slots: dict[tuple[str, bytes], int] = {}
        self.multiple = {uid for (uid,) in one_step_rows(conn,
            "SELECT message_uid FROM messages WHERE session_id = ? AND active = 1 AND message_uid IS NOT NULL "
            "GROUP BY message_uid HAVING COUNT(*) > 1", (session_id,), ("message_uid",))}

    def slot(self, row_id, stored, order, identity, uid, active, restated):
        # Only a retained target in this session proves a legacy forward
        # link. A dangling or foreign slot must go through ordinary repair.
        if not active and (order or 0) > row_id and self.conn.execute(
                "SELECT 1 FROM messages WHERE id = ? AND session_id = ?" + _VISIBLE,
                (order, self.session_id)).fetchone():
            return None
        kept = order if stored == identity and order is not None and order <= row_id else row_id
        candidate = self.first.setdefault(identity, kept)
        if not uid:
            return row_id
        # Identical replies on the same clock tick can have distinct UIDs.
        # Only a restatement may occupy another identified message's slot.
        if candidate in self.owners and self.owners[candidate] != uid and not restated:
            candidate = row_id
        candidate = self.uid_slots.setdefault((uid, identity), candidate)
        self.owners.setdefault(candidate, uid)
        return row_id if active and uid in self.multiple else candidate


class _FoldPlan(dict[int, tuple[Optional[bytes], bytes, Optional[int]]]):
    """Snapshot rows: (stored identity, canonical identity, stored order)."""

    def __init__(self, session_id: str, freshness: _Freshness | None = None):
        super().__init__()
        self.session_id = session_id
        self.freshness = freshness
        self.prefix_signature: tuple[int, bytes] | None = None
        self.aliases: dict[bytes, set[bytes]] = {}
        self.repair_keys: set[bytes] = set()
        self.restated: set[int] = set()

    def add(self, row, canonical, slots):
        from persistence.sqlite.conversation._store.messages import _restated_uids

        row_id, stored, order = row["id"], row["display_identity"], row["display_order"]
        self[row_id] = (stored, canonical, order)
        if _restated_uids(row):
            self.restated.add(row_id)
        if stored is not None:
            self.aliases.setdefault(canonical, set()).add(stored)
        expected = slots.slot(row_id, stored, order, canonical, row["message_uid"], row["active"],
                              row_id in self.restated)
        if expected is not None and (stored != canonical or order != expected):
            self.repair_keys.add(canonical)


@dataclass
class _AffectedFold:
    plan: _FoldPlan
    keys: set[bytes]
    insert_after: int


def _freshness(conn: sqlite3.Connection | None) -> _Freshness | None:
    if conn is None:
        return None
    row = conn.execute("PRAGMA main.data_version").fetchone()
    if row is None or not isinstance(row[0], int):
        return None
    return conn, conn.total_changes, row[0]


def _display_fold_plan(holder: StoreHolder, session_id: str) -> Optional[_FoldPlan]:
    """``{row id: (stored identity, recomputed identity, order)}`` for every retained row of
    *session_id*, read from one pooled-reader snapshot WITHOUT the writer lock.

    Recomputing the display key decodes every row the session ever compacted (thousands of
    rows and megabytes of content for a long topic session). Under the writer lock that read
    stalled every other writer on a loaded disk (2026-10-11 10:57: 21 turns queued behind an
    ``archive_and_compact``). The plan is only a hint: :func:`_reconcile_display_orders`
    reuses a recomputed identity only while the row's stored identity still equals the one
    this snapshot saw. A content, role, timestamp, tool or display_kind change in between
    nulls the stored identity (``messages_display_identity_update``). User handoff keys use
    only the live view's content, not its presentation metadata. Metadata-only edits do
    not invalidate that identity, and display visibility is filtered separately on read.
    Changed rows and summary carriers outside the snapshot are recomputed under the lock.
    Alias/repair discovery is also off-lock. The writer token or an unchanged indexed
    prefix gates affected-group enumeration. Unproven snapshots retain the whole-index fold.
    ``None`` (no WAL reader, a read-only store, any read error) keeps the full in-lock scan."""
    from persistence.sqlite.admin.publication import state_lock
    if not session_id or getattr(holder, "read_only", False) or not getattr(holder, "_wal_active", False):
        return None
    try:
        # Capture BEFORE the reader snapshot. Capturing after it could bless a write
        # that the snapshot cannot see. Use the writer's own admission guard.
        with state_lock(holder._lock, db_path=holder.db_path):
            plan = _FoldPlan(session_id, _freshness(holder._conn))
        with holder._read_ctx() as conn:
            if conn is holder._conn:  # degraded read path runs on the writer under its lock
                return None
            conn.execute("BEGIN")
            try:
                last_id = 0
                uid_identity: dict[str, bytes] = {}
                slots = _DisplaySlots(conn, session_id)
                while True:
                    rows = _payload_page(conn, "session_id = ? AND id > ?" + _VISIBLE, (session_id, last_id))
                    if not rows:
                        break
                    for row in rows:
                        plan.add(row, _canonical_identity(holder, row, uid_identity), slots)
                    last_id = rows[-1]["id"]
                try:
                    anchor = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
                    signature = _display_prefix_signature(conn, session_id, anchor)
                except sqlite3.Error as exc:
                    logger.debug("display prefix proof unavailable for %s: %s", session_id, exc)
                else:
                    if signature is not None:
                        plan.prefix_signature = (anchor, signature)
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        logger.debug("display fold plan for %s unavailable, folding under the lock: %s", session_id, exc)
        return None
    return plan


@timed_write_phase("display_index")
def _visible_display_index(holder: StoreHolder, conn, session_id: str) -> list[tuple[int, Optional[bytes], Optional[int]]]:
    """Retained active/compacted row identities in id order, without reading message payloads."""
    rows: dict[int, tuple[int, Optional[bytes], Optional[int]]] = {}
    for name, sql in (("display_identity", _DISPLAY_IDENTITY_INDEX_SQL),
                      ("display_backfill", _DISPLAY_BACKFILL_INDEX_SQL)):
        with write_phase(f"{name}_enumerate", thread_cpu=True):
            fetched = one_step_rows(conn, sql, (session_id,), ("id", "display_identity", "display_order"))
            for row in fetched:
                rows[row[0]] = row
            add_write_rows(f"{name}_rows", len(fetched))
    with write_phase("display_materialize", thread_cpu=True):
        add_write_rows("display_materialized_rows", len(rows))
        return [rows[row_id] for row_id in sorted(rows)]


def _rekey_removed_steers(holder: StoreHolder, conn, session_id: str) -> None:
    """A removed steer row gets its identity again (its slot is never read): one stored before the steer
    sidecar was keyed holds the prompt's identity, which the removed-row reads compare by."""
    last_id = 0
    while True:
        # Match the partial index instead of walking every archived message under the writer lock.
        rows = _payload_page(
            conn, f"session_id = ? AND id > ? AND active = 0 AND compacted = 0 AND display_kind = '{STEER_DISPLAY_KIND}'",
            (session_id, last_id), by_session=False)
        if not rows:
            return
        last_id = rows[-1]["id"]
        _apply_display_updates(conn, [(row["display_order"], identity, row["id"]) for row in rows
                                      if (identity := _row_identity(holder, row)) != row["display_identity"]])


@timed_write_phase("display_reconcile")
def _reconcile_display_orders(holder: StoreHolder, conn, session_id: str,
                              plan: _FoldPlan | _AffectedFold | None = None) -> None:
    """Re-fold split display generations by the recomputed display key.

    A compaction generation that computed the display identity differently (or cloned
    without inheriting it) leaves one logical message in two ``display_order`` groups,
    and ``GROUP BY display_order`` then projects it twice (#122167). Folding by the same
    recomputed key ``_dedupe_display_generations`` uses keeps every display projection
    on one definition of a logical message; the live copy wins its group via the read
    path's ``ORDER BY candidate.active DESC, candidate.id DESC``. Writes only on drift.

    With a *plan* from :func:`_display_fold_plan`, rows the snapshot already recomputed
    are folded from narrow identity/order queries, and only new or changed rows have their
    payloads read and recomputed here. The result is the same fold as the full scan below."""
    _rekey_removed_steers(holder, conn, session_id)
    if isinstance(plan, _AffectedFold):
        try:
            visible, identities = _affected_display_index(holder, conn, session_id, plan)
        except sqlite3.OperationalError as exc:
            logger.debug("affected display index unavailable for %s, full index: %s", session_id, exc)
            plan = plan.plan
        else:
            add_write_rows("display_incremental", 1)
            _fold_display_orders(holder, conn, visible, plan.plan, identities)
            return
    add_write_rows("display_fallback", 1)
    if plan is not None:
        try:
            visible = _visible_display_index(holder, conn, session_id)
        except sqlite3.DatabaseError as exc:  # a display index is missing (or a page too long): full scan
            logger.debug("display index read failed for %s, full fold: %s", session_id, exc)
        else:
            _fold_display_orders(holder, conn, visible, plan)
            return
    with write_phase("display_full_fold"):
        from persistence.sqlite.conversation._store.messages import _restated_uids
        slots = _DisplaySlots(conn, session_id)
        uid_identity: dict[str, bytes] = {}
        last_id = 0
        while True:
            # Bound payload materialization like the off-lock plan. Streaming a row at a
            # time releases/reacquires the GIL for every retained historical message.
            rows = _payload_page(conn, "session_id = ? AND id > ?" + _VISIBLE, (session_id, last_id))
            batch_start = last_id
            updates = []
            for row in rows:
                last_id = row["id"]
                identity = _canonical_identity(holder, row, uid_identity)
                order = slots.slot(last_id, row["display_identity"], row["display_order"], identity,
                                   row["message_uid"], row["active"], _restated_uids(row))
                if order is not None and (order != row["display_order"] or identity != row["display_identity"]):
                    updates.append((order, identity, last_id))
            if last_id == batch_start:
                break
            _apply_display_updates(conn, updates)


def _resolve_display_identities(holder: StoreHolder, conn, visible, plan):
    """Stored equality validates payload reuse, not membership or presentation metadata."""
    # Ordinary inserts already carry their canonical identity. A summary carrier with a
    # message UID may instead inherit an earlier reply's identity. Check only new row IDs
    # for that marker, without reading their payloads under the writer lock.
    stale = [row_id for row_id, stored, _order in visible
             if stored is None or (row_id in plan and plan[row_id][0] != stored)]
    new_ids = [row_id for row_id, stored, _order in visible
               if stored is not None and row_id not in plan]
    for start in range(0, len(new_ids), 500):
        batch = new_ids[start:start + 500]
        stale.extend(row[0] for row in conn.execute(
            f"SELECT id FROM messages WHERE id IN ({_placeholders(batch)}) AND message_uid IS NOT NULL "
            "AND (_compressed_summary = 1 OR (role = 'user' AND (instr(display_metadata, ?) > 0 "
            "OR instr(substr(CAST(content AS BLOB), 1, ?), CAST(? AS BLOB)) > 0)))",  # JSON-encoded content starts with a NUL
            (*batch, INFLIGHT_TASK_RESTATEMENT, _REPLAY_FRAME_SCAN, _REPLAY_FRAME_GATE)))
    fresh: dict[int, tuple[bytes, bool]] = {}
    add_write_rows("display_stale", len(stale))
    with write_phase("display_stale_decode"):
        for row in _stale_payload_rows(conn, stale):
            identity = _row_identity(holder, row)
            restated = ()
            if row["message_uid"]:
                # The carrier rule: a summary carrier or a re-stated request is a copy of the first row
                # holding the uid it repeats.
                from persistence.sqlite.conversation._store import messages
                restated = messages._restated_uids(row)
                uids = dict.fromkeys((row["message_uid"], *restated))
                first_by_uid = {}
                for uid in uids:
                    original = conn.execute(
                        _CARRIER_FOLD_COLUMNS_SQL + " WHERE session_id = "
                        "(SELECT session_id FROM messages WHERE id = ?) AND message_uid = ? "
                        "AND id < ?" + _VISIBLE + " ORDER BY id LIMIT 1",
                        (row["id"], uid, row["id"])).fetchone()
                    if original is not None:
                        first_by_uid[uid] = _row_identity(holder, dict(zip(_CARRIER_FOLD_COLUMNS, original)))
                identity = messages._fold_summary_carrier(row, identity, first_by_uid)
            fresh[row["id"]] = (identity, bool(restated))
    return {row_id: fresh[row_id] if row_id in fresh else
            (plan[row_id][1], row_id in plan.restated) if row_id in plan else (stored, False)
            for row_id, stored, _order in visible}


@timed_write_phase("display_planned_fold")
def _fold_display_orders(holder: StoreHolder, conn, visible, plan, identities=None) -> None:
    """Fold complete canonical groups, ordered by their surviving row ids."""
    if identities is None:
        identities = _resolve_display_identities(holder, conn, visible, plan)
    slots = _DisplaySlots(conn, plan.session_id)
    updates = []
    # The identity indexes cover only slot and hash. Read current ownership
    # for each affected page without fetching message bodies or old sessions.
    for start in range(0, len(visible), 500):
        page = visible[start:start + 500]
        ids = [row_id for row_id, _, _ in page]
        ownership = {row_id: (uid, active) for row_id, uid, active in one_step_rows(
            conn, f"SELECT id, message_uid, active FROM messages WHERE id IN ({_placeholders(ids)})",
            ids, ("id", "message_uid", "active"))}
        for row_id, stored, order in page:
            identity, restated = identities[row_id]
            folded = slots.slot(row_id, stored, order, identity, *ownership[row_id], restated)
            if folded is not None and (folded != order or identity != stored):
                updates.append((folded, identity, row_id))
    if updates:
        with write_phase("display_updates"):
            _apply_display_updates(conn, updates)


@timed_write_phase("display_freshness")
def _begin_display_fold(holder: StoreHolder, conn, plan):
    """Called after BEGIN IMMEDIATE, before any compaction mutation, on every retry."""
    if plan is None or plan.freshness is None:
        return plan
    try:
        current = _freshness(conn)
        if current is None or current[0] is not plan.freshness[0]:
            return plan
        if current[1:] == plan.freshness[1:]:
            anchor = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
        elif plan.prefix_signature is None:
            return plan
        else:
            # A write in another session, an append, or a rollback can
            # invalidate the connection token without changing this prefix.
            anchor, expected = plan.prefix_signature
            if _display_prefix_signature(conn, plan.session_id, anchor) != expected:
                return plan
            add_write_rows("display_prefix_revalidated", 1)
    except sqlite3.Error as exc:
        logger.debug("display freshness check unavailable, full index: %s", exc)
        return plan
    return _AffectedFold(plan, set(plan.repair_keys), anchor)


@timed_write_phase("display_preimages")
def _seed_display_removals(holder: StoreHolder, conn, session_id: str, selection: Any, row_ids: list[int]) -> None:
    """Before *row_ids* leave display (rewind flags), add their groups to the affected fold."""
    if not isinstance(selection, _AffectedFold):
        return
    for start in range(0, len(row_ids), 500):
        chunk = row_ids[start:start + 500]
        rows = one_step_rows(conn,
            "SELECT id, display_identity, display_order FROM messages "
            f"WHERE session_id = ? AND id IN ({_placeholders(chunk)})" + _VISIBLE,
            (session_id, *chunk), ("id", "display_identity", "display_order"))
        add_write_rows("display_preimage_rows", len(rows))
        identities = _resolve_display_identities(holder, conn, rows, selection.plan)
        selection.keys.update(identity for identity, _ in identities.values())
        selection.keys.update(row[1] for row in rows if row[1] is not None)


@timed_write_phase("display_index")
def _affected_display_index(holder: StoreHolder, conn, session_id: str, selection: _AffectedFold):
    """Close affected canonical groups over their stored aliases, without a history scan."""
    plan = selection.plan
    pending: set[bytes] = set()
    queried: set[bytes] = set()
    expanded: set[bytes] = set()
    selected = {}
    identities = {}

    def enqueue(key):
        aliases = [key]
        while aliases:
            key = aliases.pop()
            if key not in queried:
                pending.add(key)
            if key not in expanded:
                expanded.add(key)
                aliases.extend(plan.aliases.get(key, ()))

    for key in selection.keys:
        enqueue(key)

    def include(rows):
        # Backfill and identity cursors can overlap. Decode a selected payload once.
        unseen = [tuple(row) for row in rows if row[0] not in selected]
        resolved = _resolve_display_identities(holder, conn, unseen, plan)
        for row in unseen:
            selected[row[0]] = row
            canonical = resolved[row[0]]
            identities[row[0]] = canonical
            enqueue(canonical[0])
            if row[1] is not None:
                enqueue(row[1])

    # Actual stored values, not input dict keys or copied raw clone identities.
    with write_phase("display_new_enumerate", thread_cpu=True):
        rows = one_step_rows(conn,
            "SELECT id, display_identity, display_order FROM messages "
            "INDEXED BY idx_messages_session_id WHERE session_id = ? AND id > ?" + _VISIBLE,
            (session_id, selection.insert_after), ("id", "display_identity", "display_order"))
        add_write_rows("display_new_rows", len(rows))
        include(rows)
    with write_phase("display_backfill_enumerate", thread_cpu=True):
        rows = one_step_rows(conn, _DISPLAY_BACKFILL_INDEX_SQL, (session_id,),
                             ("id", "display_identity", "display_order"))
        add_write_rows("display_backfill_rows", len(rows))
        include(rows)
    with write_phase("display_identity_enumerate", thread_cpu=True):
        while pending:
            batch = [pending.pop() for _ in range(min(500, len(pending)))]
            queried.update(batch)
            rows = one_step_rows(conn,
                _DISPLAY_IDENTITY_INDEX_SQL + f" AND display_identity IN ({_placeholders(batch)})",
                (session_id, *batch), ("id", "display_identity", "display_order"))
            add_write_rows("display_identity_rows", len(rows))
            include(rows)
    with write_phase("display_materialize", thread_cpu=True):
        add_write_rows("display_materialized_rows", len(selected))
        return [selected[row_id] for row_id in sorted(selected)], identities
