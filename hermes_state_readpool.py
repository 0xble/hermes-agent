"""Read-connection budgeting for SessionDB's WAL read path: per-file and
process-wide permit ceilings plus a descriptor-headroom gate, so N handles on
one state.db cannot walk the process into EMFILE. Idle pooled connections keep
their permit and are reclaimable across peers on the same path."""

import errno
import logging
import os
import queue
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

if TYPE_CHECKING:  # pragma: no cover
    from hermes_state import SessionDB

# caplog tests pin the "hermes_state" logger name.
logger = logging.getLogger("hermes_state")

# Ceiling on read-only connections ALIVE at once against one database FILE (idle
# pooled + checked out, over every SessionDB on that file). One constant for both
# the pool maxsize and the permit count: a LifoQueue only caps how many are
# *returned*, and EMFILE is a peak-instant condition, so a connection holds a
# permit for its whole lifetime; once permits are gone reads degrade to the
# locked writer connection — slower, but not a wedge the supervisor can't see.
# Transient SQLITE_IOERR retry budget for READ-ONLY opens (#100436). A WAL database being actively written
# (checkpoint, WAL reset/truncate, frame flush) can surface "disk I/O error" to a concurrent ``mode=ro``
# reader in a millisecond-wide transition window: the read-only connection cannot perform the WAL recovery a
# read through a stale or mid-update -shm file needs, because recovery requires writing the -shm index,
# which mode=ro refuses. The window closes on its own (the writer finishes the transition), so a bounded
# number of short retries makes the open succeed instead of 500-ing the whole /api/sessions poll (or any
# other read-only opener). Deliberately NOT attempted on writable opens: a writer owns the transition, so an
# IOERR there means a real storage/fd problem.
_READ_POOL_MAX = 8

# Bounded wait for an in-flight pooled reader to return a connection before degrading to the
# locked writer connection: short enough not to wedge under stalled readers, long enough that a
# burst of short reads gets a real WAL reader instead of queueing writers behind the mutex.
_READ_POOL_WAIT_S = 0.5

# Ceiling ALIVE in this PROCESS across every state.db (a multiplexed gateway
# opens one per profile); three profiles' worth, then readers degrade likewise.
# _READ_POOL_MAX bounds one file. A multiplexed gateway serves N profiles from one process and each profile
# has its OWN state.db, so a per-file ceiling still lets the descriptor cost grow with the profile count —
# the same shape as the per-instance bug, one level out (#98573). Past it, readers on the (N+1)th file
# degrade to their writer connection instead of opening descriptors, which is the same trade _READ_POOL_MAX
# makes and for the same reason: a slow read path is recoverable, a process-wide EMFILE is not.
_READ_POOL_PROCESS_MAX = 24

# Warn past this many SessionDB handles on one file in one process (diagnostic:
# writer connections cannot be rationed the way read connections can).
_HANDLES_PER_PATH_WARN = 4

# Descriptors kept in reserve for everything that is NOT this module (httpx
# sockets, terminal pipes, log files): the EMFILE SQLite pushes over surfaces elsewhere.
# The ceilings above bound Hermes's SQLite descriptors, which is only ever part of the fd table. The #98573
# report is exactly that case: ~20 state.db descriptors were not the whole 256, they were the share that
# pushed httpx and terminal pipes over, and the EMFILE surfaced in tools/terminal_tool.py rather than here.
# So the read pool also yields when the PROCESS is close to its limit, whatever is consuming it.
_FD_HEADROOM_RESERVE = 64

# The fd count is a directory listing; cache it briefly so a read burst isn't a
# syscall per query (staleness lets through at most the ceiling's worth of opens).
_FD_USAGE_CACHE_SECONDS = 0.25

_process_read_permits = threading.BoundedSemaphore(_READ_POOL_PROCESS_MAX)


