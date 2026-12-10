"""Profile-local durable audit ledger for cron execution attempts.

The ledger records what is known about each attempt; it is not a retry queue. Interrupted attempts
become ``unknown`` only after their owner process is proved gone — a start-time reading that fails
to match the claim-time fingerprint is not proof of death. Terminal states are immutable.

Read contract (SQLite ``mode=ro``; read metadata and attempts in ONE read transaction):
``execution_coverage`` has one row (``singleton=1``): ``epoch_id`` is a random database
incarnation ID, ``started_at`` is the UTC coverage epoch, and ``origin`` is ``fresh`` or
``migration``. The epoch is never backdated to surviving rows: ALL earlier history is
unproven, even on migration from a populated ledger. Recreating the DB starts a new ID
and epoch; readers must not carry a certificate across IDs or a restored older snapshot.
``execution_prune_watermarks`` has exactly two rows, reasons ``age`` and ``cap``:
``pruned_count`` is cumulative, ``max_pruned_claimed_jd`` is the greatest SQLite
``julianday(claimed_at)`` ever deleted for that reason (NULL before any valid deletion),
``unparseable_claimed_at_count`` counts deleted rows with an unreadable claim time,
and ``last_pruned_at`` is the UTC time of the latest nonempty prune. All sources count,
conservatively including never-started misses. Deletion and watermark commit together.

For a valid ISO window start bound as ``:window_start``, the exact proof query is::

    SELECT EXISTS (
        SELECT 1 FROM execution_coverage
        WHERE singleton=1 AND julianday(started_at) < julianday(:window_start)
          AND (SELECT COUNT(*) FROM execution_prune_watermarks) = 2
          AND NOT EXISTS (
              SELECT 1 FROM execution_prune_watermarks
              WHERE unparseable_claimed_at_count > 0
                 OR max_pruned_claimed_jd >= julianday(:window_start)
          )
    ) AS complete

A result of 1 proves no ledger-admitted attempt with claim time >= the window start
has been pruned since coverage began, for this DB snapshot. Window the attempts using
``julianday(claimed_at)`` too (numeric instants, not offset-sensitive ISO text). The
strict epoch comparison and prune comparison conservatively refuse proof on boundary
collisions at SQLite's millisecond precision.
Missing tables, a missing epoch, or 0 mean unproven, NOT zero attempts. This certifies
retention, not scheduler uptime, expected occurrences, terminality, or success. It
assumes ledger writes use this implementation: older writers, manual SQL, file loss,
clock rollback and backup restoration are not independently detectable by an in-DB
certificate and must invalidate external continuity evidence.
"""

from __future__ import annotations

import logging
import math
import os
import re
import subprocess
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, List, Optional

from hermes_constants import get_hermes_home
from hermes_time import now as _hermes_now
from cron.constants import CLAIM_TTL_INACTIVITY_HEADROOM
from hermes_cli.observability.shared_metrics_gateway import record_cron_finish

logger = logging.getLogger(__name__)

# Optional test override. Production resolves the path at transaction time so dashboard operations
# that temporarily enter another profile cannot leak that profile's records into the import-time
# home.
EXECUTIONS_FILE: Optional[Path] = None
# A full week plus one audit period, independent of normal fleet throughput.
TERMINAL_RETENTION_DAYS = 8
# Runaway-write backstop, not the normal history window (see the maintenance unit).
MAX_TERMINAL_EXECUTIONS = 100_000
# Every terminal transition contributes one short cleanup batch, including recovery.
TERMINAL_PRUNE_BATCH_SIZE = 500
HANDOFF_ADOPTION_GRACE_SECONDS = 30.0
# Floor for the live-owner stale-claim bound (#115692); see _live_owner_stale_after_seconds.
LIVE_OWNER_STALE_CLAIM_FLOOR_SECONDS = 7200.0
# ``cancelled``: an operator stopped the run (``hermes cron cancel``, removing the job mid-run).
# ``missed``: never started — one row books every occurrence the scheduler skipped past.
_TERMINAL_STATES = ("completed", "failed", "unknown", "cancelled", "missed")
_STATUS_CHECK = "('claimed','running','completed','failed','unknown','cancelled','missed')"
# Outcomes the attempt's own firer booked: receipt recovery, the external-worker waiter and the
# dead-owner sweep must treat these as final, never replay or re-book them.
FIRER_FINISHED_STATES = frozenset({"completed", "failed", "cancelled"})
# Delivery obligations that keep a terminal row out of retention. Shared verbatim by the
# idx_executions_prunable_age partial index and its query, so SQLite can use the index.
_PRUNABLE_DELIVERY = (
    " AND COALESCE({t}delivery_outcome, '') != 'queued'"
    " AND COALESCE({t}delivery_status, '') NOT IN ('pending','delivering')"
    " AND {t}delivery_status_provisional=0"
)
# Every write on this file waits out another writer this long before raising ``database is
# locked``. The gateway and each restart-safe worker share the file, and a burst of synchronous
# commits can hold the lock past ``open_db``'s 5 s default: the dispatch receipt then failed (the
# occurrence was not run that tick) and a finished run's receipt was booked ``failed``. One
# adoption grace, so gateway writes get the same budget as the worker's adoption retry.
LEDGER_BUSY_TIMEOUT_MS = int(HANDOFF_ADOPTION_GRACE_SECONDS * 1000)
_lock = threading.RLock()
_PROCESS_ID = uuid.uuid4().hex


# --- executions ledger --------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    # Late imports: a scheduler daemon that outlives an on-disk upgrade already has the OLD
    # ``hermes_cli.sqlite_util`` / ``cron.jobs`` cached, so new names must be resolved at call time,
    # not at import time (the guarantee cron/ledger.py used to carry, see e24c8499).
    from cron.jobs import _ensure_cron_dir
    from hermes_cli.sqlite_util import open_db

    path = EXECUTIONS_FILE or (get_hermes_home().resolve() / "cron" / "executions.db")
    _ensure_cron_dir(path.parent)
    return open_db(path, db_label="cron/executions.db", busy_timeout_ms=LEDGER_BUSY_TIMEOUT_MS,
                   synchronous_full=True, initialize=_initialize_schema)


