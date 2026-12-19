"""Budgeted, owner-only retention of inactive compaction history (not session pruning), on one store's holder.

``SQLiteStoreAdmin.run_compacted_history_retention`` runs it on the registry's writer for the admin handle's file.
The gateway's scheduled state.db pass is the only caller (``gateway/state_db_maintenance.py``)."""
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import re
import shutil
import time

from ..conversation._store.media import retire_spillover
from ..conversation._store.sessions import _LINEAGE_CTE_SQL
from .prune_budget import PruneBudget, PruneBudgetExpired, prune_budget, prune_sql, run_prune_write
from .prune_pacing import PruneInProgressError, PrunePacer, prune_pass

logger = logging.getLogger("hermes_state")
_PROGRESS = "sessions.compacted_history_retention.v1"
_AGE_S = 14 * 86400
_INTERVAL_S = 7 * 86400
_SLICE_S = 20
_MIN_FREE_BYTES = 40 * 1024**3
# Distinct outcomes for a batch that wrote nothing: a refused (private or revoked)
# session is skipped whole, and a single row over the writer ceiling is stepped past.
_REFUSED = object()
_TOO_SLOW = object()
_PINNED = object()
# A pin covers the whole conversation, and a store can hold a pinned segment beside unpinned
# ones (stores pinned before pins followed compression, imports). Walk the bound session's
# lineage both ways over the parent index; CROSS JOIN keeps the lineage the outer loop so the
# check stays a few primary-key probes under the write lock.
_LINEAGE_PINNED_SQL = (_LINEAGE_CTE_SQL + " SELECT EXISTS (SELECT 1 FROM lineage l CROSS JOIN sessions s"
                       " ON s.id = l.id WHERE COALESCE(s.pinned, 0) = 1)")
# Unary + keeps the recheck on the bound rowids instead of a session index range.
_ELIGIBLE_SQL = ("SELECT id FROM messages WHERE id IN ({markers}) AND +session_id=? "
                 "AND +timestamp<? AND +active=0 AND +compacted=1 "
                 "AND NOT EXISTS (SELECT 1 FROM compression_locks WHERE session_id=? AND expires_at>?)")


def _remote_db_verified(receipt: dict) -> bool:
    db = receipt["state_db"]
    verified = receipt["remote_verification"]
    snapshot = receipt["snapshot_id"]
    if verified.get("mode") == "full_restore_sha256":
        # The backup producer verifies the exact Restic snapshot and hashes all
        # restored files. Only sampled readbacks duplicate the ID and file sizes.
        root = Path(receipt["snapshot_root"])
        return (verified["status"] == "verified"
                and receipt["source"] == "hermes" and receipt["snapshot_tags"] == ["source:hermes"]
                and isinstance(receipt["repository"], str) and bool(receipt["repository"].strip())
                and root.is_absolute() and ".." not in root.parts and root.name == "current"
                and re.fullmatch(r"[0-9a-f]{64}", snapshot) is not None
                and verified.get("snapshot_id", snapshot) == snapshot
                and verified["sha256"]["state.db"] == db["sha256"])
    remote_db = verified["files"]["state.db"]
    return (bool(snapshot) and verified["snapshot_id"] == snapshot and remote_db["bytes"] == db["bytes"]
            and ((verified.get("status") == "sampled" and remote_db.get("mode") == "sampled_byte_ranges"
                  and bool(remote_db.get("ranges"))) or verified.get("full_restore_verified") is True))


def _backup_verified(path: Path, store_id: str | None) -> bool:
    """Accept the daily backup's current (or last known good) verified receipt, only when its
    snapshot carries this store's ``store_instance_id``: a receipt for another profile's
    database never authorizes deleting rows from this one."""
    try:
        with path.open(encoding="utf-8") as handle:
            receipt = json.loads(handle.read(65536))
        if receipt["status"] != "ok":
            receipt = receipt["last_verified_success"]
        db = receipt["state_db"]
        completed = datetime.fromisoformat(receipt["completed_at"])
        captured = datetime.fromisoformat(db["snapshot_at"])
        now = datetime.now(UTC)
        return (receipt["status"] == "ok"
                and now - timedelta(hours=30) <= captured <= completed <= now
                and bool(store_id) and db["store_instance_id"] == store_id
                and db["file"] == "state.db" and db["quick_check"] == "ok"
                and re.fullmatch(r"[a-fA-F0-9]{64}", db["sha256"]) is not None
                and type(db["bytes"]) is int and db["bytes"] > 0
                and _remote_db_verified(receipt))
    except (OSError, AttributeError, KeyError, TypeError, ValueError):
        return False


@contextmanager
def _reader(db):
    # Under pool pressure, defer rather than falling back to the foreground writer mutex.
    with db._read_ctx(pooled_only=True, reopen=False) as conn:
        if conn is None:
            raise PruneBudgetExpired("compacted history retention has no available read connection")
        with prune_sql(conn):
            yield conn


def _pages(db):
    with _reader(db) as conn:
        return tuple(conn.execute(f"PRAGMA {name}").fetchone()[0]
                     for name in ("page_count", "freelist_count"))


def _store_id(db):
    with _reader(db) as conn:
        row = conn.execute("SELECT value FROM state_meta WHERE key='store_instance_id'").fetchone()
        return row[0] if row is not None else None


def _save(db, conn, session_id, after, *, finished=False):
    progress = {"session_id": session_id, "after": after, "finished_at": time.time() if finished else 0}
    db.set_meta(_PROGRESS, json.dumps(progress), cursor=conn)
    return True


def _next_session(db, previous):
    with _reader(db) as conn:
        row = conn.execute("SELECT id FROM sessions WHERE id > ? ORDER BY id LIMIT 1", (previous,)).fetchone()
        return row[0] if row is not None else None


