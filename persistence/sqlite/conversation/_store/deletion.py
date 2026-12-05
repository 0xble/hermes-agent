"""Resumable transcript reclamation behind the durable retirement fence.

A delete or prune commits the visibility boundary first: the session's retirement marker
(``retirement.RETIRED_PREFIX``) gains a ``cleanup`` object in the same transaction as the guard and
snapshot checks (:func:`stage_delete`). From then on every read treats the session as gone
(:func:`visible_session_sql`), and :func:`finish_pending_deletes` reclaims its messages in bounded
pages, each its own short write that keeps the FTS delete triggers enabled and releases the writer
between pages. An interrupted reclaim leaves the marker, and the next delete or prune resumes it.
No schema migration, second transcript copy or independent deletion identity is needed.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

from persistence.sqlite._state.keys import prefix_range
from persistence.sqlite.conversation._store.sql_common import _id_chunks, _placeholders

# caplog tests pin the "hermes_state" logger name.
logger = logging.getLogger("hermes_state")

# A page bounds trigger work by rows AND serialized input. An oversized message must make progress
# alone. A retention pass interrupts SQLite VM work (including one trigger) at its writer budget;
# SQLite cannot preempt an OS fsync.
DELETE_ROWS = 64
DELETE_BYTES = 256 * 1024
RETENTION_DELETE_ROWS = 16
RETENTION_DELETE_BYTES = 64 * 1024
DELETE_SECONDS = 0.1


def visible_session_sql(session_id):
    """SQL true unless *session_id* (an SQL expression) is retired with its paged reclaim still pending
    (its marker carries a ``cleanup`` object). Once the reclaim completes the marker stays as the deletion
    fence for creates and admissions, but no longer hides a row: one recreated beside it reads normally."""
    from persistence.sqlite.conversation._store.retirement import PENDING_RECLAIM_SQL
    return f"NOT EXISTS ({PENDING_RECLAIM_SQL.format(session_id=session_id)})"


def _cleanup(sessions_dir=None, media_root=None):
    return json.dumps({"sessions_dir": str(sessions_dir) if sessions_dir is not None else None,
                       "media_root": media_root})


def stage_delete(conn, session_ids, sessions_dir=None):
    """Called after retirement, in the SAME transaction as guard/snapshot checks.

    Orphans the sessions' remaining children and extends each retirement marker with the unfinished
    physical work. The marker stays until cleanup is complete, including across the sweep retry horizon.
    """
    from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
    for chunk in _id_chunks(list(session_ids)):
        conn.execute("UPDATE sessions SET parent_session_id=NULL, runtime_revision=runtime_revision+1 "
                     f"WHERE parent_session_id IN ({_placeholders(chunk)})", chunk)
    for sid in session_ids:
        conn.execute("UPDATE state_meta SET value=json_set(value, '$.cleanup', json(?)) WHERE key=?",
                     (_cleanup(sessions_dir), RETIRED_PREFIX + sid))


def _page_ids(holder, sid, max_rows=None):
    """``(ids, bytes)`` of the next page, enumerated on a reader outside the writer lock. Retired
    transcripts reject appends, so another cleaner can only remove these candidates."""
    from persistence.sqlite.admin.prune_budget import current_budget
    from persistence.sqlite.conversation._store.messages_sql import _MESSAGE_WRITE_COLUMNS
    bounded = current_budget() is not None
    if max_rows is None:
        max_rows = RETENTION_DELETE_ROWS if bounded else DELETE_ROWS
    max_bytes = RETENTION_DELETE_BYTES if bounded else DELETE_BYTES
    lengths = " + ".join(f"COALESCE(length(CAST({column} AS BLOB)),0)" for column in _MESSAGE_WRITE_COLUMNS)
    rows = holder._read_all(
        f"SELECT id, {lengths} FROM messages WHERE session_id=? ORDER BY id LIMIT ?", (sid, max_rows))
    selected, size = [], 0
    for row_id, row_size in rows:
        row_size = row_size or 0
        if selected and size + row_size > max_bytes:
            break
        selected.append(row_id)
        size += row_size
    return selected, size


def _delete_page(conn, sid, selected, key, marker):
    """Delete one page; True while rows remain, False once the session row went, None when the marker
    this cleaner read is gone (another cleaner finished it)."""
    from persistence.sqlite.admin.prune_budget import current_budget
    from persistence.sqlite.conversation._store.media import retire_spillover
    # A delayed cleaner must not touch a later incarnation after another cleaner
    # completed this marker and its sweep fence eventually expired.
    if conn.execute("SELECT 1 FROM state_meta WHERE key=? AND value=?", (key, marker)).fetchone() is None:
        return None
    if not selected:
        if conn.execute("SELECT 1 FROM messages WHERE session_id=? LIMIT 1", (sid,)).fetchone():
            return True
        conn.execute("UPDATE sessions SET parent_session_id=NULL, runtime_revision=runtime_revision+1 "
                     "WHERE parent_session_id=?", (sid,))
        conn.execute("DELETE FROM sessions WHERE id=?", (sid,))
        return False
    started = time.monotonic()
    # Small SQL steps let the time target shorten a page on a contended host.
    for chunk in _id_chunks(selected, size=1 if current_budget() is not None else 8):
        retire_spillover(conn, [sid], message_ids=chunk)
        conn.execute(f"DELETE FROM messages WHERE session_id=? AND id IN ({_placeholders(chunk)})", (sid, *chunk))
        if time.monotonic() - started >= DELETE_SECONDS:
            break
    return True


def remove_session_files(sessions_dir, session_id):
    """Sweep historical transcript names lazily, checking the pass before each unlink: ``<id>.json`` /
    ``.jsonl``, the legacy ``session_<id>.json`` snapshot and gateway ``request_dump_<id>_*.json``.
    OSError is swallowed so a filesystem hiccup never blocks a store operation."""
    import glob
    from itertools import chain
    from persistence.sqlite.admin.prune_budget import check_prune_budget
    if sessions_dir is None:
        return
    sessions_dir = Path(sessions_dir)
    targets = [sessions_dir / f"{session_id}{suffix}" for suffix in (".json", ".jsonl")]
    targets.append(sessions_dir / f"session_{session_id}.json")
    try:
        # glob.escape: a session id carrying ``[`` / ``?`` / ``*`` is a PATTERN otherwise.
        dumps = sessions_dir.glob(f"request_dump_{glob.escape(session_id)}_*.json")
        for path in chain(targets, dumps):
            check_prune_budget()
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _finish_delete(holder, sid, key, value):
    from persistence.sqlite.admin.prune_budget import (
        PruneBudget, check_prune_budget, current_budget, run_prune_write,
    )
    cleanup = json.loads(value)["cleanup"]
    if cleanup.get("retirement_pending"):
        def retire(conn):
            from persistence.sqlite.conversation._store.retirement import retire_sessions
            if conn.execute("SELECT 1 FROM state_meta WHERE key=? AND value=?", (key, value)).fetchone() is None:
                return False
            retire_sessions(conn, [sid], expiring=[sid] if json.loads(value).get("expires") else [],
                            media_root=cleanup.get("media_root") or "", defer_messages=True)
            # The completed retirement unit's cost does not describe message pages.
            conn.execute("UPDATE state_meta SET value=json_remove(value, '$.cleanup.retirement_pending', "
                         "'$.cleanup.attempts', '$.cleanup.last_expired_at') "
                         "WHERE key=? AND value=?", (key, value))
            return conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()[0]
        updated = run_prune_write(lambda: holder._execute_write(retire), label=sid,
                                  minimum_seconds=lambda: PruneBudget.MIN_UNIT_CEILING_SECONDS,
                                  defer=lambda: _defer_expired_delete(holder, sid, key, value))
        if not updated:
            return
        value = updated
        cleanup = json.loads(value)["cleanup"]
    from persistence.sqlite.admin.prune_pacing import PrunePacer
    bounded = current_budget() is not None
    page_rows = (1 if cleanup.get("attempts") else RETENTION_DELETE_ROWS) if bounded else DELETE_ROWS
    pacer = PrunePacer(max_size=page_rows)
    progress = None
    while True:
        check_prune_budget()
        page = [None, 0]

        def load_page():
            if page[0] is None:
                page[:] = _page_ids(holder, sid, max_rows=pacer.size)
            return page

        def attempt():
            load_page()
            return holder._execute_write(lambda conn: _delete_page(conn, sid, page[0], key, value),
                                         session_id=sid, input_rows=len(page[0]))

        def shrink():
            selected = page[0] or []
            changed = pacer.shrink(len(selected)) if len(selected) > 1 else False
            if changed:
                page[:] = [None, 0]
            return changed

        def seconds():
            selected, size = load_page()
            if len(selected) != 1:
                return 0
            if cleanup.get("attempts"):
                return PruneBudget.MIN_UNIT_CEILING_SECONDS
            return PruneBudget.TRANSACTION_SECONDS * max(1, size / RETENTION_DELETE_BYTES)
        started = time.monotonic()
        progress = run_prune_write(attempt, shrink=shrink, minimum_seconds=seconds, label=sid,
                                   defer=lambda: _defer_expired_delete(holder, sid, key, value))
        if (budget := current_budget()) is not None and sid in budget.deferred_ids:
            return
        if not progress:
            break
        if budget := current_budget():
            budget.pause(min(2.0, max(0.05, time.monotonic() - started)))
        else:
            time.sleep(0.01)
    if progress is None:
        return
    check_prune_budget()
    directory = cleanup.get("sessions_dir")
    remove_session_files(Path(directory) if directory is not None else None, sid)
    holder._execute_write(lambda conn: conn.execute(
        "UPDATE state_meta SET value=json_remove(value, '$.cleanup') WHERE key=? AND value=?", (key, value)))


def _defer_expired_delete(holder, sid, key, value):
    from persistence.sqlite.admin.prune_budget import current_budget
    budget = current_budget()
    # A pass/window deadline still ends the pass. A page cap only defers this marker.
    budget.check()
    budget.deferred_ids.add(sid)
    holder._execute_write(lambda conn: _record_expiry(conn, key, value))
    logger.warning("Session cleanup deferred for %r after writer budget expiry; retirement fence retained", sid)


def _record_expiry(conn, key, value):
    conn.execute(
        "UPDATE state_meta SET value=json_set(value, '$.cleanup.attempts', "
        "COALESCE(json_extract(value, '$.cleanup.attempts'),0)+1, '$.cleanup.last_expired_at', ?) "
        "WHERE key=? AND value=?", (time.time(), key, value))


def defer_retirement(holder, select, sessions_dir, *, media_root, label="deferred retirement"):
    """Fence an eligible minimum group while leaving expensive receipt work resumable.

    Recheck eligibility and guards in the same transaction as the fence. No new
    admission can then race the deferred receipt retirement on the next pass.
    """
    from persistence.sqlite.admin.prune_budget import PruneBudgetExpired, current_budget
    from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX, _mark_retired, prunable_ids
    attempted = []

    def stage(conn):
        ids, derived = prunable_ids(conn, select(conn))
        attempted[:] = ids
        for sid in ids:
            _mark_retired(conn, RETIRED_PREFIX + sid, expires=sid not in derived, own=True)
        stage_delete(conn, ids, sessions_dir)
        for sid in ids:
            key = RETIRED_PREFIX + sid
            conn.execute("UPDATE state_meta SET value=json_set(value, '$.cleanup.retirement_pending', json('true'), "
                         "'$.cleanup.media_root', ?) WHERE key=?", (media_root, key))
            _record_expiry(conn, key, conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()[0])
        return ids

    def record_attempt(conn):
        # The staged selection rolled back. A foreground writer may have pinned,
        # reactivated or guarded a session since, so recheck before fencing.
        eligible = set(select(conn))
        ids, derived = prunable_ids(conn, [sid for sid in attempted if sid in eligible])
        for sid in ids:
            key = RETIRED_PREFIX + sid
            _mark_retired(conn, key, expires=sid not in derived, own=True)
            conn.execute("UPDATE state_meta SET value=json_set(value, '$.cleanup', json(?), "
                         "'$.cleanup.retirement_pending', json('true')) WHERE key=?",
                         (_cleanup(sessions_dir, media_root), key))
            value = conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()[0]
            _record_expiry(conn, key, value)
        return ids

    def described():
        return label() if callable(label) else label

    stage_expired = False
    try:
        ids = holder._execute_write(stage, skip_result=[]) or []
    except PruneBudgetExpired:
        stage_expired = True
        ids = []
    if not ids and attempted:
        ids = holder._execute_write(record_attempt, skip_result=[]) or []
        if ids:
            logger.error("Session cleanup group %r could not complete its retirement stage within the writer "
                         "ceiling; deferred with a durable attempt record", described())
        elif stage_expired:
            logger.warning("Session cleanup group %r could not complete its retirement stage within the writer "
                           "ceiling and is no longer eligible; nothing was fenced", described())
    current_budget().deferred_ids.update(ids)
    return ids


def _delete_unreferenced_prompt_page(conn, limit):
    """Delete at most *limit* system prompts no session references; returns how many."""
    rows = conn.execute(
        "SELECT hash FROM system_prompts WHERE NOT EXISTS ("
        "SELECT 1 FROM sessions WHERE sessions.system_prompt_hash = system_prompts.hash) AND NOT EXISTS ("
        "SELECT 1 FROM sessions WHERE sessions.tool_names = system_prompts.hash) LIMIT ?", (int(limit),)).fetchall()
    hashes = [row[0] for row in rows]
    if hashes:
        conn.execute(f"DELETE FROM system_prompts WHERE hash IN ({_placeholders(hashes)})", hashes)
    return len(hashes)


def delete_unreferenced_prompts_paged(holder):
    """Reclaim unreferenced system prompts in 100-row writes."""
    while holder._execute_write(lambda conn: _delete_unreferenced_prompt_page(conn, 100), skip_result=0) == 100:
        time.sleep(0.01)


def finish_pending_deletes(holder, *, required_ids=()):
    """Finish committed deletes on the next explicit delete/prune, never at read time.

    Each step is idempotent under whole-callback retry or concurrent cleaners.
    A blocked older marker remains fenced and logged without wedging unrelated
    deletes. Errors for the caller's required ids still propagate after the pass.
    """
    from persistence.sqlite.admin.prune_budget import check_prune_budget, current_budget
    from persistence.sqlite.conversation._store.retirement import RETIRED_PREFIX
    check_prune_budget()
    required = set(required_ids)
    first_error = None
    rows = holder._read_all(
        "SELECT key,value FROM state_meta WHERE key>=? AND key<? "
        "AND json_valid(value) AND json_type(value, '$.cleanup')='object' "
        "ORDER BY json_extract(value, '$.cleanup.last_expired_at') IS NULL, "
        "json_extract(value, '$.cleanup.last_expired_at'), key",
        prefix_range(RETIRED_PREFIX))
    for key, value in rows:
        sid = key[len(RETIRED_PREFIX):]
        if (budget := current_budget()) is not None and sid in budget.deferred_ids:
            continue
        try:
            _finish_delete(holder, sid, key, value)
        except sqlite3.IntegrityError as exc:
            # Keep the guard and durable cleanup marker. A legacy late writer or
            # one row's failing trigger must not block every later delete/prune.
            logger.warning("Session cleanup deferred for %r; retirement fence retained", sid, exc_info=True)
            if sid in required and first_error is None:
                first_error = exc
    if rows:
        delete_unreferenced_prompts_paged(holder)
    if first_error is not None:
        raise first_error