def _initialize_schema(conn: sqlite3.Connection) -> None:
    from hermes_cli.sqlite_util import add_column_if_missing

    existing_ledger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='executions'"
    ).fetchone() is not None
    conn.execute(
        f"""CREATE TABLE IF NOT EXISTS executions (
             id TEXT PRIMARY KEY,
             job_id TEXT NOT NULL,
             source TEXT NOT NULL,
             process_id TEXT NOT NULL,
             pid INTEGER NOT NULL,
             process_started_at INTEGER,
             status TEXT NOT NULL CHECK(status IN
               {_STATUS_CHECK}),
             handoff_pending INTEGER NOT NULL DEFAULT 0,
             handoff_started_at REAL,
             claimed_at TEXT NOT NULL,
             started_at TEXT,
             finished_at TEXT,
             error TEXT
           )"""
    )
    _widen_status_check(conn)
    add_column_if_missing(
        conn, "executions", "handoff_pending",
        "handoff_pending INTEGER NOT NULL DEFAULT 0",
    )
    add_column_if_missing(
        conn, "executions", "handoff_started_at", "handoff_started_at REAL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_job_claimed "
        "ON executions(job_id, claimed_at DESC, id DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_status_claimed "
        "ON executions(status, claimed_at DESC, id DESC)"
    )
    add_column_if_missing(conn, "executions", "delivery_outcome", "delivery_outcome TEXT")
    add_column_if_missing(conn, "executions", "scheduled_instant", "scheduled_instant TEXT")
    add_column_if_missing(conn, "executions", "progress_at", "progress_at TEXT")
    # Additive only: an older release can still SELECT/INSERT/UPDATE this table during rollback.
    add_column_if_missing(conn, "executions", "code_sha", "code_sha TEXT")
    add_column_if_missing(conn, "executions", "execution_identity", "execution_identity TEXT")
    add_column_if_missing(conn, "executions", "owner_kind", "owner_kind TEXT")
    # NULL is legacy/ambiguous, never proof of an unstarted body. Only the new
    # detached runner writes attaching, and must win attaching->started before
    # any pre-script or agent effect. Terminalization makes that CAS impossible.
    add_column_if_missing(conn, "executions", "body_phase", "body_phase TEXT")
    add_column_if_missing(conn, "executions", "delivery_status", "delivery_status TEXT")
    # 0 means an unknown status is a terminal queue projection; 1 is the
    # detached finish-before-enqueue provisional marker.  Additive so older
    # releases can continue using this shared DB with named-column statements.
    add_column_if_missing(
        conn, "executions", "delivery_status_provisional",
        "delivery_status_provisional INTEGER NOT NULL DEFAULT 0",
    )
    add_column_if_missing(conn, "executions", "output", "output TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_occurrence "
        "ON executions(job_id, scheduled_instant) WHERE status='completed'"
    )
    # Numeric instants handle timezone/DST changes. The partial index keeps age
    # selection and oldest-first trimming off the output-bearing table pages.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_terminal_age "
        "ON executions(COALESCE(julianday(finished_at), julianday(claimed_at)), id) "
        "WHERE status IN ('completed','failed','unknown','cancelled','missed')"
    )
    # Delivery obligations live in columns, so the pruning scan excludes them in the index
    # itself: a backlog of queued or in-flight deliveries costs no scan work and cannot
    # occupy the bounded candidate page. Must match _PRUNABLE_DELIVERY term for term.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_prunable_age "
        "ON executions(COALESCE(julianday(finished_at), julianday(claimed_at)), id) "
        "WHERE status IN ('completed','failed','unknown','cancelled','missed')"
        + _PRUNABLE_DELIVERY.format(t="")
    )
    # Retention must preserve the same latest attempt the history/list readers select,
    # including when a profile's UTC offset has changed.
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_executions_job_instant "
        "ON executions(job_id, julianday(claimed_at) DESC, claimed_at DESC, id DESC)"
    )
    _initialize_coverage(conn, existing_ledger=existing_ledger)


_STATUS_CHECK_RE = re.compile(r"(CHECK\s*\(\s*status\s+IN\s*)\(([^)]*)\)", re.IGNORECASE)


def _widened_table_sql(old_sql: str) -> Optional[str]:
    """Return ``old_sql`` with its status CHECK widened to the union of the statuses it already
    allows and :data:`_STATUS_CHECK`, or ``None`` when it has no status CHECK to widen.

    Keeping the old values matters: a fork ledger may allow statuses this build no longer writes
    (``deferred``), and narrowing would make the copy fail. The result always names ``missed``,
    so a rebuild happens once rather than on every open."""
    match = _STATUS_CHECK_RE.search(old_sql)
    if match is None:
        return None
    statuses = list(dict.fromkeys(
        re.findall(r"'([^']*)'", match.group(2)) + re.findall(r"'([^']*)'", _STATUS_CHECK)))
    widened = ",".join(f"'{status}'" for status in statuses)
    return old_sql[:match.start()] + f"{match.group(1)}({widened})" + old_sql[match.end():]


def _widen_status_check(conn: sqlite3.Connection) -> None:
    """Rebuild a ledger created before ``cancelled``/``missed`` existed: SQLite cannot alter a
    CHECK constraint in place. Copies every column the old table has; runs once per file, and
    re-reads the schema under the write lock so two processes opening it together rebuild once."""
    def current_sql() -> Optional[str]:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='executions'").fetchone()
        return row[0] if row is not None else None

    if "'missed'" in (current_sql() or "'missed'"):
        return
    if _widened_table_sql(current_sql() or "") is None:
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        old_sql = current_sql() or "'missed'"
        new_sql = None if "'missed'" in old_sql else _widened_table_sql(old_sql)
        if new_sql is not None:
            columns = ", ".join(r[1] for r in conn.execute("PRAGMA table_info(executions)"))
            conn.execute("ALTER TABLE executions RENAME TO executions_pre_widen")
            conn.execute(new_sql)
            conn.execute(
                f"INSERT INTO executions ({columns}) SELECT {columns} FROM executions_pre_widen")
            conn.execute("DROP TABLE executions_pre_widen")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _initialize_coverage(conn: sqlite3.Connection, *, existing_ledger: bool) -> None:
    from hermes_cli.sqlite_util import add_column_if_missing

    conn.execute("""CREATE TABLE IF NOT EXISTS execution_coverage (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        epoch_id TEXT NOT NULL,
        started_at TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('fresh','migration'))
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS execution_prune_watermarks (
        reason TEXT PRIMARY KEY CHECK(reason IN ('age','cap')),
        pruned_count INTEGER NOT NULL DEFAULT 0 CHECK(pruned_count >= 0),
        max_pruned_claimed_jd REAL,
        unparseable_claimed_at_count INTEGER NOT NULL DEFAULT 0
            CHECK(unparseable_claimed_at_count >= 0),
        last_pruned_at TEXT
    )""")
    # Where each policy's next bounded scan resumes (NULL: from the oldest row). Not part
    # of the read contract; additive so older releases keep their named-column writes.
    add_column_if_missing(conn, "execution_prune_watermarks", "scan_after_jd", "scan_after_jd REAL")
    add_column_if_missing(conn, "execution_prune_watermarks", "scan_after_id", "scan_after_id TEXT")
    if conn.execute("SELECT 1 FROM execution_coverage WHERE singleton=1").fetchone() is not None:
        return
    # Separate schema initialization from callers' explicit BEGIN IMMEDIATE. INSERT OR IGNORE
    # elects one epoch across processes; its empty watermarks must commit with that epoch.
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO execution_coverage (singleton, epoch_id, started_at, origin) "
            "VALUES (1, ?, ?, ?)",
            (uuid.uuid4().hex, _hermes_now().astimezone(UTC).isoformat(),
             "migration" if existing_ledger else "fresh"),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO execution_prune_watermarks (reason) VALUES (?)",
            (("age",), ("cap",)),
        )


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    from hermes_cli.sqlite_util import transaction

    with _lock, transaction(_connect()) as conn:
        yield conn