class ReadConnection(sqlite3.Connection):
    """Read-only WAL connection that remembers the cursors it hands out.

    A cursor that was fetched from but neither exhausted nor closed keeps its statement open, and an
    open statement pins a WAL read mark: the checkpoint cannot pass it, so the WAL grows without bound
    while the connection idles in the pool. Autocommit hides this (``in_transaction`` is False and
    ``rollback()`` does not release it). Only ``Cursor.close()`` or ``Connection.close()`` does, so
    the pool closes every cursor still open when a reader goes back to idle.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._open_cursors: "weakref.WeakSet[sqlite3.Cursor]" = weakref.WeakSet()

    def cursor(self, *args, **kwargs):
        cursor = super().cursor(*args, **kwargs)
        self._open_cursors.add(cursor)
        return cursor

    def execute(self, *args, **kwargs):
        # Connection.execute() builds its cursor in C and bypasses cursor(), so route it through here.
        return self.cursor().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self.cursor().executemany(*args, **kwargs)

    def executescript(self, *args, **kwargs):
        return self.cursor().executescript(*args, **kwargs)

    def finish_statements(self) -> int:
        """Close every cursor still open on this connection; returns how many were."""
        closed = 0
        for cursor in list(self._open_cursors):
            try:
                cursor.close()
            except sqlite3.Error:
                logger.debug("closing a leaked read cursor failed", exc_info=True)
            else:
                closed += 1
        self._open_cursors.clear()
        return closed


def finish_statements(conn) -> None:
    """Release any WAL read mark a returned reader still pins; no-op for other connection types."""
    finish = getattr(conn, "finish_statements", None)
    if finish is not None:
        finish()

# Process-wide generation counter and Condition for overflow readers, bumped whenever any handle on
# any path returns a pooled connection or releases a permit. A reader captures the generation before
# its last non-blocking attempt, so a slot returned between that attempt and the wait is never lost.
_slot_cond = threading.Condition()
_slot_generation = 0


def slot_generation() -> int:
    with _slot_cond:
        return _slot_generation


def notify_slot_returned() -> None:
    """Wake overflow readers waiting for a pooled connection or a permit."""
    global _slot_generation
    with _slot_cond:
        _slot_generation += 1
        _slot_cond.notify_all()


def wait_for_slot_since(seen_generation: int, timeout_s: float) -> bool:
    """Wait up to *timeout_s* for a slot event newer than *seen_generation*; True if one occurred."""
    with _slot_cond:
        if _slot_generation != seen_generation:
            return True
        if timeout_s <= 0:
            return False
        _slot_cond.wait(timeout=timeout_s)
        return _slot_generation != seen_generation

# Read opens refused for low descriptor headroom — the only visible signal the
# guard fires. Guarded by _read_budgets_lock.
_read_open_denied_fd_headroom = 0

_fd_usage_lock = threading.Lock()
_fd_usage_cache: tuple[float, Optional[int]] = (0.0, None)


def _proc_fd_targets(pid: int) -> Iterator[tuple[str, str]]:
    """Yield ``(readlink target, fd path)`` for every entry in /proc/<pid>/fd (unreadable
    links skipped). Raises OSError when the fd directory itself cannot be listed."""
    fd_dir = f"/proc/{pid}/fd"
    for fd in os.listdir(fd_dir):
        fd_path = f"{fd_dir}/{fd}"
        try:
            yield os.readlink(fd_path), fd_path
        except OSError:
            continue


def _open_fd_count() -> Optional[int]:
    """Open descriptors in THIS process; None when unmeasurable (Windows: no fd
    dir, correctly inert); -1 when the probe itself hit EMFILE/ENFILE (no headroom)."""
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        try:
            return len(os.listdir(fd_dir))
        except OSError as exc:
            if exc.errno in (errno.EMFILE, errno.ENFILE):
                return -1
    return None


def _fd_soft_limit() -> Optional[int]:
    """The process's soft RLIMIT_NOFILE, or None when there is no usable one."""
    try:
        import resource
    except ImportError:
        return None
    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (AttributeError, OSError, ValueError):
        return None
    if soft in (resource.RLIM_INFINITY, -1):
        return None
    return int(soft)