def _candidates(db, sid, cutoff, after, limit):
    # Read just the covering index; include non-compacted inactive rows in the page
    # limit so a sparse match cannot grow a normally bounded read into a large scan.
    suffix = " AND (timestamp,id) > (?,?)" if after is not None else ""
    with _reader(db) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT timestamp,id FROM messages INDEXED BY idx_messages_session_active "
            "WHERE session_id=? AND active=0 AND timestamp<?" + suffix +
            " ORDER BY timestamp,id LIMIT ?", (sid, cutoff, *(after or ()), limit))]


def _trim(db, sid, cutoff, rows, pacer):
    def delete_compacted_history(conn):
        batch = rows[:pacer.size]
        ids = tuple(row[1] for row in batch)
        markers = ",".join("?" for _ in ids)
        # Snapshot reads pick candidate ids only. Recheck eligibility inside the same
        # owned transaction as the DELETE, the normal triggers and cursor advancement.
        if conn.execute(_LINEAGE_PINNED_SQL, (sid, sid)).fetchone()[0]:
            _save(db, conn, sid, None)
            return _PINNED
        eligible = [row[0] for row in conn.execute(
            _ELIGIBLE_SQL.format(markers=markers), (*ids, sid, cutoff, sid, time.time()))]
        if eligible:
            retire_spillover(conn, [sid], message_ids=eligible)
            bound = ",".join("?" for _ in eligible)
            deleted = conn.execute(f"DELETE FROM messages WHERE id IN ({bound})", eligible).rowcount
        else:
            deleted = 0
        _save(db, conn, sid, batch[-1])
        return deleted, batch[-1]

    return run_prune_write(
        lambda: db._execute_write(delete_compacted_history, skip_result=_REFUSED,
                                  input_rows=min(len(rows), pacer.size)),
        shrink=lambda: pacer.shrink(len(rows)), defer=lambda: _TOO_SLOW, label="compacted history batch")


def _step_past(db, sid, row):
    # Commit only the cursor so one row that cannot be deleted within the writer
    # ceiling never pins the sweep. The next weekly sweep retries it.
    return run_prune_write(lambda: db._execute_write(lambda conn: _save(db, conn, sid, row)),
                           label="compacted history skip")


def _handle_batch_result(db, sid, rows, result):
    if result is None:
        return "deferred", None, 0
    if result is _PINNED:
        return "continue", None, 0
    if result is _REFUSED:
        logger.info("Compacted history retention skipped a session it may not write")
        return "continue", None, 0
    if result is _TOO_SLOW:
        logger.warning("Compacted history retention stepped past a row over the writer ceiling")
        return ("deferred", None, 0) if _step_past(db, sid, rows[0]) is None else ("next", rows[0], 0)
    count, after = result
    return "next", after, count


def run_compacted_history_retention(db, receipt: Path) -> None:
    """Advance one scheduled sweep in short slices, resuming from committed progress."""
    before = None
    deleted = 0
    outcome = "failed"
    pacer = PrunePacer(max_size=16)
    try:
        with prune_pass(db.db_path):
            budget = PruneBudget(within_window=True, max_seconds=_SLICE_S, db_path=db.db_path)
            budget.MIN_UNIT_CEILING_SECONDS = pacer.TARGET_S
            with prune_budget(budget):
                with _reader(db) as conn:
                    row = conn.execute("SELECT value FROM state_meta WHERE key=?", (_PROGRESS,)).fetchone()
                progress = json.loads(row[0]) if row is not None else {}
                now = time.time()
                if now - progress.get("finished_at", 0) < _INTERVAL_S:
                    return
                if not _backup_verified(receipt, _store_id(db)):
                    logger.debug("Compacted history retention skipped: no fresh verified backup")
                    return
                if shutil.disk_usage(Path(db.db_path).parent).free < _MIN_FREE_BYTES:
                    logger.warning("Compacted history retention skipped: insufficient disk headroom")
                    return
                before = _pages(db)
                cutoff = now - _AGE_S
                sid, after = progress.get("session_id", ""), progress.get("after")
                empty = 0
                while True:
                    budget.check()
                    if after is None:
                        sid = _next_session(db, sid)
                        if sid is None:
                            done = run_prune_write(
                                lambda: db._execute_write(lambda conn: _save(db, conn, "", None, finished=True)),
                                label="compacted history completion")
                            outcome = "complete" if done else "deferred"
                            break
                    rows = _candidates(db, sid, cutoff, after, pacer.size)
                    if rows:
                        started = time.monotonic()
                        status, after_result, count = _handle_batch_result(
                            db, sid, rows, _trim(db, sid, cutoff, rows, pacer))
                        if status == "deferred":
                            outcome = status
                            break
                        if status == "continue":
                            after = None
                            continue
                        after = after_result
                        deleted += count
                        empty = 0
                        pacer.pause(time.monotonic() - started)
                    else:
                        after = None
                        empty += 1
                        if empty % 64 == 0:
                            started = time.monotonic()
                            run_prune_write(lambda: db._execute_write(lambda conn: _save(db, conn, sid, None)),
                                            label="compacted history scan progress")
                            pacer.pause(time.monotonic() - started)
    except PruneBudgetExpired:
        outcome = "partial"
    except PruneInProgressError:
        return
    finally:
        if before is not None:
            try:
                with prune_budget(PruneBudget(max_seconds=1, db_path=db.db_path)):
                    after_pages = _pages(db)
            except PruneBudgetExpired:
                after_pages = (None, None)
            logger.info("Compacted history retention: outcome=%s rows_deleted=%d "
                        "page_count=%s->%s freelist_count=%s->%s", outcome, deleted,
                        before[0], after_pages[0], before[1], after_pages[1])