def _fetch(conn: sqlite3.Connection, execution_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT * FROM executions WHERE id=?", (execution_id,)).fetchone()
    return dict(row) if row is not None else None


def _emit_execution_state(
    record: Optional[dict[str, Any]], *, delivery_outcome: Optional[str] = None
) -> None:
    """Project durable state to monitoring without affecting ledger behavior."""
    try:
        from agent.monitoring.cron_health import emit_execution_state

        emit_execution_state(record, delivery_outcome=delivery_outcome)
    except Exception:
        pass


def _process_start_time(pid: int) -> Optional[int]:
    try:
        from gateway.status import get_process_start_time
        return get_process_start_time(pid)
    except Exception:
        return None


def running_code_sha() -> Optional[str]:
    """Resolve the imported release, not the gateway's moving ``current`` pointer.

    Release builders may stamp either marker; a checkout uses its own Git HEAD.
    Never label an unidentifiable run with the unrelated live install's revision.
    """
    root = Path(__file__).resolve().parent.parent
    # S2 release directories are named by their immutable SHA and carry the
    # `.release-ready` marker. Resolve that identity before consulting Git so a
    # worker launched from `releases/<sha>` never reports the moving checkout.
    release_name = root.name
    if root.parent.name == "releases" and len(release_name) == 40 and all(
        c in "0123456789abcdef" for c in release_name.lower()
    ) and (root / ".release-ready").is_file():
        return release_name.lower()
    marker = root / ".release-ready"
    if marker.is_file():
        value = marker.read_text(encoding="utf-8-sig").strip().splitlines()[0]
        if len(value) == 40 and all(c in "0123456789abcdef" for c in value.lower()):
            return value.lower()
    try:
        value = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
        return value if len(value) == 40 and all(c in "0123456789abcdef" for c in value.lower()) else None
    except (OSError, subprocess.SubprocessError):
        return None


def _owner_identity(pid: int, started_at: Optional[int]) -> str:
    """Return live/dead/ambiguous; a recycled PID is NOT proof of the original owner's death."""
    try:
        from gateway.status import _pid_exists, start_time_fingerprints_match
        if not _pid_exists(pid):
            return "dead"
        if started_at is None:
            return "live" if pid == os.getpid() else "ambiguous"
        current = _process_start_time(pid)
        if current is None:
            return "ambiguous"
        return "live" if start_time_fingerprints_match(started_at, current) else "ambiguous"
    except Exception:
        return "ambiguous"


def _owner_is_live(pid: int, started_at: Optional[int]) -> bool:
    # Other recovery clients must also fail closed on unreadable/recycled fingerprints.
    return _owner_identity(pid, started_at) != "dead"


def _live_owner_stale_after_seconds() -> Optional[float]:
    """Age past which a claimed/running row with a LIVE owner is treated as wedged.

    Derived from the existing knobs, never a bare wall-clock constant:
    ``max(3 × HERMES_CRON_TIMEOUT, cron script timeout, 7200)``. Returns ``None`` (never reclaim
    live owners — today's behaviour) when the inactivity timeout is 0/unlimited or not a finite
    positive number: with no bound to derive from, fail closed.
    """
    from cron.scheduler import _cron_inactivity_seconds
    from cron.scheduler_script import _get_script_timeout

    inactivity = float(_cron_inactivity_seconds())
    if not math.isfinite(inactivity) or inactivity <= 0:
        return None
    return max(
        inactivity * CLAIM_TTL_INACTIVITY_HEADROOM,
        float(_get_script_timeout()),
        LIVE_OWNER_STALE_CLAIM_FLOOR_SECONDS,
    )


def _claim_age_seconds(claimed_at: str) -> float:
    """Seconds since ``claimed_at`` (NOT NULL, always the aware ISO string from hermes_time.now)."""
    return (_hermes_now() - datetime.fromisoformat(claimed_at)).total_seconds()


def _stale_age_seconds(claimed_at: str, progress_at: Optional[str]) -> float:
    """Seconds since the owner last proved it was making progress.

    A wedged worker (#115692) stops stamping ``progress_at``; a long but healthy run keeps
    stamping it, so the derived stale bound measures silence, not run length. Rows written
    before the column existed have no stamp and fall back to claim age.
    """
    return _claim_age_seconds(progress_at or claimed_at)


def touch_execution_progress(execution_id: str) -> bool:
    """Stamp ``progress_at`` on a running attempt this process owns. Returns False when the row
    is no longer ours or no longer running (the caller treats that as informational only)."""
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET progress_at=?
               WHERE id=? AND status IN ('claimed','running') AND process_id=? AND pid=?""",
            (now, execution_id, _PROCESS_ID, os.getpid()),
        )
        return cur.rowcount == 1


_PRUNE_AGE_KEY = "COALESCE(julianday(e.finished_at), julianday(e.claimed_at))"
# The scan walks the prunable index in its own order: rows with an unparseable age key
# (NULL) first, by id, then dated rows by (age key, id). Each segment below is a seekable
# index range (SQLite does not range-seek a row value); ``?`` takes cursor values.
# Ordering the NULL segment by id alone lets SQLite read it straight from the index.
_PRUNE_DATED_ORDER = f" ORDER BY {_PRUNE_AGE_KEY}, e.id"
_PRUNE_UNDATED_ORDER = " ORDER BY e.id"
_PRUNE_UNDATED = f" AND {_PRUNE_AGE_KEY} IS NULL"
_PRUNE_UNDATED_AFTER = _PRUNE_UNDATED + " AND e.id > ?"
_PRUNE_UNDATED_THROUGH = _PRUNE_UNDATED + " AND e.id <= ?"
# IS NOT NULL would scan the NULL segment first; a lower bound seeks past it.
_PRUNE_DATED = f" AND {_PRUNE_AGE_KEY} > ?"
_PRUNE_AFTER = f" AND {_PRUNE_AGE_KEY} >= ? AND ({_PRUNE_AGE_KEY} > ? OR e.id > ?)"
_PRUNE_THROUGH = f" AND {_PRUNE_AGE_KEY} <= ? AND ({_PRUNE_AGE_KEY} < ? OR e.id <= ?)"
_PruneCursor = tuple[Optional[float], str]
_PrunePass = tuple[str, tuple[Any, ...], str]


def _prune_passes(cursor: Optional[_PruneCursor], *, dated_only: bool) -> list[_PrunePass]:
    """Index segments from just after ``cursor`` round to it again, in scan order.

    A NULL age key is a real position, so a cursor inside the NULL segment resumes
    there and a cursor among dated rows wraps through the NULL segment: rows with an
    unparseable time are visited every cycle instead of being skipped forever.
    """
    if cursor is None:
        return [("", (), _PRUNE_DATED_ORDER)]
    jd, row_id = cursor
    undated_all = [] if dated_only else [(_PRUNE_UNDATED, (), _PRUNE_UNDATED_ORDER)]
    if jd is None:
        if dated_only:
            return [(_PRUNE_DATED, (-math.inf,), _PRUNE_DATED_ORDER)]
        return [
            (_PRUNE_UNDATED_AFTER, (row_id,), _PRUNE_UNDATED_ORDER),
            (_PRUNE_DATED, (-math.inf,), _PRUNE_DATED_ORDER),
            (_PRUNE_UNDATED_THROUGH, (row_id,), _PRUNE_UNDATED_ORDER),
        ]
    return [
        (_PRUNE_AFTER, (jd, jd, row_id), _PRUNE_DATED_ORDER),
        *undated_all,
        (_PRUNE_THROUGH, (jd, jd, row_id), _PRUNE_DATED_ORDER),
    ]


def _prunable_page(
    conn: sqlite3.Connection, size: int, *, cutoff: Optional[str],
    segment: _PrunePass = ("", (), _PRUNE_DATED_ORDER),
) -> sqlite3.Cursor:
    bound, params, order = segment
    # Latest attempts (including one-shot/removed jobs) can be protected forever.
    # Exclude them with the indexed latest-row lookup BEFORE limiting the page,
    # so they cannot starve eligible history. Delivery obligations are excluded
    # by the partial index, so they never occupy the page either.
    return conn.execute(
        f"""SELECT e.id, e.job_id, {_PRUNE_AGE_KEY} AS age_jd
           FROM executions AS e INDEXED BY idx_executions_prunable_age
           WHERE e.status IN ('completed','failed','unknown','cancelled','missed')"""
        + _PRUNABLE_DELIVERY.format(t="e.") + """
             AND NOT EXISTS (
                 SELECT 1 FROM (
                     SELECT newest.id FROM executions AS newest
                     WHERE newest.job_id=e.job_id
                     ORDER BY julianday(newest.claimed_at) DESC, newest.claimed_at DESC,
                              newest.id DESC LIMIT 1
                 ) AS latest WHERE latest.id=e.id
             )"""
        + (f" AND {_PRUNE_AGE_KEY} < julianday(?)" if cutoff is not None else "")
        + bound + order + " LIMIT ?",
        ((cutoff,) if cutoff is not None else ()) + params + (size,),
    )


def _delete_prunable(
    conn: sqlite3.Connection, limit: int, *, keep_ids: set[str], cutoff: Optional[str] = None,
) -> int:
    """Delete up to ``limit`` eligible rows, checking at most ``4 * limit`` candidates.

    Admission journals are files, so SQL cannot exclude them. The bounded page
    resumes after the policy's stored cursor and wraps once round the index,
    unparseable-time rows included, so protected rows cost a bounded page per
    call instead of hiding other eligible history forever, and rows released
    behind the cursor are not delayed.
    """
    from cron.scheduler_authority import journal_path

    reason = "age" if cutoff is not None else "cap"
    stored = conn.execute(
        "SELECT scan_after_jd, scan_after_id FROM execution_prune_watermarks WHERE reason=?",
        (reason,),
    ).fetchone()
    # A NULL scan_after_jd with an id is a cursor inside the unparseable-time segment.
    stored = (stored[0], stored[1]) if stored[1] is not None else None
    ids, remaining, cursor = [], limit * 4, None
    # The age cutoff never matches a NULL age key, so that policy skips the NULL segment.
    for segment in _prune_passes(stored, dated_only=cutoff is not None):
        requested, examined, last = remaining, 0, None
        with closing(_prunable_page(conn, requested, cutoff=cutoff, segment=segment)) as rows:
            for row in rows:
                examined += 1
                last = (row["age_jd"], row["id"])
                if row["id"] in keep_ids:
                    continue
                # A terminal worker can still owe canonical admission settlement. Keep
                # its recovery link until the journal's owner removes it, even if old.
                if journal_path(row["job_id"], row["id"]).exists():
                    continue
                ids.append((row["id"],))
                if len(ids) == limit:
                    break
        remaining -= examined
        if len(ids) == limit or examined == requested:
            # Stopped mid-history: the next call resumes here.
            cursor = last
            break
        # A short page reached the end of this segment. Continue round the cycle to
        # the old cursor; after the last segment, everything was seen.
        cursor = None
        if remaining <= 0:
            break
    if cursor != stored:
        conn.execute(
            "UPDATE execution_prune_watermarks SET scan_after_jd=?, scan_after_id=? WHERE reason=?",
            (*(cursor or (None, None)), reason),
        )
    if ids:
        _record_prune_watermark(conn, ids, reason=reason)
    return conn.executemany("DELETE FROM executions WHERE id=?", ids).rowcount


def _record_prune_watermark(
    conn: sqlite3.Connection, ids: list[tuple[str]], *, reason: str,
) -> None:
    # The selection is already bounded by the shared prune budget; aggregate by primary key,
    # not by finish time or lexical ISO order. The caller owns the delete's write transaction.
    stats = conn.execute(
        "SELECT COUNT(*), MAX(julianday(claimed_at)), "
        "SUM(julianday(claimed_at) IS NULL) FROM executions WHERE id IN ("
        + ",".join("?" for _ in ids) + ")",
        tuple(item[0] for item in ids),
    ).fetchone()
    count, maximum, unparseable = stats
    updated = conn.execute(
        """UPDATE execution_prune_watermarks
           SET pruned_count=pruned_count+?,
               max_pruned_claimed_jd=COALESCE(MAX(max_pruned_claimed_jd, ?),
                                            max_pruned_claimed_jd, ?),
               unparseable_claimed_at_count=unparseable_claimed_at_count+?,
               last_pruned_at=?
           WHERE reason=?""",
        (count, maximum, maximum, unparseable, _hermes_now().astimezone(UTC).isoformat(), reason),
    )
    if updated.rowcount != 1:
        raise RuntimeError(f"Missing cron execution prune watermark: {reason}")


def _retention_cutoff() -> Optional[str]:
    """Retention config is best-effort; it must never undo a terminal write."""
    from hermes_cli.config_backend import ConfigBackendUnavailable

    try:
        from hermes_cli.config import load_config_readonly

        value = (load_config_readonly().get("cron") or {}).get(
            "execution_retention_days", TERMINAL_RETENTION_DAYS)
        days = float(value)
        if not math.isfinite(days) or days < 0:
            raise ValueError("expected a non-negative finite duration")
    except ConfigBackendUnavailable as error:
        # A SystemExit subclass, so ``except Exception`` would let it abort the
        # terminal write. The selected backend may hold a longer window than the
        # default, so skip age expiry this pass instead of deleting history under
        # defaults; the row backstop still runs and the next transition retries.
        logger.warning("Config backend unavailable, skipping cron execution age pruning: %s",
                       error)
        return None
    except Exception as error:
        # Unrelated config (e.g. an unknown model preset), malformed mappings,
        # and conversion errors are all retention failures, not execution failures.
        logger.warning("Cannot resolve cron.execution_retention_days, using %s: %s",
                       TERMINAL_RETENTION_DAYS, error, exc_info=True)
        days = TERMINAL_RETENTION_DAYS
    if days == 0:
        return None
    try:
        return (_hermes_now().astimezone(UTC) - timedelta(days=days)).isoformat()
    except OverflowError:
        # A window longer than representable history expires nothing by age.
        # Keep the independent row backstop active rather than rolling back.
        return None


def _prune_unlocked(conn: sqlite3.Connection, *, keep_ids: Iterable[str] = ()) -> None:
    """Age out terminal history, with bounded deletion and non-SQL checks.

    Share one deletion budget between both policies so an upgrade or recovery
    backlog cannot monopolize the caller's write transaction. Later transitions
    drain eligible excess. In-flight attempts never enter either policy.
    """
    cutoff = _retention_cutoff()
    budget = TERMINAL_PRUNE_BATCH_SIZE
    keep_ids = set(keep_ids)
    if cutoff is not None:
        budget -= _delete_prunable(conn, budget, keep_ids=keep_ids, cutoff=cutoff)
    if budget <= 0:
        return
    cap = max(0, int(MAX_TERMINAL_EXECUTIONS))
    # Only count enough indexed entries to fill this batch. Neither a table
    # scan nor sorting the entire history belongs inside a terminal write.
    remaining = conn.execute(
        """SELECT COUNT(*) FROM (
             SELECT 1 FROM executions INDEXED BY idx_executions_terminal_age
             WHERE status IN ('completed','failed','unknown','cancelled','missed') LIMIT ?
           )""",
        (cap + budget,),
    ).fetchone()[0]
    excess = min(budget, remaining - cap)
    if excess > 0:
        _delete_prunable(conn, excess, keep_ids=keep_ids)


def create_execution(
    job_id: str, *, source: str, scheduled_instant: Optional[str] = None,
) -> dict[str, Any]:
    """Persist a claimed attempt before executor/provider dispatch."""
    from cron.occurrences import scheduled_instant as canonical_instant

    now = _hermes_now().isoformat()
    execution_id = uuid.uuid4().hex
    pid = os.getpid()
    with _transaction() as conn:
        conn.execute(
            """INSERT INTO executions
               (id, job_id, source, process_id, pid, process_started_at,
                status, claimed_at, scheduled_instant, code_sha, execution_identity,
                owner_kind)
               VALUES (?, ?, ?, ?, ?, ?, 'claimed', ?, ?, ?, ?, 'gateway')""",
            (execution_id, str(job_id), str(source), _PROCESS_ID, pid,
             _process_start_time(pid), now, canonical_instant(scheduled_instant),
             running_code_sha(), execution_id),
        )
        record = _fetch(conn, execution_id)
    assert record is not None
    _emit_execution_state(record)
    return record


def record_missed_execution(job_id: str, *, scheduled_instant: str, error: str) -> dict[str, Any]:
    """Atomically persist a never-started miss once per occurrence, including save retries."""
    from cron.occurrences import scheduled_instant as canonical_instant

    instant = canonical_instant(scheduled_instant)
    now = _hermes_now().isoformat()
    execution_id = uuid.uuid4().hex
    pid = os.getpid()
    with _transaction() as conn:
        # Serialize the occurrence lookup with insertion across processes too. A
        # miss is born terminal: no crash or failed terminal write can strand a claim.
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT * FROM executions WHERE job_id=? AND source='scheduler-missed' "
            "AND scheduled_instant=? AND status='failed' ORDER BY claimed_at, id LIMIT 1",
            (str(job_id), instant),
        ).fetchone()
        if existing is not None:
            return dict(existing)
        conn.execute(
            """INSERT INTO executions
               (id, job_id, source, process_id, pid, process_started_at, status,
                claimed_at, finished_at, scheduled_instant, error, code_sha,
                execution_identity, owner_kind)
               VALUES (?, ?, 'scheduler-missed', ?, ?, ?, 'failed', ?, ?, ?, ?, ?, ?, 'gateway')""",
            (execution_id, str(job_id), _PROCESS_ID, pid, _process_start_time(pid),
             now, now, instant, str(error), running_code_sha(), execution_id),
        )
        _prune_unlocked(conn, keep_ids=(execution_id,))
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    record_cron_finish(record, None)
    return record  # type: ignore[return-value]


def set_execution_occurrence(execution_id: str, instant: Optional[str]) -> None:
    """Bind the store-claimed snapshot before a provider hands it to a worker."""
    from cron.occurrences import scheduled_instant

    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE executions SET scheduled_instant=? WHERE id=? AND status='claimed' "
            "AND handoff_pending=0 AND process_id=? AND pid=?",
            (scheduled_instant(instant), execution_id, _PROCESS_ID, os.getpid()),
        )
        if cur.rowcount != 1:
            raise RuntimeError("Cron occurrence could not be bound before dispatch")


def mark_execution_handoff_pending(execution_id: str) -> Optional[dict[str, Any]]:
    """Fence restart recovery while an external worker is adopting a claim."""
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions
               SET handoff_pending=1, handoff_started_at=?
               WHERE id=? AND status='claimed'
                 AND process_id=? AND pid=?""",
            (time.time(), execution_id, _PROCESS_ID, os.getpid()),
        )
        if cur.rowcount != 1:
            return None
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def adopt_claimed_execution(execution_id: str) -> Optional[dict[str, Any]]:
    """Atomically transfer and start an attempt in its worker process.

    The dispatching gateway creates the row before spawning a restart-safe
    worker.  Adoption is the single ``claimed`` → ``running`` gate: only the
    winner may acknowledge ownership or run side effects.
    """
    pid = os.getpid()
    process_started_at = _process_start_time(pid)
    if process_started_at is None:
        return None  # never acknowledge a worker whose identity cannot be verified
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions
               SET process_id=?, pid=?, process_started_at=?,
                   status='running', started_at=?, handoff_pending=0,
                   handoff_started_at=NULL, owner_kind='detached'
               WHERE id=? AND status='claimed' AND handoff_pending=1""",
            (_PROCESS_ID, pid, process_started_at, now, execution_id),
        )
        if cur.rowcount != 1:
            return None
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def _advance_detached_body_phase(execution_id: str, expected: str | None, phase: str) -> bool:
    with _transaction() as conn:
        cur = conn.execute(
            "UPDATE executions SET body_phase=? WHERE id=? AND status='running' "
            "AND owner_kind='detached' AND process_id=? AND pid=? AND body_phase IS ?",
            (phase, execution_id, _PROCESS_ID, os.getpid(), expected),
        )
        return cur.rowcount == 1


def mark_detached_attaching(execution_id: str) -> bool:
    """Opt this worker into the durable body gate; old workers remain NULL/ambiguous."""
    return _advance_detached_body_phase(execution_id, None, 'attaching')


def mark_detached_attach_lost(execution_id: str) -> bool:
    """Record the positive marker for a transient loss before the body gate."""
    return _advance_detached_body_phase(execution_id, 'attaching', 'attach_lost')


def start_detached_body(execution_id: str) -> bool:
    """Win before ANY pre-script/agent effect; an unknown/deferred attempt cannot start."""
    return _advance_detached_body_phase(execution_id, 'attaching', 'started')


def mark_execution_running(execution_id: str) -> Optional[dict[str, Any]]:
    """Transition one claimed attempt to running exactly once."""
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions
               SET status='running', started_at=?, handoff_pending=0,
                   handoff_started_at=NULL
               WHERE id=? AND status='claimed' AND handoff_pending=0
                 AND process_id=? AND pid=?""",
            (now, execution_id, _PROCESS_ID, os.getpid()),
        )
        if cur.rowcount != 1:
            return None
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def finish_execution(
    execution_id: str, *, success: bool, error: Optional[str] = None,
    delivery_outcome: Optional[str] = None, require_running: bool = False,
    output: Optional[str] = None, cancelled: bool = False,
) -> Optional[dict[str, Any]]:
    """Write a terminal result once; terminal attempts cannot be rewritten.

    Only the owning process may finish its attempt; receipt recovery for a departed owner
    settles through ``recover_receipted_execution``.
    """
    now = _hermes_now().isoformat()
    status = "cancelled" if cancelled else ("completed" if success else "failed")
    detail = None if success else (str(error) if error else "unknown failure")
    if detail is not None:
        # executions.db is durable like jobs.json: scrub raw error text before it lands on disk.
        from cron.jobs_error_text import sanitize_persisted_error
        detail = sanitize_persisted_error(detail)
    with _transaction() as conn:
        owner = (_PROCESS_ID, os.getpid())
        cur = conn.execute(
            """UPDATE executions
               SET status=?, finished_at=?, error=?, handoff_pending=0,
                   handoff_started_at=NULL, delivery_outcome=?, output=?,
                   delivery_status=CASE WHEN owner_kind='detached' AND delivery_status IS NULL
                                        THEN 'unknown' ELSE delivery_status END,
                   delivery_status_provisional=CASE
                       WHEN owner_kind='detached' AND delivery_status IS NULL THEN 1
                       ELSE delivery_status_provisional END
               WHERE id=? AND status IN ('claimed','running')
                 AND (?=0 OR status='running')
                 AND process_id=? AND pid=?""",
            (status, now, detail, delivery_outcome, output, execution_id,
             int(require_running), *owner)
        )
        if cur.rowcount != 1:
            return None
        _prune_unlocked(conn, keep_ids=(execution_id,))
        record = _fetch(conn, execution_id)
    _emit_execution_state(record, delivery_outcome=delivery_outcome)
    record_cron_finish(record, delivery_outcome)
    return record