def _fd_headroom_ok() -> bool:
    """Can the process spare a descriptor for a new read connection? Fails OPEN
    when unmeasurable (refusing every read would be a self-inflicted convoy);
    fails CLOSED only on evidence (measured shortfall or a starved probe)."""
    soft = _fd_soft_limit()
    if soft is None:
        return True
    global _fd_usage_cache
    now = time.monotonic()
    with _fd_usage_lock:
        stamp, cached = _fd_usage_cache
        fresh = cached is not None and (now - stamp) < _FD_USAGE_CACHE_SECONDS
    if not fresh:
        cached = _open_fd_count()
        with _fd_usage_lock:
            _fd_usage_cache = (now, cached)
    if cached is None:
        return True
    return cached >= 0 and (soft - cached) > _FD_HEADROOM_RESERVE


def _reclaim_idle_read_conn_anywhere() -> bool:
    """Close one idle read connection on ANY path: the process ceiling is shared
    across files, so a quiet profile must not hold descriptors a busy one needs."""
    with _read_budgets_lock:
        budgets = list(_read_budgets.values())
    return any(budget.reclaim_idle() for budget in budgets)


class _PathReadBudget:
    """Read-connection permits for ONE database file, shared process-wide
    (per-instance semaphores let N SessionDBs peak at N x (1 + MAX)). An idle
    pooled connection keeps its permit, so a permit miss first reclaims an IDLE
    connection from a peer on the same path.

    ``_READ_POOL_MAX`` used to be enforced by a ``BoundedSemaphore`` owned by each SessionDB, which bounded
    the wrong noun: the descriptors are spent on a *file*, so N SessionDB objects on one state.db each got
    their own allowance and peak scaled as ``N x (1 + _READ_POOL_MAX)``. A long-lived gateway holds at least
    two (``SessionStore`` and ``GatewayRunner`` open independent handles per profile path) and the count
    grows with the profile count, which is how a healthy process walked into EMFILE — #98573.
    """

    def __init__(self) -> None:
        self.permits = threading.BoundedSemaphore(_READ_POOL_MAX)
        self._lock = threading.Lock()
        # Weak: a SessionDB dropped without close() must not pin peers' budget.
        self._members: weakref.WeakSet[SessionDB] = weakref.WeakSet()
        self._duplicate_handles_warned = False

    def register(self, db: "SessionDB") -> None:
        with self._lock:
            self._members.add(db)
            # Only writable handles carry the cost the warning names (writer connection, write
            # lock, close-time checkpoint). Read-only attaches (dashboard routers, status/lookup
            # one-shots) open per request by design and must not trip it.
            handles = sum(
                1 for member in self._members
                if not member.read_only and member._conn is not None
            )
            warn = (handles > _HANDLES_PER_PATH_WARN and not self._duplicate_handles_warned)
            if warn:
                self._duplicate_handles_warned = True
                # Same population as `handles`: the read-only attaches the count skips
                # must not reappear in the list, or the list no longer explains the number.
                creation_sites = ", ".join(sorted(
                    member._creation_site for member in self._members if not member.read_only
                ))
        if warn:
            # Writer connections cannot be capped; the only bound is not opening
            # redundant handles, so make the duplicate visible before it's an incident.
            logger.warning(
                # The only real bound on writers is not opening redundant handles in the first place (which
                # is what GatewayRunner borrowing SessionStore's handle does, #98573), so the next duplicate
                # should be visible before it becomes an incident rather than inferred from an lsof after
                # one.
                "%d live SessionDB handles on %s in this process; each holds "
                "its own writer connection (read connections are capped at %d "
                "for the file). A long-lived process should share one handle per path. "
                "Created at: %s",
                handles, db.db_path, _READ_POOL_MAX, creation_sites,
            )

    def unregister(self, db: "SessionDB") -> None:
        """Remove a closed writer from duplicate-handle diagnostics immediately."""
        with self._lock:
            self._members.discard(db)

    def acquire(self, requester: "SessionDB") -> bool:
        """Take a permit for a new read connection, or refuse (caller degrades to the
        locked writer connection). Gates, broadest first: fd headroom, process
        ceiling, this file's ceiling."""
        if not _fd_headroom_ok():
            global _read_open_denied_fd_headroom
            with _read_budgets_lock:
                _read_open_denied_fd_headroom += 1
            return False
        # Path permit first: a reader refused by its own file never takes and returns a process
        # permit, so it cannot swallow a cross-path wakeup.
        if not self._acquire_path_permit(requester):
            return False
        if self._acquire_process_permit():
            return True
        # No wakeup here: nothing became free (the path permit was free before this attempt), and
        # notifying would wake this caller's own overflow wait into a spin.
        self.permits.release()
        return False

    def release(self) -> None:
        """Return one connection's permits. Pairs with a successful acquire()."""
        self.permits.release()
        _process_read_permits.release()
        notify_slot_returned()

    def _acquire_process_permit(self) -> bool:
        # Another thread may take a freed permit first: legitimate loss, no looping.
        return _process_read_permits.acquire(blocking=False) or (
            _reclaim_idle_read_conn_anywhere() and _process_read_permits.acquire(blocking=False)
        )

    def _acquire_path_permit(self, requester: "SessionDB") -> bool:
        return self.permits.acquire(blocking=False) or (
            self.reclaim_idle(exclude=requester) and self.permits.acquire(blocking=False)
        )

    def reclaim_idle(self, exclude: "Optional[SessionDB]" = None) -> bool:
        """Close one idle pooled connection held by a member; True if one went.
        Its release() returns both permits, so both ceilings reclaim through here."""
        with self._lock:
            members = [db for db in self._members if db is not exclude]
        return any(member._evict_one_idle_read_conn() for member in members)


