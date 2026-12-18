"""The delivery-obligation verbs of the SQLite ``CoordinationRepository``: the ``delivery_obligations`` rows of the
bound profile's ``state.db``, each verb one transaction on the store's writer.

The ledger creates its own table: before a verb's transaction, the table step runs on the store's writer outside any
transaction, once per writer connection. The sweeps take the owner probe as data and claim each row guarded on its
previous owner stamp. Every row carries the resume owner of the turn it answers (``resume_*`` and
``supervisor_checkin``), handed back on each claim."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from typing import Any, Callable, Optional, TypeVar

from persistence.authority.coordination import (
    OBLIGATION_FLOOD_MARKER, OBLIGATION_MAX_ATTEMPTS, OBLIGATION_MAX_ROWS, OBLIGATION_RECONNECTED_MARKER,
    OBLIGATION_RETENTION_SECONDS, OBLIGATION_STALE_AFTER_SECONDS, ClaimedObligation, FailedObligationRow,
    ObligationResume, OwnerStamp, RecordedOwner, RetryCandidate, RetryDue, flood_not_before, is_flood_error,
)
from sqlite_support import add_column_if_missing

from .._backend import translated

__all__ = ["LEDGER_PATIENCE_S", "DeliveryObligationVerbs"]

T = TypeVar("T")

# The lock wait, in seconds, of every write and read on the obligations table.
LEDGER_PATIENCE_S = 10.0


# Columns added after the table first shipped, each added to a table that predates it.
_LATER_COLUMNS = (
    ("adapter_profile", "adapter_profile TEXT"),
    ("routing_metadata", "routing_metadata TEXT"),
    ("resume_marker_session_id", "resume_marker_session_id TEXT"),
    ("resume_marker_token", "resume_marker_token TEXT"),
    ("resume_marker_marked_at", "resume_marker_marked_at TEXT"),
    ("resume_turn_id", "resume_turn_id TEXT"),
    ("supervisor_checkin", "supervisor_checkin INTEGER NOT NULL DEFAULT 0"),
)

# The resume-owner columns as every sweep selects them, after the row's own columns.
_RESUME_COLUMNS = ("resume_marker_session_id, resume_marker_token, resume_marker_marked_at, resume_turn_id, "
                   "supervisor_checkin")


# Creates the obligations table and adds the later columns to a table that predates them.
def _ensure_obligations_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS delivery_obligations (
            obligation_id TEXT PRIMARY KEY,
            session_key TEXT NOT NULL,
            platform TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            thread_id TEXT,
            content TEXT NOT NULL,
            state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            last_error TEXT,
            adapter_profile TEXT,
            routing_metadata TEXT,
            resume_marker_session_id TEXT,
            resume_marker_token TEXT,
            resume_marker_marked_at TEXT,
            resume_turn_id TEXT,
            supervisor_checkin INTEGER NOT NULL DEFAULT 0
        )"""
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(delivery_obligations)")}
    for name, definition in _LATER_COLUMNS:
        if name not in columns:
            add_column_if_missing(conn, "delivery_obligations", name, definition)


def _resume(marker_session_id, marker_token, marker_marked_at, turn_id, supervisor_checkin) -> ObligationResume:
    return ObligationResume(marker_session_id=marker_session_id, marker_token=marker_token,
                            marker_marked_at=marker_marked_at, turn_id=turn_id,
                            supervisor_checkin=bool(supervisor_checkin))


def _resume_values(resume: ObligationResume) -> tuple:
    return (resume.marker_session_id, resume.marker_token, resume.marker_marked_at, resume.turn_id,
            int(resume.supervisor_checkin))


# Drops settled rows past retention, then the oldest rows over the row cap, settled ones first.
def _prune_unlocked(conn, now: float) -> None:
    """Retention DELETEs on the caller's open connection; must run inside the caller's transaction."""
    conn.execute(
        """DELETE FROM delivery_obligations
           WHERE state IN ('delivered', 'abandoned') AND updated_at < ?""", (now - OBLIGATION_RETENTION_SECONDS,))
    total = conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0]
    if total > OBLIGATION_MAX_ROWS:
        conn.execute(
            """DELETE FROM delivery_obligations WHERE obligation_id IN (
                 SELECT obligation_id FROM delivery_obligations
                 ORDER BY CASE state
                            WHEN 'delivered' THEN 0
                            WHEN 'abandoned' THEN 1
                            ELSE 2
                          END, updated_at ASC
                 LIMIT ?)""", (total - OBLIGATION_MAX_ROWS,))