def record_missed_occurrences(
    job_id: str, *, count: int, first_instant: Optional[str], detail: str,
) -> Optional[dict[str, Any]]:
    """Book occurrences the scheduler passed over without running as ONE terminal ``missed`` row
    (``missed ×N``), so run history shows the gap instead of nothing. Never started, so no
    owner fencing applies; ``first_instant`` is the earliest skipped slot."""
    from cron.occurrences import scheduled_instant as canonical_instant

    if count < 1:
        return None
    now = _hermes_now().isoformat()
    execution_id = uuid.uuid4().hex
    pid = os.getpid()
    with _transaction() as conn:
        conn.execute(
            """INSERT INTO executions
               (id, job_id, source, process_id, pid, process_started_at,
                status, claimed_at, finished_at, error, scheduled_instant)
               VALUES (?, ?, 'scheduler', ?, ?, ?, 'missed', ?, ?, ?, ?)""",
            (execution_id, str(job_id), _PROCESS_ID, pid, _process_start_time(pid), now, now,
             f"missed \u00d7{count} ({detail})", canonical_instant(first_instant)),
        )
        _prune_unlocked(conn)
        record = _fetch(conn, execution_id)
    _emit_execution_state(record)
    return record


def recover_receipted_execution(execution_id, job_id, *, success, error=None, delivery_outcome=None):
    """Settle a verified canonical receipt after owner loss, including its unknown audit row.

    Terminal verdicts stay immutable. A live firer still owns its bookkeeping
    (``execution_owner_live``).
    """
    from cron.jobs_error_text import sanitize_persisted_error

    now = _hermes_now().isoformat()
    detail = None if success else sanitize_persisted_error(str(error) if error else 'unknown failure')
    with _transaction() as conn:
        row = _recoverable_row(conn, execution_id, job_id)
        if row is None or _row_owner_live(row):
            return None
        conn.execute(
            """UPDATE executions SET status=?, finished_at=?, error=?, handoff_pending=0,
               handoff_started_at=NULL, delivery_outcome=? WHERE id=?""",
            ('completed' if success else 'failed', now, detail, delivery_outcome, execution_id))
        _prune_unlocked(conn, keep_ids=(execution_id,))
        record = _fetch(conn, execution_id)
    _emit_execution_state(record, delivery_outcome=delivery_outcome)
    record_cron_finish(record, delivery_outcome)
    return record