# canonical db path -> permits for that file. Weak values: the budget lives only
# while some SessionDB on the path holds it, so tmp_path churn can't grow this.
_read_budgets: weakref.WeakValueDictionary[str, _PathReadBudget] = (weakref.WeakValueDictionary())
_read_budgets_lock = threading.Lock()


def _read_budget_key(db_path) -> str:
    """Canonicalise a db path so two spellings share one budget."""
    try:
        return str(Path(db_path).resolve())
    except OSError:
        return str(db_path)


def _read_budget_for(db_path) -> _PathReadBudget:
    key = _read_budget_key(db_path)
    with _read_budgets_lock:
        budget = _read_budgets.get(key)
        if budget is None:
            budget = _PathReadBudget()
            _read_budgets[key] = budget
        return budget


# A read that finds every permit out is served on the writer connection under SessionDB._lock, so it queues
# behind every writer, including one parked on a slow -shm lock (network filesystems). It used to be DEBUG,
# invisible where it mattered; now one WARNING per database per window, counting the degraded reads between.
_POOL_EXHAUSTION_WARN_INTERVAL_S = 60.0
_pool_exhaustion_lock = threading.Lock()
_pool_exhaustion_warned_at: dict[str, float] = {}
_pool_exhaustion_suppressed: dict[str, int] = {}


def note_read_pool_exhausted(db_path) -> None:
    """Log (rate-limited) that a read degraded to the locked writer connection for ``db_path``."""
    key = str(db_path)
    now = time.monotonic()
    with _pool_exhaustion_lock:
        last = _pool_exhaustion_warned_at.get(key)
        if last is not None and now - last < _POOL_EXHAUSTION_WARN_INTERVAL_S:
            _pool_exhaustion_suppressed[key] = _pool_exhaustion_suppressed.get(key, 0) + 1
            return
        _pool_exhaustion_warned_at[key] = now
        suppressed = _pool_exhaustion_suppressed.pop(key, 0)
    logger.warning(
        "read pool at capacity (%d) for %s; serving this read from the locked writer connection, so it waits "
        "behind every in-flight write%s. Sustained, this means long writes or slow storage (a network "
        "filesystem) are holding readers too. Logged at most once per %.0fs per database.",
        _READ_POOL_MAX, db_path,
        f" ({suppressed} more reads since the last warning)" if last is not None else "",
        _POOL_EXHAUSTION_WARN_INTERVAL_S,
    )


