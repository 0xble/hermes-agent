"""The gateway's automation retry clock and producer acknowledgements on the store's own transactions.

A proven pre-execution refusal keeps its admission in the FIFO: only its bounded backoff clock lives in
``state_meta`` (``automation_refusal:<admission_id>``), never a second copy of the input. A parked goal's wait is
acknowledged in the same write that admits its continuation. A detached cron executor's captured result is adopted
under the new epoch before it settles.
"""

from __future__ import annotations

import json
import time

from persistence.core.errors import AuthorityRefusal

from ._runtime import _admission, _epoch, _requeue_unstarted_execution, _retire_admission_workers, _row, _session

__all__ = [
    "REFUSAL_PREFIX",
    "acknowledge_goal_wait",
    "adopt_captured",
    "clear_retry_clock",
    "defer_refused",
    "record_retry_stop",
    "refusal_held",
    "retry_view",
    "retry_clock",
    "retry_clock_cleanup_due",
]

REFUSAL_PREFIX = 'automation_refusal:'
_STOP_PREFIX = 'automation_stop:'
_STOP_TTL_S = 7 * 86400

# Clocks no claim can read again: their admission settled (or is gone). A row back in the FIFO (``queued``), under a
# live claim (``started``) or handed to one as a steer, which can return to its FIFO place, keeps its clock.
_ORPHANED = (f"key>'{REFUSAL_PREFIX}' AND key<'{REFUSAL_PREFIX[:-1]};' AND substr(key,{len(REFUSAL_PREFIX) + 1}) NOT IN "
             "(SELECT admission_id FROM session_admissions "
             "WHERE status IN ('queued','started') OR outcome='steering')")


def refusal_held(conn, admission_id) -> bool:
    """True inside a write when this queued admission carries a proven refusal's backoff."""
    return conn.execute('SELECT 1 FROM state_meta WHERE key=?', (REFUSAL_PREFIX + admission_id,)).fetchone() is not None


def retry_clock(holder, *, admission_id) -> dict:
    with holder._read_ctx() as conn:
        row = conn.execute('SELECT value FROM state_meta WHERE key=?', (REFUSAL_PREFIX + admission_id,)).fetchone()
    return json.loads(row[0]) if row else {}


def retry_clock_cleanup_due(holder, *, admission_id) -> bool:
    with holder._read_ctx() as conn:
        return conn.execute(f'SELECT 1 FROM state_meta WHERE key=? OR ({_ORPHANED}) LIMIT 1',
                            (REFUSAL_PREFIX + admission_id,)).fetchone() is not None


def clear_retry_clock(holder, *, epoch, admission_id) -> None:
    def write(conn):
        _epoch(conn, epoch)
        conn.execute(f'DELETE FROM state_meta WHERE key=? OR ({_ORPHANED})', (REFUSAL_PREFIX + admission_id,))
    holder._execute_write(write)


def record_retry_stop(holder, *, epoch, key, stamp) -> None:
    def write(conn):
        _epoch(conn, epoch)
        conn.execute("INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value="
                     "CASE WHEN CAST(value AS REAL) < CAST(excluded.value AS REAL) THEN excluded.value ELSE value END",
                     (_STOP_PREFIX + key, repr(stamp)))
        conn.execute(f"DELETE FROM state_meta WHERE key>'{_STOP_PREFIX}' AND key<'{_STOP_PREFIX[:-1]};' "
                     "AND CAST(value AS REAL) < ?", (stamp - _STOP_TTL_S,))
    holder._execute_write(write)


def retry_view(holder, *, admission_id, keys) -> tuple[dict, dict[str, float]]:
    """One snapshot for the clock and the Stop stamps fencing it."""
    clock = REFUSAL_PREFIX + admission_id
    wanted = [clock, *(_STOP_PREFIX + key for key in keys)]
    with holder._read_ctx() as conn:
        values = dict(conn.execute(f"SELECT key, value FROM state_meta WHERE key IN ({','.join('?' * len(wanted))})",
                                   wanted))
    return json.loads(values.pop(clock, '{}')), {k.removeprefix(_STOP_PREFIX): float(v) for k, v in values.items()}