def _recoverable_row(conn, execution_id, job_id):
    return conn.execute(
        """SELECT status, process_id, pid, process_started_at FROM executions
           WHERE id=? AND job_id=? AND status IN ('claimed','running','unknown')""",
        (str(execution_id), str(job_id))).fetchone()


def _row_owner_live(row) -> bool:
    if row['process_id'] == _PROCESS_ID:
        # The in-gateway ticker fires on pool threads: a claimed/running row of THIS process is
        # still in flight here. Only an unknown row was given up by its own firer.
        return row['status'] != 'unknown'
    return _owner_is_live(int(row['pid']), row['process_started_at'])


def execution_owner_live(execution_id: str, job_id: str) -> bool:
    """True while the attempt's own firer (this process included) can still finish it, so receipt
    recovery must not act for it: no output re-save, no job mark, no ledger write."""
    with _transaction() as conn:
        row = _recoverable_row(conn, execution_id, job_id)
    return row is not None and _row_owner_live(row)


def mark_deferred_execution(execution_id: str) -> bool:
    """Mark an attach-lost attempt settled by occurrence deferral, without booking a run result."""
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET delivery_outcome='deferred'
               WHERE id=? AND body_phase='attach_lost' AND status IN ('failed','unknown')
                 AND (delivery_outcome IS NULL OR delivery_outcome='deferred')""",
            (str(execution_id),),
        )
    return cur.rowcount == 1


def settle_delivery_outcome(execution_id: str, outcome: str) -> bool:
    """Replace a terminal attempt's ``queued`` delivery outcome with the drain's real one.

    The only post-terminal rewrite the ledger allows: the attempt's status is untouched and
    only a ``queued`` handoff can settle, so a replay or a late caller is a no-op.
    """
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET delivery_outcome=?
               WHERE id=? AND delivery_outcome='queued'
                 AND status IN ('completed','failed','unknown','cancelled','missed')""",
            (outcome, execution_id),
        )
    return cur.rowcount == 1


