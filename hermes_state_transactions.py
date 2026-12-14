"""Transaction settlement and bounded slow-write diagnostics for SessionDB."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from functools import wraps
from types import ModuleType
from typing import Any, Callable, TypeVar

from agent.message_metadata import CANONICAL_ROW, DB_ROW_SNAPSHOT
from hermes_state_write_metrics import WriteMetrics, current_write_metrics, gc_pause_total
from hermes_state_publication import publication_is_active, record_publication_write
from hermes_state_write_stalls import WriteObservation, current_observation, observe_safely


# GC time inside one hold is named in the slow-write line only when it could matter.
GC_NOTE_S = 0.05
T = TypeVar("T")
_ROW_STATE_KEYS = ("_row_id", DB_ROW_SNAPSHOT, "timestamp")


def execute_prune_write(db, fn, patience_s, **kwargs):
    from hermes_state_prune_budget import run_prune_write
    return run_prune_write(lambda: db._execute_write_marked(fn, patience_s, **kwargs),
                           label=getattr(fn, "__qualname__", "maintenance"), skip_result=kwargs.get("skip_result"))


def execute_transcript_write(
    db: Any, fn: Callable[[sqlite3.Connection], T], messages: list[dict[str, Any]], *,
    session_id: str, patience_s: float | None = None, session_ids: Any = (),
    skip_result: Any = None,
) -> T:
    """Restore caller row markers before each attempt and on final failure.

    A rolled-back insert's id can be reused by SQLite. Leaving its stamp on a caller's
    message would make a later flush adopt another writer's row and drop this message.
    Preserve the real callback name through the retry wrapper for lock attribution.
    """
    absent = object()
    pre_state = [tuple(msg.get(key, absent) for key in _ROW_STATE_KEYS) for msg in messages]

    def restore() -> None:
        for msg, state in zip(messages, pre_state):
            msg.pop(CANONICAL_ROW, None)
            for key, value in zip(_ROW_STATE_KEYS, state):
                if value is absent:
                    msg.pop(key, None)
                else:
                    msg[key] = value

    @wraps(fn)
    def attempt(conn):
        restore()
        return fn(conn)

    try:
        return db._execute_write(attempt, patience_s=patience_s,
            session_id=session_id, input_rows=len(messages),
            session_ids=session_ids, skip_result=skip_result)
    except BaseException:
        restore()
        raise


def finish_write_maintenance(db: Any, *, bounded: bool) -> None:
    """Count committed writes without admitting checkpoint/FTS work during retention."""
    db._write_count += 1
    if bounded:
        return
    if db._write_count % db._CHECKPOINT_EVERY_N_WRITES == 0:
        db._try_wal_checkpoint()
    if db._write_count % db._FTS_MERGE_EVERY_N_WRITES == 0:
        db._try_incremental_merge_fts()


def finish_prune_maintenance(db: Any) -> None:
    """Pay the deferred FTS cadence once, while the pass still has time."""
    from hermes_state_prune_budget import PruneBudgetExpired, current_budget
    budget = current_budget()
    try:
        budget.check()
    except PruneBudgetExpired:
        return
    db._try_incremental_merge_fts()


@contextmanager
def stamped_admission(stamps: dict[str, float], admission, clock=time, *, prepare=None):
    """Record mutex acquisition and privacy admission; freeze any cohort before entering."""
    stamps["mutex"] = clock.monotonic()
    admit_members = prepare() if prepare is not None else None
    with admission as admitted:
        if admitted and admit_members is not None:
            admit_members()
        stamps["admitted"] = clock.monotonic()
        yield admitted


def settle_write_transaction(
    conn: sqlite3.Connection, fn: Callable[[sqlite3.Connection], T], *, clock: ModuleType,
    logger: logging.Logger, warn_s: float, acquire_s: float,
    session_id: str | None, input_rows: int | None, stages: str = "",
) -> T:
    """Run the callback and settle an already acquired transaction, preserving its exception.

    Acquisition covers this attempt's process writer guard, generation check and BEGIN.
    Either acquisition or transaction hold time can trigger the warning. No payload or SQL is logged.
    """
    from persistence.sqlite._state.write import note_writer_pressure
    observation = current_observation.get()
    if isinstance(observation, WriteObservation):
        observation.acquire_s = acquire_s
    note_writer_pressure(acquire_s)
    started = clock.monotonic()
    cursors = [] if publication_is_active() else None
    if cursors is not None:
        conn.publication_cursors = cursors
    cpu_started = clock.thread_time()
    callback_s = callback_cpu_s = commit_s = commit_cpu_s = rollback_s = 0.0
    outcome = "rollback_failed"
    metrics = WriteMetrics()
    metrics_token = current_write_metrics.set(metrics)
    gc_started = gc_pause_total()
    try:
        observe_safely(observation.phase, "callback")
        try:
            from hermes_state_prune_budget import check_prune_transaction
            result = fn(conn)
            check_prune_transaction(clock.monotonic() - started)
        finally:
            callback_s = clock.monotonic() - started
            callback_cpu_s = clock.thread_time() - cpu_started
            metrics.add_time("callback_total", callback_s)
            observe_safely(observation.end)
        observe_safely(observation.phase, "commit")
        commit_started = clock.monotonic()
        commit_cpu_started = clock.thread_time()
        try:
            conn.commit()
        finally:
            commit_s = clock.monotonic() - commit_started
            commit_cpu_s = clock.thread_time() - commit_cpu_started
            observe_safely(observation.end)
            metrics.add_time("commit", commit_s)
        outcome = "committed"
        return result
    except BaseException:
        rollback_started = clock.monotonic()
        try:
            conn.rollback()
            outcome = "rolled_back"
        # health: allow BLE001 -- Preserve the original write error; rollback error text may contain payloads, so log only its bounded type.
        except Exception as rollback_error:
            logger.warning("state.db rollback failed: error_type=%s pid=%d",
                type(rollback_error).__name__[:80], os.getpid())
        finally:
            rollback_s = clock.monotonic() - rollback_started
            metrics.add_time("rollback", rollback_s)
        raise
    finally:
        current_write_metrics.reset(metrics_token)
        held_s = clock.monotonic() - started
        if (gc_s := gc_pause_total() - gc_started) >= GC_NOTE_S:
            metrics.add_time("gc_pause", gc_s)
        if cursors is not None:
            conn.publication_cursors = None
        # Prefer the attempt-local logical row ledger, which excludes trigger and FTS
        # work. Legacy publication callbacks that do not report logical rows still
        # use their direct cursor rowcounts, preserving the retry accounting contract.
        logical_rows = sum(metrics.rows.values())
        cursor_rows = sum(cursor.written_rows() for cursor in cursors or ())
        record_publication_write(hold_s=held_s, rows_written=logical_rows or cursor_rows)
        if held_s >= warn_s or acquire_s >= warn_s:
            name = getattr(fn, "__qualname__", type(fn).__qualname__)[:160]
            observe_safely(observation.warn, logger,
                "state.db write transaction held the write lock for %.1fs: callback=%s pid=%d "
                "session=%r input_rows=%s acquire_s=%.3f callback_s=%.3f callback_cpu_s=%.3f "
                "commit_s=%.3f commit_cpu_s=%.3f native_tid=%d operation=%s rollback_s=%.3f outcome=%s stages[%s] %s",
                (held_s, name, os.getpid(), session_id[:128] if session_id is not None else None,
                 input_rows, acquire_s, callback_s, callback_cpu_s, commit_s, commit_cpu_s,
                 threading.get_native_id(), observation.operation, rollback_s, outcome, stages, metrics.format()))
