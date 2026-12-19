"""Content-free timing for a compaction's publication on its worker thread.

Rows reported by sqlite3 rowcount exclude triggers/FTS and include rolled-back attempts. These totals
complement the transcript writer's individual phase timings.
"""

import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar

# Main's state-layer name: this code logged as a ``hermes_state_*`` module there.
logger = logging.getLogger("hermes_state")

_metrics: ContextVar[dict | None] = ContextVar("compaction_publication_metrics", default=None)


class _PublicationCursor(sqlite3.Cursor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.completed_rows = 0
        self.closed = False

    def _complete(self):
        self.completed_rows = self.written_rows()

    def execute(self, *args, **kwargs):
        self._complete()
        return super().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        self._complete()
        return super().executemany(*args, **kwargs)

    def close(self):
        self._complete()
        self.closed = True
        return super().close()

    def written_rows(self):
        # RETURNING's rowcount settles after fetching. Read it at the next
        # execution or transaction settlement, without another SQL statement.
        return self.completed_rows + (0 if self.closed else max(0, self.rowcount))


class PublicationConnection(sqlite3.Connection):
    """Count direct statement rows only while compaction telemetry is active.

    Preserve connection identity, which display-fold freshness tokens require.
    Ordinary writes delegate to sqlite3's shortcuts and allocate no counters.
    """

    publication_cursors = None

    def cursor(self, *args, **kwargs):
        if self.publication_cursors is None:
            return super().cursor(*args, **kwargs)
        if args or kwargs:
            raise TypeError("publication row counting requires the default cursor factory")
        cursor = super().cursor(factory=_PublicationCursor)
        self.publication_cursors.append(cursor)
        return cursor

    def execute(self, *args, **kwargs):
        if self.publication_cursors is None:
            return super().execute(*args, **kwargs)
        return self.cursor().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        if self.publication_cursors is None:
            return super().executemany(*args, **kwargs)
        return self.cursor().executemany(*args, **kwargs)


def publication_is_active():
    return _metrics.get() is not None


class LocalStateLockTimeout(sqlite3.OperationalError):
    """The local connection mutex, not another process's SQLite writer, timed out."""


@contextmanager
def publication_metrics(patience_s: float):
    metrics = {"publish_wait_ms": 0.0, "publish_hold_ms": 0.0, "publish_rows_written": 0,
               "publish_attempts": 0, "patience_s": patience_s}
    token = _metrics.set(metrics)
    try:
        yield metrics
    finally:
        _metrics.reset(token)


def record_publication_write(*, wait_s=0.0, hold_s=0.0, rows_written=0):
    metrics = _metrics.get()
    if metrics is not None:
        metrics["publish_wait_ms"] += wait_s * 1000
        metrics["publish_hold_ms"] += hold_s * 1000
        metrics["publish_rows_written"] += rows_written


@contextmanager
def state_lock(lock, *, db_path, deadline: float | None = None, db=None, site=None, patience_s: float | None = None,
               strict: bool = False):
    """Bound compaction publication and retention prune admission, including degraded reads.

    A strict absolute deadline never falls back to an unbounded mutex wait. Never
    interrupt an acquired transaction. Under a prune budget, acquisition also
    observes the prune budget.
    """
    from persistence.sqlite.admin.prune_budget import current_budget
    if budget := current_budget():
        from persistence.sqlite.admin.prune_pacing import PrunePacer

        def check_wait():
            budget.check()
            if strict and deadline is not None and time.monotonic() >= deadline:
                from persistence.sqlite._state.write import WriterMutexTimeout
                raise WriterMutexTimeout("database is locked (in-process state.db writer mutex exceeded write patience)")

        pacer = PrunePacer(max_size=1)
        while not lock.acquire(blocking=False):
            check_wait()
            pacer.pause(0)
        try:
            check_wait()
            yield
        finally:
            lock.release()
        return
    metrics = _metrics.get()
    if metrics is None:
        # Ordinary writes use their patience budget for the local mutex too. Preserve the
        # historical unbounded wait for an explicitly expired budget (used by callers/tests
        # that reserve patience for SQLite's cross-process retry loop).
        if deadline is not None and (strict or (patience_s is not None and patience_s > 0 and deadline > time.monotonic())):
            from persistence.sqlite._state.write import writer_mutex_until
            with writer_mutex_until(lock, deadline, db=db, site=site, strict=strict):
                yield
        else:
            waited_from = time.monotonic()
            with lock:
                from agent.turn_timing import add_wait
                add_wait("state_mutex", time.monotonic() - waited_from)
                yield
        return
    started = time.monotonic()
    publication_deadline = started + metrics["patience_s"]
    deadline = publication_deadline if deadline is None else min(deadline, publication_deadline)
    patience_s = max(0.0, deadline - started)
    snapshot = getattr(lock, "owner_snapshot", None)
    acquisitions_before = snapshot()[0] if snapshot is not None else None
    acquired = not (strict and deadline <= started) and lock.acquire(timeout=patience_s)
    if acquired and strict and time.monotonic() >= deadline:
        lock.release()
        acquired = False
    record_publication_write(wait_s=time.monotonic() - started)
    if not acquired:
        from persistence.sqlite._state.lockowners import log_write_lock_holders
        _log_mutex_owner(snapshot, acquisitions_before, patience_s)
        log_write_lock_holders(db_path, patience_s)
        raise LocalStateLockTimeout("database is locked (local SessionDB connection mutex patience exhausted)")
    try:
        yield
    finally:
        lock.release()


def _log_mutex_owner(snapshot, acquisitions_before, patience_s):
    count, owner = snapshot() if snapshot is not None else (None, None)
    acquisitions = count - acquisitions_before if count is not None else "unknown"
    if owner is None:
        detail = "owner=unavailable (uninstrumented mutex or acquire/release handoff)"
    else:
        held_s = max(0.0, time.monotonic() - owner.acquired_at)
        sites = " <- ".join(f"{os.path.basename(code.co_filename)}:{line} ({code.co_name})"
                            for code, line in owner.callsite)
        detail = (f"owner_thread={owner.thread_name!r} owner_ident={owner.thread_ident} "
                  f"held_for_s={held_s:.3f} owner_callsite={sites}")
    logger.warning("state.db local connection mutex unavailable for %.3fs: %s "
                   "acquisitions_during_wait=%s", patience_s, detail, acquisitions)


@contextmanager
def measure_write():
    """Separate transaction time from all admission/retry/maintenance waiting."""
    metrics = _metrics.get()
    if metrics is None:
        yield
        return
    started = time.monotonic()
    wait_before, hold_before = metrics["publish_wait_ms"], metrics["publish_hold_ms"]
    try:
        yield
    finally:
        outside_ms = (time.monotonic() - started) * 1000 - (metrics["publish_hold_ms"] - hold_before)
        metrics["publish_wait_ms"] = wait_before + max(0.0, outside_ms)


def record_publication_attempt():
    metrics = _metrics.get()
    if metrics is not None:
        metrics["publish_attempts"] += 1


def raise_if_nonretryable_contention(exc, *, replay_safe: bool = True):
    """Expired patience and lost holders are terminal, not a live foreign writer."""
    from persistence.sqlite._state.errors import CompressionLeaseLostError
    if not replay_safe or isinstance(exc, (LocalStateLockTimeout, CompressionLeaseLostError)):
        raise exc