_OWNER_GONE_REASON = (
    "Execution owner process stopped before recording a durable terminal state; "
    "the cause is not known (it may have been stopped by an operator). "
    "Whether side effects ran is unknown."
)
_OWNER_WEDGED_REASON = (
    "Owner process is still alive but the claim outlived the derived stale bound; "
    "treated as wedged (#115692). The process was not terminated; whether side effects "
    "ran is unknown."
)


def settle_unstarted_execution(execution_id: str, job_id: str, error: str) -> None:
    """Close the receipt of a run that never started: a ``claimed`` row never resolves. Best-effort
    so a ledger write cannot mask the failure the caller logs or re-raises."""
    try:
        finish_execution(execution_id, success=False, error=error)
    except (sqlite3.Error, OSError) as record_err:
        logger.error("Job '%s': failed to close execution receipt %s (%s): %s",
                     job_id, execution_id, error, record_err)


def recover_interrupted_executions() -> int:
    """Mark abandoned attempts unknown only for proved-dead owners. Legacy gateway-owned
    live stale claims retain their existing bounded recovery; detached live workers never do."""
    now = _hermes_now().isoformat()
    changed = 0
    recovered: list[dict[str, Any]] = []
    # Derived on the first live-owned row only: the bound reads config, and the idle gateway
    # tick must stay config-free (tests/cron/test_idle_tick_config_skip.py).
    stale_after: Optional[float] = None
    stale_after_resolved = False
    with _transaction() as conn:
        rows = conn.execute(
            """SELECT id, status, process_id, pid, process_started_at,
                      handoff_pending, handoff_started_at, claimed_at, progress_at, owner_kind,
                      body_phase, error
               FROM executions
               WHERE status IN ('claimed','running')"""
        ).fetchall()
        for row in rows:
            if row["process_id"] == _PROCESS_ID:
                continue
            reason = _OWNER_GONE_REASON
            identity = _owner_identity(int(row["pid"]), row["process_started_at"])
            if identity == "ambiguous":
                continue  # PID reuse / unreadable fingerprint is not proof of death.
            if row["owner_kind"] == "detached" and identity == "live":
                continue  # Gateway replacement never terminalizes its live worker.
            if identity == "live":
                # Keep the liveness probe separate from the identity classification. Besides
                # confirming the owner remains live, this gives a worker that is stamping progress
                # during the sweep a chance to win the final compare-and-set below.
                if not _owner_is_live(int(row["pid"]), row["process_started_at"]):
                    continue
                # A live owner is normally a legitimately running job. A worker permanently
                # deadlocked (e.g. futex_wait behind a route/proxy flip, #115692) also passes
                # this check, so a claim SILENT for longer than the derived bound is treated
                # as wedged and released — the external-worker wait loop polls this ledger
                # for a terminal status, so the job can fire again. Silence is measured from
                # the owner's last ``progress_at`` stamp (the run monitor refreshes it while
                # the agent is active), so a healthy multi-hour run is never reclaimed while
                # it is still working. The wedged worker PROCESS is NOT terminated here
                # (leaked until host restart); rows owned by this process (process_id ==
                # _PROCESS_ID, in-process runs) are skipped above and remain out of scope.
                if not stale_after_resolved:
                    stale_after = _live_owner_stale_after_seconds()
                    stale_after_resolved = True
                if (
                    stale_after is None
                    or _stale_age_seconds(row["claimed_at"], row["progress_at"]) <= stale_after
                ):
                    continue
                reason = _OWNER_WEDGED_REASON
            handoff_started_at = row["handoff_started_at"]
            if (
                row["handoff_pending"]
                and handoff_started_at is not None
                and time.time() - float(handoff_started_at)
                < HANDOFF_ADOPTION_GRACE_SECONDS
            ):
                continue
            # The SELECT ran outside a write transaction and the liveness probe takes time: the
            # owner may have stamped progress since, so act only on the snapshot that was judged.
            attach_lost = (row["owner_kind"] == "detached"
                           and row["body_phase"] == "attaching"
                           and not row["error"])
            cur = conn.execute(
                """UPDATE executions
                   SET status='unknown', finished_at=?, error=?,
                       body_phase=CASE WHEN ? THEN 'attach_lost' ELSE body_phase END,
                       handoff_pending=0, handoff_started_at=NULL
                   WHERE id=? AND status=? AND process_id=? AND pid=?
                     AND handoff_pending=?
                     AND handoff_started_at IS ?
                     AND claimed_at=? AND progress_at IS ?""",
                (now, reason, int(attach_lost), row["id"], row["status"], row["process_id"], row["pid"],
                 row["handoff_pending"], row["handoff_started_at"],
                 row["claimed_at"], row["progress_at"]),
            )
            changed += cur.rowcount
            if cur.rowcount:
                record = _fetch(conn, row["id"])
                if record is not None:
                    recovered.append(record)
        if changed:
            _prune_unlocked(conn, keep_ids=(record["id"] for record in recovered))
    for record in recovered:
        _emit_execution_state(record)
    return changed