def _claimed_row(oid, session_key, platform, chat_id, thread_id, content, attempts, profile, *,
                 needs_marker: bool, runtime: bool = False, flood: bool = False,
                 last_error: Optional[str] = None, resume: ObligationResume = ObligationResume(), routing_metadata: Optional[str] = None) -> ClaimedObligation:
    """A claimed row for redelivery. A marked row names its own cause: ``flood`` gets the flood marker at boot or at
    runtime, a ``runtime`` reconnect replay the reconnect marker, and a boot-recovered crash the caller's restart
    marker default (``marker`` None). ``last_error`` is the row's pre-claim error."""
    marker = OBLIGATION_FLOOD_MARKER if flood else (OBLIGATION_RECONNECTED_MARKER if runtime else None)
    return ClaimedObligation(
        obligation_id=oid, session_key=session_key, platform=platform, chat_id=chat_id, thread_id=thread_id,
        content=content, needs_marker=needs_marker, marker=marker if needs_marker and marker else None,
        profile=profile, runtime_recovery=runtime, last_error=last_error or None, attempts=attempts + 1, resume=resume, routing_metadata=routing_metadata)


def _expected_profile(profile: Optional[str]) -> str:
    return "default" if not profile or profile == "default" else str(profile)


class DeliveryObligationVerbs:
    """The obligation verbs; the host class provides ``_ledger_write``, ``_ledger_read``, ``_ledger_probe_read`` and ``_ledger_setup``."""

    _ledger_write: Callable[..., Any]
    _ledger_read: Callable[..., Any]
    _ledger_probe_read: Callable[..., Any]
    _ledger_setup: Callable[..., Any]

    def _obligation_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """``fn(conn)`` through ``_ledger_write``, after the table step."""
        self._ledger_setup(_ensure_obligations_table, strict_startup=True)
        return self._ledger_write(fn, strict_startup=True)

    def _obligation_read(self, read: Callable[[sqlite3.Connection], T]) -> T:
        """``read(conn)`` through ``_ledger_read``, after the table step."""
        self._ledger_setup(_ensure_obligations_table, strict_startup=True)
        return self._ledger_read(read, strict_startup=True)

    # Records a pending obligation owned by ``owner``, replacing a row with the same id, then prunes.
    def record_delivery_obligation(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                   thread_id: Optional[str], content: str, adapter_profile: Optional[str] = None,
                                   owner: OwnerStamp, resume: ObligationResume = ObligationResume(), routing_metadata: Optional[str] = None) -> None:
        now, (pid, started) = time.time(), (owner.pid, owner.started_at)
        def _do(conn):
            conn.execute(
                f"""INSERT OR REPLACE INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id,
                    content, state, attempts, created_at, updated_at,
                    owner_pid, owner_started_at, adapter_profile, routing_metadata, {_RESUME_COLUMNS})
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (obligation_id, session_key, platform, str(chat_id), str(thread_id) if thread_id else None,
                 content, now, now, pid, started, str(adapter_profile).strip() if adapter_profile else "default",
                 routing_metadata, *_resume_values(resume)))
            _prune_unlocked(conn, now)
        with translated():
            self._obligation_write(_do)

    def record_crash_left_reply(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                thread_id: Optional[str], content: str, since: float,
                                adapter_profile: Optional[str] = None, resume: ObligationResume = ObligationResume(),
                                part: bool = False, boundary: bool = False) -> None:
        """Adopt a reply a killed process persisted but never ledgered: unowned and ``attempting`` (``pending`` for a
        never-streamed ``boundary`` notice), a no-op when the same reply was ledgered since ``since``. A ``part`` is
        keyed by its own id only, since another part may share its body."""
        now = time.time()
        insert = f"""INSERT OR IGNORE INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id,
                    content, state, attempts, created_at, updated_at,
                    owner_pid, owner_started_at, adapter_profile, {_RESUME_COLUMNS})
                   SELECT ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?"""
        values = (obligation_id, session_key, platform, str(chat_id), str(thread_id) if thread_id else None,
                  content, "pending" if boundary else "attempting", now, now,
                  str(adapter_profile).strip() if adapter_profile else "default", *_resume_values(resume))
        def _do(conn):
            if part:
                conn.execute(insert, values)
                return
            conn.execute(
                insert + """
                   WHERE NOT EXISTS (SELECT 1 FROM delivery_obligations
                                     WHERE session_key = ? AND content = ? AND created_at >= ?)""",
                (*values, session_key, content, since))
        with translated():
            self._obligation_write(_do)

    # Sets one row's state and error whatever its owner; the error keeps its first 500 characters.
    def _update_state(self, obligation_id: str, state: str, error: str = "") -> None:
        def _do(conn):
            conn.execute(
                """UPDATE delivery_obligations
                   SET state=?, updated_at=?, last_error=?
                   WHERE obligation_id=?""",
                (state, time.time(), error[:500] if error else None, obligation_id))
        with translated():
            self._obligation_write(_do)

    def mark_obligation_attempting(self, *, obligation_id: str) -> None:
        self._update_state(obligation_id, "attempting")

    def mark_obligation_delivered(self, *, obligation_id: str, error: str = '') -> None:
        self._update_state(obligation_id, "delivered", error=error)

    def mark_obligation_abandoned(self, *, obligation_id: str, error: str = '') -> None:
        self._update_state(obligation_id, "abandoned", error=error)

    def mark_obligation_failed(self, *, obligation_id: str, error: str = '') -> None:
        self._update_state(obligation_id, "failed", error=error)

    def release_runtime_obligation_claim(self, *, obligation_id: str, error: str = '', owner: OwnerStamp) -> bool:
        """Return an unsent runtime claim to ``failed`` without spending an attempt, fail-closed to the exact
        process instance and ``attempting`` state."""
        pid, started = owner.pid, owner.started_at
        if started is None:
            return False
        def _do(conn):
            cursor = conn.execute(
                """UPDATE delivery_obligations
                   SET state='failed', attempts=CASE
                           WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                       updated_at=?, last_error=?
                   WHERE obligation_id=? AND state='attempting'
                     AND owner_pid IS ? AND owner_started_at IS ?""",
                (time.time(), error[:500] if error else None, obligation_id, pid, started))
            return bool(cursor.rowcount)
        with translated():
            return self._obligation_write(_do)

    # The caller probes owner liveness and passes the dead owners as ``dead_owners``.
    def sweep_recoverable_obligations(self, *, now: Optional[float] = None,
                                      deliverable_platforms: Optional[frozenset[str]] = None,
                                      deliverable_targets: Optional[frozenset[tuple[str, str]]] = None,
                                      owner: OwnerStamp,
                                      dead_owners: frozenset[RecordedOwner]) -> tuple[ClaimedObligation, ...]:
        """Claim undelivered rows of dead owners in recorded order: each claim re-stamps the owner, moves the row to
        ``attempting`` and spends an attempt, guarded on the previous owner stamp. Exhausted or stale rows become
        ``abandoned``; a flood row inside its wait is adopted without spending an attempt; rows of a platform or
        target the caller cannot send on are left alone."""
        now, (pid, started) = now if now is not None else time.time(), (owner.pid, owner.started_at)
        def _do(conn):
            claimed: list[ClaimedObligation] = []
            rows = conn.execute(
                f"""SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, state, attempts, created_at,
                          owner_pid, owner_started_at, adapter_profile, last_error, updated_at, routing_metadata, {_RESUME_COLUMNS}
                   FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')
                   ORDER BY created_at, rowid"""
            ).fetchall()
            for (oid, session_key, platform, chat_id, thread_id, content, state, attempts, created_at,
                 owner_pid, owner_started_at, adapter_profile, last_error, updated_at, routing_metadata, *resume_cols) in rows:
                if RecordedOwner(pid=owner_pid, started_at=owner_started_at) not in dead_owners:
                    continue  # a live gateway still owns this row
                if attempts >= OBLIGATION_MAX_ATTEMPTS or (now - created_at) > OBLIGATION_STALE_AFTER_SECONDS:
                    conn.execute(
                        """UPDATE delivery_obligations
                           SET state='abandoned', updated_at=? WHERE obligation_id=?""", (now, oid))
                    continue
                if ((deliverable_platforms is not None and platform not in deliverable_platforms)
                        or (deliverable_targets is not None
                            and (platform, adapter_profile) not in deliverable_targets)):
                    continue  # no adapter this boot: claiming would spend an attempt on a no-op
                resume = _resume(*resume_cols)
                flood_row = state == "failed" and is_flood_error(last_error)
                if flood_row and now < flood_not_before(updated_at, last_error):
                    # Still inside the platform's wait: adopt the dead owner's row without spending an attempt.
                    cursor = conn.execute(
                        """UPDATE delivery_obligations
                           SET owner_pid=?, owner_started_at=?,
                               adapter_profile=COALESCE(adapter_profile, 'default')
                           WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                        (pid, started, oid, owner_pid, owner_pid))
                    if cursor.rowcount:
                        claimed.append(ClaimedObligation(
                            obligation_id=oid, session_key=session_key, platform=platform, chat_id=chat_id,
                            thread_id=thread_id, content=content, profile=adapter_profile or "default",
                            attempts=attempts, last_error=last_error or None, adopted=True,
                            not_before=flood_not_before(updated_at, last_error), resume=resume, routing_metadata=routing_metadata))
                    continue
                # Every claim starts a send, so the row leaves 'pending'/'failed' for 'attempting' in the same CAS; a
                # claimed flood row also drops its stale refusal.
                cursor = conn.execute(
                    """UPDATE delivery_obligations
                       SET owner_pid=?, owner_started_at=?, attempts=attempts+1, updated_at=?,
                           adapter_profile=COALESCE(adapter_profile, 'default'), state='attempting',
                           last_error=CASE WHEN ? THEN NULL ELSE last_error END
                       WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                    (pid, started, now, 1 if flood_row else 0, oid, owner_pid, owner_pid))
                if cursor.rowcount:
                    # A never-claimed pending row was never sent: redeliver plainly; anything else carries a marker.
                    claimed.append(_claimed_row(oid, session_key, platform, chat_id, thread_id, content, attempts,
                                                adapter_profile or "default",
                                                needs_marker=state != "pending" or attempts > 0, flood=flood_row,
                                                resume=resume,
                                                last_error=last_error,
                                                routing_metadata=routing_metadata))
            return tuple(claimed)
        with translated():
            return self._obligation_write(_do)

    # The caller computes each row's deadline and passes it in ``due`` (and the rows to give up on in ``abandon``); a
    # row is touched only while it is as the candidate read saw it.
    def sweep_failed_obligations_for_runtime(self, platform: str, *, now: Optional[float] = None,
                                             profile: Optional[str] = None, owner: OwnerStamp,
                                             due: Sequence[RetryDue], abandon: Sequence[RetryCandidate] = (),
                                             hold_attempting_seconds: Optional[float] = None,
                                             ) -> tuple[ClaimedObligation, ...]:
        """Claim this process's failed rows that are due for another send, for one adapter: only rows stamped to
        this exact process instance and profile, every update guarded by the prior owner stamp and ``failed``
        state. Claimed rows always carry a marker: the reconnect one, or the flood one. With
        ``hold_attempting_seconds`` one chat's rows leave in the order they were recorded: a row waits while an
        earlier row of this process for its chat is in flight (for at most that long) or will retry soon."""
        now, (pid, started) = now if now is not None else time.time(), (owner.pid, owner.started_at)
        if started is None:  # PID alone cannot tell this process from a stale row left after PID reuse
            return ()
        expected_profile = _expected_profile(profile)
        ordered = hold_attempting_seconds is not None
        def _do(conn):
            claimed: list[ClaimedObligation] = []
            states = "('pending', 'attempting', 'failed')" if ordered else "('failed')"
            rows = conn.execute(
                f"""SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, attempts, created_at, owner_pid,
                          owner_started_at, last_error, adapter_profile, updated_at, state, routing_metadata, {_RESUME_COLUMNS}
                   FROM delivery_obligations
                   WHERE state IN {states} AND platform=?
                   ORDER BY created_at, rowid""", (platform,)).fetchall()

            def mine(row) -> bool:
                # Exact process-start matching prevents PID reuse from stealing work.
                return row[11] == expected_profile and row[8] == pid and row[9] == started

            def unchanged(row, item) -> bool:
                return row[13] == "failed" and (row[12], row[10], row[6]) == (item.updated_at, item.last_error,
                                                                               item.attempts)

            def owner_guard(row):
                return (now, row[0], row[8], row[9])

            current = {row[0]: row for row in rows}
            for item in abandon:
                row = current.get(item.obligation_id)
                if row is not None and mine(row) and unchanged(row, item):
                    conn.execute(
                        """UPDATE delivery_obligations
                           SET state='abandoned', updated_at=?
                           WHERE obligation_id=? AND state='failed'
                             AND owner_pid IS ? AND owner_started_at IS ?""", owner_guard(row))
                    current.pop(item.obligation_id)
            due_by_id = {item.obligation_id: item for item in due}
            if ordered:
                walk = [(row, due_by_id.get(row[0])) for row in rows if row[0] in current]
            else:
                walk = [(current[item.obligation_id], item) for item in due if item.obligation_id in current]
            held_chats: set = set()
            for row, item in walk:
                (oid, session_key, row_platform, chat_id, thread_id, content, attempts, created_at,
                 _owner_pid, _owner_started_at, last_error, adapter_profile, updated_at, state, routing_metadata, *resume_cols) = row
                if not mine(row):
                    continue  # another bot identity or process: its own order, its own sweep
                chat_key = (chat_id, thread_id)
                if chat_key in held_chats:
                    continue
                if state != "failed":
                    if state == "attempting" and now - (updated_at or 0) < hold_attempting_seconds:
                        held_chats.add(chat_key)  # this process is sending it right now
                    continue
                if item is None or not unchanged(row, item):
                    continue  # parked for boot recovery, dead, or changed since the candidate read: never holds
                if attempts >= OBLIGATION_MAX_ATTEMPTS or (now - created_at) > OBLIGATION_STALE_AFTER_SECONDS:
                    conn.execute(
                        """UPDATE delivery_obligations
                           SET state='abandoned', updated_at=?
                           WHERE obligation_id=? AND state='failed'
                             AND owner_pid IS ? AND owner_started_at IS ?""", owner_guard(row))
                    continue
                if now < item.not_before:
                    if ordered:
                        held_chats.add(chat_key)
                    continue  # the platform's wait or the backoff has not passed
                # The claim clears the stale error: this is a fresh attempt.
                cursor = conn.execute(
                    """UPDATE delivery_obligations
                       SET state='attempting', attempts=attempts+1, updated_at=?, last_error=NULL
                       WHERE obligation_id=? AND state='failed'
                         AND owner_pid IS ? AND owner_started_at IS ?""", owner_guard(row))
                if cursor.rowcount:
                    claimed.append(_claimed_row(oid, session_key, row_platform, chat_id, thread_id, content,
                                                attempts, adapter_profile, needs_marker=True, runtime=True,
                                                flood=is_flood_error(last_error), last_error=last_error,
                                                resume=_resume(*resume_cols),
                                                routing_metadata=routing_metadata))
            return tuple(claimed)
        with translated():
            return self._obligation_write(_do)

    # How many rows of each content a session recorded since a moment, any state.
    def list_obligation_contents_since(self, *, session_key: str, since: float) -> tuple[str, ...]:
        def _read(conn):
            return conn.execute(
                "SELECT content FROM delivery_obligations WHERE session_key = ? AND created_at >= ?",
                (session_key, since)).fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return tuple(content for (content,) in rows)

    # The read behind the retry schedule; the caller aggregates it per adapter.
    def list_owned_failed_obligations(self, *, owner: OwnerStamp) -> tuple[FailedObligationRow, ...]:
        pid, started = owner.pid, owner.started_at
        if started is None:
            return ()
        def _read(conn):
            return conn.execute(
                """SELECT platform, adapter_profile, updated_at, last_error, attempts, created_at
                   FROM delivery_obligations
                   WHERE state='failed' AND owner_pid IS ? AND owner_started_at IS ?""", (pid, started)).fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return tuple(FailedObligationRow(platform=platform, adapter_profile=adapter_profile, updated_at=updated_at,
                                         last_error=last_error, attempts=attempts, created_at=created_at)
                     for platform, adapter_profile, updated_at, last_error, attempts, created_at in rows)

    # The owner stamps of rows still awaiting delivery: pending, attempting or failed.
    def list_obligation_owners(self) -> frozenset[RecordedOwner]:
        def _read(conn):
            return conn.execute(
                """SELECT DISTINCT owner_pid, owner_started_at
                   FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')""").fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return frozenset(RecordedOwner(pid=pid, started_at=started) for pid, started in rows)

    # The candidate read of ``sweep_failed_obligations_for_runtime``, kept to this process instance and profile.
    def list_runtime_retry_candidates(self, platform: str, *, profile: Optional[str] = None,
                                      owner: OwnerStamp) -> tuple[RetryCandidate, ...]:
        pid, started = owner.pid, owner.started_at
        if started is None:
            return ()
        expected_profile = _expected_profile(profile)
        def _read(conn):
            return conn.execute(
                """SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, attempts, created_at, owner_pid,
                          owner_started_at, last_error, adapter_profile, updated_at
                   FROM delivery_obligations
                   WHERE state='failed' AND platform=?""", (platform,)).fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return tuple(RetryCandidate(obligation_id=oid, updated_at=updated_at, last_error=last_error, attempts=attempts)
                     for (oid, _session_key, _platform, _chat_id, _thread_id, _content, attempts, _created_at,
                          owner_pid, owner_started_at, last_error, adapter_profile, updated_at) in rows
                     if adapter_profile == expected_profile and owner_pid == pid and owner_started_at == started)

    # Non-creating probe read: sessions with an undelivered obligation, keeping the handle's own lock wait.
    def list_pending_obligation_sessions(self) -> frozenset[str]:
        def _read(conn):
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_obligations'"
            ).fetchone():
                return ()
            return conn.execute(
                """SELECT DISTINCT session_key FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')""").fetchall()
        with translated():
            rows = self._ledger_probe_read(_read)
        return frozenset(key for (key,) in rows)