def defer_refused(holder, *, epoch, admission_id, generation, retried, stop_accepted, exhaustion_due_at=None,
                  since=None, transcript_mark=None) -> bool:
    """Requeue the refused claim with its next backoff (True); False, writing only the cleared clock, when
    ``stop_accepted()`` answers True inside the write, so a Stop that lands while the write waits is honored."""
    def write(conn):
        _epoch(conn, epoch)
        current = _admission(conn, admission_id)
        if (retried and current['status'] == 'queued' and current['owner_epoch'] is None
                and current['generation'] is None and refusal_held(conn, admission_id)):
            return True
        if (current['status'] != 'started' or current['owner_epoch'] != epoch
                or current['generation'] != generation):
            raise AuthorityRefusal('stale_generation')
        if stop_accepted():
            conn.execute('DELETE FROM state_meta WHERE key=?', (REFUSAL_PREFIX + admission_id,))
            return False
        members = _requeue_unstarted_execution(conn, current, owner_epoch=None)
        old = conn.execute('SELECT value FROM state_meta WHERE key=?', (REFUSAL_PREFIX + admission_id,)).fetchone()
        prior = json.loads(old[0]) if old else {}
        now = time.time()
        attempt = int(prior.get('attempt', 0)) + 1
        if exhaustion_due_at is None:
            attempt = min(4, attempt)
            state = {'attempt': attempt, 'due_at': now + min(60.0, 10.0 * 2 ** (attempt - 1))}
        else:
            from ._admission_store import _archive_unstarted_turn
            state = {'attempt': attempt, 'due_at': exhaustion_due_at}
            if type(transcript_mark) is int:
                _archive_unstarted_turn(conn, current['target_session_id'], transcript_mark)
        if exhaustion_due_at is not None or prior.get('exhausted'):
            state.update(exhausted=True, since=prior.get('since', since if since is not None else now))
        # A cancelled head must not let another receipt shed this attempt's backoff.
        value = json.dumps(state)
        conn.executemany('INSERT INTO state_meta(key,value) VALUES(?,?) '
                         'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         ((REFUSAL_PREFIX + member, value) for member in members))
        return True
    return holder._execute_write(write)


def adopt_captured(holder, *, epoch, admission_id, generation) -> dict | None:
    def write(conn):
        _epoch(conn, epoch)
        current = _admission(conn, admission_id)
        if current['status'] == 'terminal':
            return _row(current)
        if (current['status'] not in ('unknown', 'started') or current['generation'] != generation
                or _session(conn, current['target_session_id'])['runtime_generation'] != generation):
            return None
        # Retire the captured executor under its original epoch before moving the admission: settlement can only
        # retire workers owned by the new epoch. This adopts a captured completion; it is not a new execution.
        _retire_admission_workers(conn, current, current['owner_epoch'])
        conn.execute("UPDATE session_admissions SET status='started',owner_epoch=? WHERE admission_id=?",
                     (epoch, admission_id))
        return _row(_admission(conn, admission_id))
    return holder._execute_write(write)


def acknowledge_goal_wait(conn, ack) -> None:
    """``GoalWaitAck`` inside the admission's write: every read and write on this connection, never a nested save."""
    from hermes_cli.goals import GoalState, _meta_key
    from hermes_cli.session_controls import _definition_fingerprint, _wake_session_matches, compression_successor
    from persistence.authority.admissions import GoalContinuation
    if isinstance(ack, GoalContinuation):
        from hermes_cli.goals_evaluation import continuation_pending
        row = conn.execute('SELECT value FROM state_meta WHERE key=?', (_meta_key(ack.session_id),)).fetchone()
        current = GoalState.from_json(row[0]) if row and row[0] else None
        if not continuation_pending(current, GoalState.from_json(ack.decided)):
            raise AuthorityRefusal('admission_conflict', field='goal_continuation')
        return
    session_id, stamped = ack.session_id, ack.stamped_session_id
    # A human admission between the busy probe and this transaction owns the next turn.
    if ack.human_owners:
        marks = ','.join('?' * len(ack.human_owners))
        if conn.execute(f"SELECT 1 FROM session_admissions WHERE target_session_id IN ({marks}) "
                        "AND status IN ('queued','started') "
                        "AND principal_id NOT LIKE 'automation:%' LIMIT 1", ack.human_owners).fetchone():
            raise AuthorityRefusal('admission_conflict', field='goal_human_turn')
    if ack.route_in_store:
        row = conn.execute('SELECT entry_json FROM gateway_routing WHERE scope=? AND session_key=?',
                           (ack.route_scope, ack.route_key)).fetchone()
        if row is None:
            raise AuthorityRefusal('admission_conflict', field='goal_route', detail='missing_durable_route')
        route = json.loads(row[0])
        if route.get('session_id') != session_id or route.get('suspended', False):
            raise AuthorityRefusal('admission_conflict', field='goal_session')
    else:
        # A secondary's route lives in the launch store: its lock is never taken here (its writer can be waiting for
        # this one). The FIFO stays pinned to this exact owner and the drain revalidates the route before execution.
        row = conn.execute('SELECT ended_at,end_reason,archived FROM sessions WHERE id=?', (session_id,)).fetchone()
        head = compression_successor(stamped, cursor=conn) or stamped
        if row is None or row[0] is not None or row[1] is not None or row[2] or head != session_id:
            raise AuthorityRefusal('admission_conflict', field='goal_session')
    if not stamped or not _wake_session_matches(stamped, session_id, cursor=conn):
        raise AuthorityRefusal('admission_conflict', field='goal_session')
    row = conn.execute('SELECT value FROM state_meta WHERE key=?', (_meta_key(session_id),)).fetchone()
    raw = row[0] if row else None
    state = GoalState.from_json(raw) if raw else None
    if (state is None or state.status != 'active' or state.created_at != ack.instance
            or state.waiting_since != ack.waiting_since or ack.waiting_since <= 0
            or state.waiting_retry_count != ack.retry_count
            or _definition_fingerprint('goal', raw) != ack.fingerprint):
        raise AuthorityRefusal('admission_conflict', field='goal_wait')
    state.last_automatic_continuation_at = max(state.last_automatic_continuation_at, time.time())
    state.clear_wait(preserve_notice_key=True)
    from uuid import uuid4
    state.mutation_id = uuid4().hex
    conn.execute('UPDATE state_meta SET value=? WHERE key=?', (state.to_json(), _meta_key(session_id)))