def terminalize_dead_owner(execution_id: str, *, reason: str) -> bool:
    """Record one attempt as ``unknown`` with a cause this process actually observed.

    ``recover_interrupted_executions`` sweeps every attempt whose owner is provably
    dead, and knows nothing but that absence — so all it can write is
    ``_OWNER_GONE_REASON``, which asserts a scheduler restart. A waiter that held the
    worker's ``Popen`` knows more: the owner was that external worker, and it exited
    with a known status. Without this, a manual run whose worker dies is filed as
    "Scheduler restarted ..." (a restart that never happened) and, because the sweep
    leaves the row terminal, the waiter reports success and never records the run —
    the job's ``fire_claim`` then blocks the next manual fire for the whole lease
    (#128509).

    The attempt stays ``unknown``, not ``failed``: whether side effects ran is still
    unknown. Only the CAUSE becomes truthful. Returns False — leaving the caller to
    fall back to the generic sweep — when the row is absent, already terminal, owned by
    this process, inside the handoff adoption grace, or owned by a live process: a
    worker that is still running must never be terminalized out from under itself.
    """
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        row = conn.execute(
            """SELECT id, status, process_id, pid, process_started_at,
                      handoff_pending, handoff_started_at, owner_kind, body_phase, error
               FROM executions WHERE id=?""",
            (execution_id,),
        ).fetchone()
        if row is None or row["status"] not in ("claimed", "running"):
            return False
        if row["process_id"] == _PROCESS_ID:
            return False
        if _owner_is_live(int(row["pid"]), row["process_started_at"]):
            return False
        handoff_started_at = row["handoff_started_at"]
        if (
            row["handoff_pending"]
            and handoff_started_at is not None
            and time.time() - float(handoff_started_at) < HANDOFF_ADOPTION_GRACE_SECONDS
        ):
            return False
        attach_lost = (row["owner_kind"] == "detached"
                       and row["body_phase"] == "attaching"
                       and not row["error"])
        cur = conn.execute(
            """UPDATE executions
               SET status='unknown', finished_at=?, error=?,
                   body_phase=CASE WHEN ? THEN 'attach_lost' ELSE body_phase END,
                   handoff_pending=0, handoff_started_at=NULL
               WHERE id=? AND status=? AND process_id=? AND pid=?""",
            (now, reason, int(attach_lost), row["id"], row["status"], row["process_id"], row["pid"]),
        )
        if cur.rowcount != 1:
            return False
        record = _fetch(conn, execution_id)
        _prune_unlocked(conn, keep_ids=(execution_id,))
    _emit_execution_state(record)
    return True


def give_up_execution(execution_id: str, *, reason: str) -> bool:
    """The firer itself gave up on its in-flight attempt (``CronExecutionUnknown``): record it
    ``unknown`` now, owner-fenced to this process, instead of leaving it ``running`` until a
    restart's dead-owner sweep. Receipt recovery never acts for a same-process running row, so
    the owner's later terminal receipt can settle it only once it is marked given up."""
    now = _hermes_now().isoformat()
    with _transaction() as conn:
        cur = conn.execute(
            """UPDATE executions SET status='unknown', finished_at=?, error=?,
                   handoff_pending=0, handoff_started_at=NULL
               WHERE id=? AND status IN ('claimed','running') AND process_id=? AND pid=?""",
            (now, reason, str(execution_id), _PROCESS_ID, os.getpid()))
        if cur.rowcount != 1:
            return False
        record = _fetch(conn, str(execution_id))
        _prune_unlocked(conn, keep_ids=(execution_id,))
    _emit_execution_state(record)
    return True