def checkout_loop_reader(db: "SessionDB"):
    """The gateway event loop's reader when the pool is at capacity; None keeps the writer fallback.

    The writer fallback would freeze every adapter behind in-flight writes. There is one loop thread,
    so one connection per database that is never contended. It holds no permit: it is opened once and
    reused, never one per read, so it cannot grow into EMFILE. Checkout and the in-use count change
    under one lock, so close() never closes it mid-read.
    """
    if not db._wal_active or db.read_only:
        return None
    from hermes_state import _READ_BUSY_TIMEOUT_S, _READ_OPEN_RETRY_SECONDS
    with db._read_conns_lock:
        if db._read_conns_closed:
            return None
        if db._loop_reader is not None:
            db._loop_reader_depth += 1
            return db._loop_reader
        failed_at = db._read_open_failed_at  # back off with the pool: an open may be what EMFILE refused
        if failed_at and time.monotonic() - failed_at < _READ_OPEN_RETRY_SECONDS:
            return None
    import sqlite3
    from hermes_state_wal import apply_database_pragmas
    conn = None
    try:
        conn = db._connect_read_only(timeout=_READ_BUSY_TIMEOUT_S)
        apply_database_pragmas(conn, db_label="state.db")
    except sqlite3.Error:
        if conn is not None:
            db._close_conn_logged(conn, "partially-opened loop reader")
        with db._read_conns_lock:
            db._read_open_failed_at = time.monotonic()
        logger.debug("loop reader open failed for %s", db.db_path, exc_info=True)
        return None
    with db._read_conns_lock:
        if not db._read_conns_closed and db._loop_reader is None:
            db._loop_reader, db._loop_reader_depth = conn, db._loop_reader_depth + 1
            return conn
    db._close_conn_logged(conn, "surplus loop reader")
    return None


def return_loop_reader(db: "SessionDB") -> None:
    # The last return finishes its cursors BEFORE publishing depth zero: close() treats zero as "idle"
    # and may close the connection, which would make Cursor.close() fail and leave a statement pinned.
    with db._read_conns_lock:
        last = db._loop_reader_depth <= 1
        conn = db._loop_reader
    if last:
        finish_statements(conn)
    with db._read_conns_lock:
        db._loop_reader_depth -= 1
    close_loop_reader_if_closed(db)


def close_loop_reader_if_closed(db: "SessionDB") -> None:
    """Close the loop reader once close() began and no loop read is using it."""
    with db._read_conns_lock:
        if not db._read_conns_closed or db._loop_reader_depth:
            return
        conn, db._loop_reader = db._loop_reader, None
    if conn is not None:
        db._close_conn_logged(conn, "loop reader")



def wait_for_read_conn(db: "SessionDB", generation: int) -> "Optional[sqlite3.Connection]":
    """Wait up to ``_READ_POOL_WAIT_S`` for a pooled reader or permit after a miss; None on timeout.
    ``generation`` was read before the caller's last attempt, and each loop re-reads it before its own
    attempt, so a slot returned mid-attempt is retried (one zero-timeout grace pass past the deadline)
    instead of dropped."""
    deadline = time.monotonic() + _READ_POOL_WAIT_S
    grace_used = False
    while db._read_path_open() and _fd_headroom_ok():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if grace_used:
                break
            grace_used = True
        if not wait_for_slot_since(generation, max(remaining, 0.0)):
            break
        generation = slot_generation()
        if not db._read_path_open():
            return None
        try:
            return db._read_pool.get_nowait()
        except queue.Empty:
            pass
        conn = db._get_read_conn(warn=False)
        if conn is not None:
            return conn
    return None