def list_executions(
    *, job_id: Optional[str] = None, limit: int = 50, before_claimed_at: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return indexed, newest-first execution history with cursor pagination."""
    clauses: list[str] = []
    params: list[Any] = []
    if job_id is not None:
        clauses.append("job_id=?")
        params.append(str(job_id))
    if before_claimed_at is not None:
        # Same (instant, text) key as the ORDER BY, so a page never skips or repeats a row.
        clauses.append("(julianday(claimed_at), claimed_at) < (julianday(?), ?)")
        params.extend([str(before_claimed_at)] * 2)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    # Stamps carry the local offset, which changes at DST and on a timezone change, so text order
    # is not time order. julianday() compares instants (ms); the text breaks same-ms ties.
    with _transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM executions" + where
            + " ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


# SQL transition table: each target group lists its allowed source states.
# unknown(provisional=0) can only advance to a known terminal receipt;
# delivered/failed/suppressed are final. The predicate observes current SQLite
# state atomically with the write, not an earlier queue read.
_DELIVERY_STATUS_TRANSITION = """CASE ?
     WHEN 'pending' THEN delivery_status IS NULL OR delivery_status='pending'
          OR (delivery_status='unknown' AND delivery_status_provisional=1)
     WHEN 'delivering' THEN delivery_status IS NULL
          OR delivery_status IN ('pending','delivering')
          OR (delivery_status='unknown' AND delivery_status_provisional=1)
     WHEN 'unknown' THEN delivery_status IS NULL
          OR delivery_status IN ('pending','delivering')
          OR (delivery_status='unknown' AND delivery_status_provisional=1)
     WHEN 'delivered' THEN delivery_status IS NULL
          OR delivery_status IN ('pending','delivering','unknown')
     WHEN 'failed' THEN delivery_status IS NULL
          OR delivery_status IN ('pending','delivering','unknown')
     WHEN 'suppressed' THEN delivery_status IS NULL
          OR delivery_status IN ('pending','delivering','unknown')
     ELSE 0 END"""
_DELIVERY_STATUS_UPDATE = """UPDATE executions
   SET delivery_status=?, delivery_status_provisional=0
   WHERE id=? AND """ + _DELIVERY_STATUS_TRANSITION
_DELIVERY_STATUSES = frozenset(("pending", "delivering", "unknown", "delivered", "failed", "suppressed"))


def _project_delivery_statuses(conn: sqlite3.Connection, rows: Iterable[tuple[str, str]]) -> None:
    """Project (status, execution_id) pairs through the same atomic transition table."""
    parameters = []
    for status, execution_id in rows:
        if status not in _DELIVERY_STATUSES:
            raise ValueError("invalid cron delivery status")
        parameters.append((status, execution_id, status))
    conn.executemany(_DELIVERY_STATUS_UPDATE, parameters)


def record_delivery_outcome(
    execution_id: str, outcome: str, *, resolve_provisional_status: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Classify an already committed detached result once, without reopening its result fence.

    The same process/PID that committed the result owns this write; a replacement
    gateway or watchdog cannot classify someone else's execution. A queue receipt
    may have projected in the meantime, so only provisional unknown is resolved.
    """
    if not outcome:
        raise ValueError("cron delivery outcome must be nonempty")
    if resolve_provisional_status is not None and resolve_provisional_status not in (
        "delivered", "failed", "suppressed"
    ):
        raise ValueError("provisional delivery resolution must be terminal")
    eligible = (
        "delivery_status='unknown' AND delivery_status_provisional=1 AND ("
        + _DELIVERY_STATUS_TRANSITION + ")"
    )
    with _transaction() as conn:
        # The outcome and optional status resolution are one conditional SQLite
        # write. Reuse the receipt transition predicate, never overwrite a queue
        # projection, and do not emit twice on an idempotent retry.
        cur = conn.execute(
            "UPDATE executions SET delivery_outcome=?, "
            "delivery_status=CASE WHEN ? IS NOT NULL AND " + eligible +
            " THEN ? ELSE delivery_status END, "
            "delivery_status_provisional=CASE WHEN ? IS NOT NULL AND " + eligible +
            " THEN 0 ELSE delivery_status_provisional END "
            "WHERE id=? AND owner_kind='detached' AND status IN ('completed','failed') "
            "AND process_id=? AND pid=? AND delivery_outcome IS NULL",
            (outcome, resolve_provisional_status, resolve_provisional_status,
             resolve_provisional_status, resolve_provisional_status,
             resolve_provisional_status, execution_id, _PROCESS_ID, os.getpid()),
        )
        if cur.rowcount != 1:
            return None
        record = _fetch(conn, execution_id)
    _emit_execution_state(record, delivery_outcome=outcome)
    return record


def record_delivery_status(execution_id: str, status: str) -> None:
    """Delivery can finish after the worker's immutable terminal run result."""
    with _transaction() as conn:
        _project_delivery_statuses(conn, [(status, execution_id)])
        outcome = {
            "delivered": "delivered", "failed": "failed", "suppressed": "suppressed",
            "unknown": "unknown",
        }.get(status)
        if outcome is not None:
            conn.execute(
                "UPDATE executions SET delivery_outcome=? WHERE id=? "
                "AND (delivery_outcome IS NULL OR delivery_outcome='queued')",
                (outcome, str(execution_id)),
            )


def get_execution(execution_id: str) -> Optional[dict[str, Any]]:
    """Return one exact execution attempt, or ``None`` when it is absent."""
    with _transaction() as conn:
        row = conn.execute(
            "SELECT * FROM executions WHERE id=?",
            (str(execution_id),),
        ).fetchone()
    return dict(row) if row is not None else None


def latest_execution(job_id: str) -> Optional[dict[str, Any]]:
    rows = list_executions(job_id=job_id, limit=1)
    return rows[0] if rows else None


def live_inflight_execution(job_id: str) -> Optional[dict[str, Any]]:
    """The job's latest attempt while it is still claimed/running under a LIVE owner, else ``None``.

    This is scheduler OWNERSHIP, not recent activity: a run inside a long tool call writes no
    heartbeat yet stays owned, while a run whose process died (watchdog kill, crash) does not.
    Read-only — unlike ``recover_interrupted_executions`` it never rewrites a row.
    """
    # A ``missed`` row is the due scan's note about skipped slots, not an attempt: one booked while
    # a long run is still live (machine slept through its next slots) must not hide that run.
    with _transaction() as conn:
        row = conn.execute(
            """SELECT * FROM executions WHERE job_id=? AND status != 'missed'
               ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT 1""",
            (job_id,),
        ).fetchone()
    record = dict(row) if row is not None else None
    if not record or record.get("status") not in ("claimed", "running"):
        return None
    if not _owner_is_live(int(record["pid"]), record.get("process_started_at")):
        return None
    return record


def cancellable_execution(job_id: str) -> Optional[dict[str, Any]]:
    """The job's newest claimed/running attempt under a LIVE owner, even when it is not the latest row.

    A Run-now refused while a run is live books its own newer ``failed`` row ("Fire claim was not
    acquired"), so ``live_inflight_execution`` (latest row only) would call the live run idle and a
    cancel would never reach it.
    """
    return live_executions([job_id]).get(str(job_id))


def live_executions(job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Each job's newest claimed/running attempt under a live owner, in one query (see
    ``cancellable_execution``). The job list carries it as ``live_execution`` so a Stop button
    still finds a run that a refused Run-now's newer row hides from ``latest_execution``."""
    clean = [str(job_id) for job_id in dict.fromkeys(job_ids) if job_id]
    if not clean:
        return {}
    placeholders = ",".join("?" for _ in clean)
    with _transaction() as conn:
        rows = conn.execute(
            f"""SELECT * FROM executions WHERE job_id IN ({placeholders}) AND status IN ('claimed', 'running')
               ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC""",
            clean,
        ).fetchall()
    live: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["job_id"] not in live and _row_owner_live(row):
            live[row["job_id"]] = dict(row)
    return live


def latest_executions(job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Load latest execution for many jobs in one query."""
    clean = [str(job_id) for job_id in dict.fromkeys(job_ids) if job_id]
    if not clean:
        return {}
    placeholders = ",".join("?" for _ in clean)
    # One windowed sort: a per-row correlated ORDER BY julianday() cannot use the index and
    # grows quadratically with history (~90 ms at 1000 rows).
    with _transaction() as conn:
        rows = conn.execute(
            f"""SELECT e.* FROM executions e WHERE e.id IN (
                  SELECT id FROM (
                    SELECT id, ROW_NUMBER() OVER (
                             PARTITION BY job_id
                             ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC
                           ) AS rn
                    FROM executions WHERE job_id IN ({placeholders}))
                  WHERE rn=1)""",
            clean,
        ).fetchall()
    return {row["job_id"]: dict(row) for row in rows}
