"""Concurrent worker receipts share one commit without changing any receipt's answer."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
import sqlite3
import threading
import time
from functools import partial
from typing import Any

import pytest

from tests.waiting import wait_until

from persistence.core.errors import AuthorityRefusal
from persistence.sqlite._state.write import WriterMutexTimeout
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.workers import _receipt_batch as batching
from persistence.sqlite.workers._executions import register_worker_execution
from persistence.sqlite.workers._receipt import mutate_worker_execution
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.fixtures.storage_holder import raw_holder


def _open(home):
    home.mkdir(parents=True, exist_ok=True)
    handle = open_persistence(profile_scope(home=home))
    return handle, raw_holder(handle)


def _last_activity(db, session_id):
    with db._read_ctx() as conn:
        return conn.execute('SELECT last_activity_at FROM sessions WHERE id=?', (session_id,)).fetchone()[0]


@pytest.fixture
def store(tmp_path):
    handle, db = _open(tmp_path)
    epoch = begin_runtime_epoch(db, instance_id='owner')
    yield db, epoch
    handle.close()


# The read pool holds 8 connections. Each receipt's ownership preflight borrows one, and a
# preflight past that falls back to the writer connection this helper holds, so a burst stays
# under the pool to queue every receipt deterministically.
BURST = 6


def _worker(db, epoch, name) -> dict[str, Any]:
    create_session(db, name, 'cli')
    scope: dict[str, Any] = dict(epoch=epoch, execution_id=f'exec-{name}', session_id=name, generation=0)
    register_worker_execution(db, epoch=epoch, execution_id=scope['execution_id'], session_id=name,
                              generation=0, kind='compute', adoption_secret='secret')
    return scope


def _receipt(db, scope, sequence, payload, operation='session.activity'):
    return partial(mutate_worker_execution, db, **scope, sequence=sequence, operation=operation,
                   payload=payload)


def _activity(when):
    return {'ts': float(when), 'description': 'working', 'provenance': None}


def _commits(db):
    statements = []
    db._conn.set_trace_callback(lambda sql: statements.append(sql))
    return lambda: sum(1 for sql in statements if sql.strip().upper() == 'COMMIT')


def _burst(db, calls, *, queued=None, ordered=False):
    """Queue every call behind a held writer, then release it once all are waiting.

    ``queued()`` runs after every receipt passed its preflight and joined the queue, while the
    writer is still held."""
    results: list[Any] = [None] * len(calls)
    errors: list[Any] = [None] * len(calls)

    def run(index, fn):
        try:
            results[index] = fn()
        except Exception as exc:  # the test asserts on each receipt's own answer
            errors[index] = exc

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    queue = batching._queue(db)
    with db._lock:
        for count, thread in enumerate(threads, 1):
            thread.start()
            if ordered:
                assert wait_until(lambda: len(queue.pending) == count, timeout=10)
        assert wait_until(lambda: queue.leading and len(queue.pending) == len(calls), timeout=10)
        if queued is not None:
            queued()
    for thread in threads:
        thread.join(30)
    return results, errors


def test_burst_of_receipts_commits_once_and_acks_each(store):
    db, epoch = store
    scopes = [_worker(db, epoch, f's{i}') for i in range(BURST)]
    commits = _commits(db)
    calls = [_receipt(db, scope, 1, _activity(1000 + i)) for i, scope in enumerate(scopes)]
    results, errors = _burst(db, calls)
    assert errors == [None] * BURST
    assert results == [{'value': None}] * BURST
    # The leader's transaction carried every queued receipt: 1 commit instead of BURST.
    assert commits() == 1
    for i, scope in enumerate(scopes):
        assert _last_activity(db, scope['session_id']) == 1000 + i
        with db._read_ctx() as conn:
            row = conn.execute('SELECT last_sequence FROM worker_executions WHERE execution_id=?',
                               (scope['execution_id'],)).fetchone()
        assert row[0] == 1


def test_one_failing_receipt_fails_alone_with_its_solo_error(store):
    db, epoch = store
    good = [_worker(db, epoch, f'g{i}') for i in range(3)]
    bad = _worker(db, epoch, 'bad')
    calls = [_receipt(db, scope, 1, _activity(5)) for scope in good]
    calls.insert(1, _receipt(db, bad, 1, {'ts': 'not-a-time', 'description': None, 'provenance': None}))
    results, errors = _burst(db, calls)
    assert isinstance(errors[1], AuthorityRefusal) and errors[1].reason == 'invalid_params'
    assert [errors[i] for i in (0, 2, 3)] == [None] * 3
    for scope in good:
        assert _last_activity(db, scope['session_id']) == 5
    # The failed receipt rolled back to its savepoint: no receipt row, no sequence advance.
    with db._read_ctx() as conn:
        assert conn.execute('SELECT last_sequence FROM worker_executions WHERE execution_id=?',
                            (bad['execution_id'],)).fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM worker_receipts WHERE execution_id=?',
                            (bad['execution_id'],)).fetchone()[0] == 0


def test_sequence_and_digest_fences_hold_for_overlapping_receipts(store):
    db, epoch = store
    scope = _worker(db, epoch, 'w')
    calls = [
        _receipt(db, scope, 1, _activity(10)),
        # An exact resend of the same entry replays the stored acknowledgement.
        _receipt(db, scope, 1, _activity(10)),
        # The same sequence with another payload is a conflict, never a second apply.
        _receipt(db, scope, 1, _activity(99)),
        # A gap in the sequence is refused.
        _receipt(db, scope, 3, _activity(30)),
    ]
    results, errors = _burst(db, calls, ordered=True)
    assert results[:2] == [{'value': None}] * 2 and errors[:2] == [None, None]
    assert errors[2].reason == 'admission_conflict'
    assert errors[3].reason == 'invalid_params'
    assert _last_activity(db, 'w') == 10
    with db._read_ctx() as conn:
        assert conn.execute('SELECT last_sequence FROM worker_executions WHERE execution_id=?',
                            (scope['execution_id'],)).fetchone()[0] == 1


def test_per_worker_order_is_kept_across_batches(store):
    db, epoch = store
    scope = _worker(db, epoch, 'ordered')
    other = [_worker(db, epoch, f'o{i}') for i in range(4)]
    for sequence in range(1, 6):
        calls = [_receipt(db, s, sequence, _activity(sequence)) for s in (scope, *other)]
        _, errors = _burst(db, calls)
        assert errors == [None] * 5
    with db._read_ctx() as conn:
        rows = conn.execute('SELECT sequence FROM worker_receipts WHERE execution_id=? ORDER BY sequence',
                            (scope['execution_id'],)).fetchall()
    assert [row[0] for row in rows] == [1, 2, 3, 4, 5]


def test_member_turned_private_while_queued_is_refused_and_the_rest_commit(store):
    """The privacy boundary lands after the receipt passed its preflight and joined a batch."""
    from agent.incognito import register_session
    db, epoch = store
    public = [_worker(db, epoch, f'p{i}') for i in range(2)]
    private = _worker(db, epoch, 'private')
    calls = [_receipt(db, scope, 1, _activity(7)) for scope in (*public, private)]
    try:
        results, errors = _burst(db, calls, queued=lambda: register_session('private'))
    finally:
        register_session('private', enabled=False)
    assert errors[:2] == [None, None] and results[:2] == [{'value': None}] * 2
    assert isinstance(errors[2], AuthorityRefusal) and errors[2].reason == 'privacy_denied'
    assert _last_activity(db, 'private') is None
    with db._read_ctx() as conn:
        assert conn.execute('SELECT COUNT(*) FROM worker_receipts WHERE execution_id=?',
                            (private['execution_id'],)).fetchone()[0] == 0


def test_late_receipt_waits_for_pending_privacy_transition(store, monkeypatch):
    from contextlib import contextmanager
    import agent.incognito as incognito

    db, epoch = store
    leader = _worker(db, epoch, 'lead-public')
    late = _worker(db, epoch, 'late-receipt')
    incognito.register_session(late['session_id'], enabled=False)
    queue = batching._queue(db)
    admission_entered = threading.Event()
    late_outcome: dict[str, Any] = {}
    late_thread_holder: dict[str, threading.Thread] = {}
    switched_thread_holder: dict[str, threading.Thread] = {}
    original_shared = incognito._gate.shared
    begin_seen = threading.Event()

    def trace(sql):
        if sql.strip().upper() == 'BEGIN IMMEDIATE':
            begin_seen.set()

    def boundary_pending():
        with incognito._gate._cond:
            return incognito._gate._pending > 0

    def queued_late():
        with queue.lock:
            return any(member.execution_id == late['execution_id'] for member in queue.pending)

    def run_late():
        try:
            late_outcome['result'] = _receipt(db, late, 1, _activity(8))()
        except Exception as exc:  # the assertion below checks this receipt's answer
            late_outcome['error'] = exc

    @contextmanager
    def shared_admission_barrier():
        # Hook the shared gate itself. The leader's cohort has already been frozen
        # by _prepare_admission(), but BEGIN must not run until the pending boundary
        # and late receipt have been queued behind this shared admission.
        with original_shared():
            if not admission_entered.is_set():
                admission_entered.set()
                assert not begin_seen.is_set()
                switched = threading.Thread(target=incognito.register_session,
                                             args=(late['session_id'],))
                switched.start()
                switched_thread_holder['thread'] = switched
                assert wait_until(boundary_pending, timeout=5)
                late_thread = threading.Thread(target=run_late)
                late_thread.start()
                assert wait_until(queued_late, timeout=5)
                assert not begin_seen.is_set()
                late_thread_holder['thread'] = late_thread
            yield

    monkeypatch.setattr(incognito._gate, 'shared', shared_admission_barrier)
    db._conn.set_trace_callback(trace)
    try:
        assert _receipt(db, leader, 1, _activity(7))() == {'value': None}
        switched = switched_thread_holder['thread']
        switched.join(10)
        assert not switched.is_alive()
        late_thread = late_thread_holder['thread']
        late_thread.join(10)
        assert not late_thread.is_alive()
        assert isinstance(late_outcome.get('error'), AuthorityRefusal)
        assert late_outcome['error'].reason == 'privacy_denied'
    finally:
        incognito.register_session(late['session_id'], enabled=False)
        db._conn.set_trace_callback(None)
    assert _last_activity(db, late['session_id']) is None
    with db._read_ctx() as conn:
        assert conn.execute('SELECT COUNT(*) FROM worker_receipts WHERE execution_id=?',
                            (late['execution_id'],)).fetchone()[0] == 0


def test_member_callback_runs_in_its_callers_context_not_the_leaders():
    """The batched callback sees its caller's incognito scope, so its in-transaction privacy
    check is the one the solo path would run, whichever thread leads."""
    from hermes_state_write_metrics import WriteMetrics, add_write_rows, current_write_metrics
    scope = ContextVar('test_receipt_scope', default='leader')
    token = scope.set('follower')
    def callback(conn):
        add_write_rows('probe', 1)
        return scope.get()
    try:
        member = batching._Member(callback, ('scoped',), 1.0, 'execution', pytest.fail)
    finally:
        scope.reset(token)
    metrics = WriteMetrics()
    token = current_write_metrics.set(metrics)
    try:
        assert scope.get() == 'leader' and batching._run(member, None) == 'follower'
        assert metrics.rows['probe'] == 1
    finally:
        current_write_metrics.reset(token)


def test_a_confirmed_rollback_settles_predecessor_before_successor(store, monkeypatch):
    db, epoch = store
    scopes = [_worker(db, epoch, f'c{i}') for i in range(3)]
    real_run = batching._run
    rollback = threading.Event()

    def fail_second_member(member, conn):
        if member.execution_id == scopes[1]['execution_id'] and not rollback.is_set():
            rollback.set()
            raise sqlite3.OperationalError('injected callback error before COMMIT')
        return real_run(member, conn)

    monkeypatch.setattr(batching, '_run', fail_second_member)
    calls = [_receipt(db, scope, 1, _activity(3)) for scope in scopes]
    calls.append(_receipt(db, scopes[0], 2, _activity(4)))
    results, errors = _burst(db, calls, ordered=True)
    assert rollback.is_set()
    assert errors == [None] * 4 and results == [{'value': None}] * 4
    assert _last_activity(db, scopes[0]['session_id']) == 4
    for scope in scopes[1:]:
        assert _last_activity(db, scope['session_id']) == 3


def test_commit_landed_with_lost_answer_is_not_replayed_through_privacy_gate(store, monkeypatch):
    from agent.incognito import register_session
    db, epoch = store
    scopes = [_worker(db, epoch, f'unknown{i}') for i in range(3)]
    real = db._execute_write

    def lose_ack(fn, *args, **kwargs):
        result = real(fn, *args, **kwargs)
        if getattr(fn, '_state_operation', None) == 'worker.receipt_batch':
            register_session(scopes[1]['session_id'])
            raise sqlite3.OperationalError('injected error after COMMIT')
        return result

    try:
        with monkeypatch.context() as m:
            m.setattr(db, '_execute_write', lose_ack)
            _, errors = _burst(db, [_receipt(db, scope, 1, _activity(5)) for scope in scopes])
        assert [getattr(error, 'reason', None) for error in errors] == ['storage_unavailable'] * 3
        with db._read_ctx() as conn:
            assert conn.execute('SELECT count(*) FROM worker_receipts').fetchone()[0] == 3
    finally:
        register_session(scopes[1]['session_id'], enabled=False)
    assert [_receipt(db, scope, 1, _activity(5))() for scope in scopes] == [{'value': None}] * 3
    assert _last_activity(db, scopes[1]['session_id']) == 5


def test_follower_refuses_private_captured_owner_after_lineage_change(store):
    from agent.incognito import register_session
    db, epoch = store
    public = _worker(db, epoch, 'public')
    follower = _worker(db, epoch, 'follower')
    table_update = 'UPDATE sessions SET session_key=? WHERE id=?'
    db._write_sql(table_update, ('old-owner', 'follower'))

    def change_lineage():
        # _burst holds the non-reentrant writer mutex for this synthetic update.
        db._conn.execute(table_update, ('new-owner', 'follower'))
        db._conn.commit()
        register_session('old-owner')

    # The writer skips its ownership preflight while no private session exists, so another
    # private conversation must be live for the captured owners to be recorded at all.
    register_session('unrelated-private')
    try:
        _, errors = _burst(db, [_receipt(db, s, 1, _activity(5)) for s in (public, follower)],
                           queued=change_lineage, ordered=True)
    finally:
        register_session('old-owner', enabled=False)
        register_session('unrelated-private', enabled=False)
    assert errors[0] is None and getattr(errors[1], 'reason', None) == 'privacy_denied'
    with db._read_ctx() as conn:
        assert conn.execute('SELECT count(*) FROM worker_receipts WHERE execution_id=?',
                            (follower['execution_id'],)).fetchone()[0] == 0


def test_follower_privacy_denial_is_final_after_commit(store, monkeypatch):
    from agent.incognito import register_session
    db, epoch = store
    public = _worker(db, epoch, 'leader')
    follower = _worker(db, epoch, 'private-then-public')
    sid = follower['session_id']
    real_write = db._execute_write

    def clear_privacy_after_commit(fn, *args, **kwargs):
        result = real_write(fn, *args, **kwargs)
        if getattr(fn, '_state_operation', None) == 'worker.receipt_batch':
            register_session(sid, enabled=False)
        return result

    monkeypatch.setattr(db, '_execute_write', clear_privacy_after_commit)
    try:
        _, errors = _burst(db, [_receipt(db, s, 1, _activity(5)) for s in (public, follower)],
                           queued=lambda: register_session(sid), ordered=True)
    finally:
        register_session(sid, enabled=False)
    assert errors[0] is None and getattr(errors[1], 'reason', None) == 'privacy_denied'
    with db._read_ctx() as conn:
        assert conn.execute('SELECT count(*) FROM worker_receipts WHERE execution_id=?',
                            (follower['execution_id'],)).fetchone()[0] == 0


def test_deadline_that_expires_during_generation_probe_refuses_write(store, monkeypatch):
    db, epoch = store
    scope = _worker(db, epoch, 'expired')
    real_probe = db._db_generation_probe_clean
    expired = threading.Event()
    clock = batching.time.monotonic
    before = clock()

    def expire_on_probe():
        is_clean = real_probe()
        expired.set()
        return is_clean

    monkeypatch.setattr(db, '_db_generation_probe_clean', expire_on_probe)
    monkeypatch.setattr(batching.time, 'monotonic', lambda: before + 60 if expired.is_set() else before)
    with pytest.raises(WriterMutexTimeout):
        _receipt(db, scope, 1, _activity(5))()
    with db._read_ctx() as conn:
        assert conn.execute('SELECT count(*) FROM worker_receipts').fetchone()[0] == 0


def test_heavy_operations_never_join_a_batch(store, monkeypatch):
    db, epoch = store
    scope = _worker(db, epoch, 'finisher')
    queued = []
    monkeypatch.setattr(batching, '_queue', lambda db: queued.append(True) or pytest.fail('batched'))
    mutate_worker_execution(db, **scope, sequence=1, operation='execution.finish', payload={})
    assert queued == []


def _burst_rounds(db, scopes, rounds):
    """Every worker sends one receipt per round, all at once. Returns (commits, wall, latencies)."""
    count = _commits(db)
    latencies: list[float] = []
    lock = threading.Lock()

    def one(scope, sequence):
        started = time.monotonic()
        mutate_worker_execution(db, **scope, sequence=sequence, operation='session.activity',
                                   payload=_activity(sequence))
        with lock:
            latencies.append(time.monotonic() - started)

    started = time.monotonic()
    for sequence in range(1, rounds + 1):
        threads = [threading.Thread(target=one, args=(scope, sequence)) for scope in scopes]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
    return count(), time.monotonic() - started, sorted(latencies)


def test_burst_benchmark_commits_fewer_times_than_one_per_receipt(tmp_path, monkeypatch, capsys):
    """Unbatched, 16 workers x 10 rounds is 160 commits. Batched, concurrent receipts share them."""
    workers, rounds = 16, 10
    report = {}
    for mode in ('solo', 'group'):
        handle, db = _open(tmp_path / mode)
        try:
            epoch = begin_runtime_epoch(db, instance_id=mode)
            scopes = [_worker(db, epoch, f'{mode}-{i}') for i in range(workers)]
            with monkeypatch.context() as patch:
                if mode == 'solo':
                    patch.setattr(batching, 'submit', lambda *args, patience_s, solo: solo(patience_s=patience_s))
                commits, wall, latencies = _burst_rounds(db, scopes, rounds)
            for scope in scopes:
                assert _last_activity(db, scope['session_id']) == rounds
            report[mode] = (commits, wall, latencies[len(latencies) // 2], latencies[int(len(latencies) * 0.9)])
        finally:
            handle.close()
    with capsys.disabled():
        for mode, (commits, wall, p50, p90) in report.items():
            print(f"\nreceipt burst mode={mode} receipts={workers * rounds} commits={commits} "
                  f"wall_s={wall:.2f} p50_ms={p50 * 1000:.1f} p90_ms={p90 * 1000:.1f}")
    # How many receipts overlap depends on scheduling, so only the direction is asserted here.
    # The deterministic batching contract is test_burst_of_receipts_commits_once_and_acks_each.
    assert report['solo'][0] == workers * rounds
    assert report['group'][0] < report['solo'][0]


def test_backlog_past_max_batch_drains_in_batches_of_max_batch(store, monkeypatch):
    db, epoch = store
    monkeypatch.setattr(batching, 'MAX_BATCH', 2)
    scopes = [_worker(db, epoch, f'b{i}') for i in range(BURST)]
    commits = _commits(db)
    results, errors = _burst(db, [_receipt(db, scope, 1, _activity(4)) for scope in scopes])
    assert errors == [None] * BURST and results == [{'value': None}] * BURST
    assert commits() == BURST // 2


def test_queued_receipts_time_out_at_their_own_patience_under_a_stalled_writer(store, monkeypatch):
    """A backlog longer than MAX_BATCH behind a stalled writer: no receipt waits past its own
    patience, each gets the solo path's mutex timeout, and nothing is half-applied."""
    db, epoch = store
    monkeypatch.setattr(batching, 'MAX_BATCH', 2)
    db._TRANSCRIPT_WRITE_PATIENCE_S = 1.0
    scopes = [_worker(db, epoch, f't{i}') for i in range(BURST)]
    finished = [threading.Event() for _ in scopes]

    def timed(index, call):
        def run():
            try:
                return call()
            finally:
                finished[index].set()
        return run

    calls = [timed(i, _receipt(db, scope, 1, _activity(8))) for i, scope in enumerate(scopes)]
    results, errors = _burst(db, calls, queued=lambda: wait_until(
        lambda: all(event.is_set() for event in finished), timeout=10))
    assert all(isinstance(error, WriterMutexTimeout) for error in errors), (
        [type(e).__name__ for e in errors], results)
    with db._read_ctx() as conn:
        assert conn.execute('SELECT COUNT(*) FROM worker_receipts').fetchone()[0] == 0
    assert batching._queue(db).pending == [] and not batching._queue(db).leading
    # The queue recovers: the next receipts batch normally.
    db._TRANSCRIPT_WRITE_PATIENCE_S = 30.0
    results, errors = _burst(db, [_receipt(db, scope, 1, _activity(9)) for scope in scopes])
    assert errors == [None] * BURST


def test_a_receipt_already_committing_never_reports_a_timeout(store, monkeypatch):
    """Drained into a batch, a receipt waits for the commit even past its own patience."""
    db, epoch = store
    db._TRANSCRIPT_WRITE_PATIENCE_S = 1.0
    scopes = [_worker(db, epoch, f'k{i}') for i in range(3)]
    real_run = batching._run
    running = threading.Event()
    release = threading.Event()

    def slow_run(member, conn):
        # The transaction outlasts every member's 1 s patience, then commits normally.
        if not running.is_set():
            running.set()
            release.wait()
        return real_run(member, conn)

    monkeypatch.setattr(batching, '_run', slow_run)
    calls = [_receipt(db, scope, 1, _activity(6)) for scope in scopes]
    results, errors = [None] * len(calls), [None] * len(calls)

    def run(index, fn):
        try:
            results[index] = fn()
        except Exception as exc:  # the test asserts on each receipt's own answer
            errors[index] = exc

    threads = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(calls)]
    try:
        with db._lock:
            for thread in threads:
                thread.start()
            queue = batching._queue(db)
            assert wait_until(lambda: len(queue.pending) == len(calls) and queue.leading, timeout=10)
        # The lock is released, so the leader can start the transaction and signal it is running.
        assert running.wait(timeout=10)
        time.sleep(1.2)  # health: allow HX013 -- the delay is the behaviour under test: the transaction outlasts the receipt's patience
    finally:
        release.set()
    for thread in threads:
        thread.join(30)
    assert running.is_set()
    assert errors == [None] * 3 and results == [{'value': None}] * 3
    for scope in scopes:
        assert _last_activity(db, scope['session_id']) == 6


def test_batch_stops_adding_members_once_hold_budget_is_spent(store, monkeypatch):
    """One batch must not hold the writer mutex across every queued member. Past the budget the
    rest are deferred to a later commit, and every receipt is still acknowledged exactly once."""
    db, epoch = store
    monkeypatch.setattr(batching, 'HOLD_BUDGET_S', 0.0)
    scopes = [_worker(db, epoch, f'h{i}') for i in range(BURST)]
    commits = _commits(db)
    results, errors = _burst(db, [_receipt(db, scope, 1, _activity(50 + i)) for i, scope in enumerate(scopes)])
    assert errors == [None] * BURST and results == [{'value': None}] * BURST
    assert commits() == BURST  # budget 0: the leader's own receipt only, each deferred member leads next
    for i, scope in enumerate(scopes):
        assert _last_activity(db, scope['session_id']) == 50 + i


class _Conn:
    def execute(self, sql):
        return None


def _members(count):
    return [batching._Member(lambda conn: None, (), 30.0, f'e{i}', lambda **kw: None) for i in range(count)]


def test_hold_budget_counts_from_mutex_acquisition_not_callback_start(monkeypatch):
    """A BEGIN that waited on another writer already spent the budget, so the callback must run
    only the leader instead of starting a fresh budget for the whole cohort."""
    ran = []
    monkeypatch.setattr(batching, '_run', lambda member, conn: ran.append(member) or None)
    batch = _members(4)
    deferred = batching._execute_members(_Conn(), batch, time.monotonic() - 5.0, batching._Queue())
    assert ran == batch and len(batch) == 1 and len(deferred) == 3


def test_member_refused_at_admission_is_settled_not_deferred(monkeypatch):
    """A refusal made at admission is final. It stays in the settled batch when the budget cuts
    the batch, so a later queue timeout cannot overwrite it."""
    monkeypatch.setattr(batching, '_run', lambda member, conn: None)
    members = _members(4)
    batch = list(members)
    refused = AuthorityRefusal('privacy_denied')
    members[2].error = refused
    deferred = batching._execute_members(_Conn(), batch, time.monotonic() - 5.0, batching._Queue())
    assert batch == [members[0], members[2]] and members[2].error is refused
    assert deferred == [members[1], members[3]]


def test_deferred_receipt_times_out_while_commit_is_stalled(monkeypatch):
    """A receipt the budget cut never ran. It must stay cancellable in the queue, so a COMMIT
    that stalls past its deadline cannot leave its caller blocked until the stall ends."""
    monkeypatch.setattr(batching, 'HOLD_BUDGET_S', 0.0)
    monkeypatch.setattr(batching, '_run', lambda member, conn: None)
    stall, cut = threading.Event(), threading.Event()

    class _Db:
        def _execute_write(self, write, *, prepare_admission, **kwargs):
            prepare_admission()()
            write(_Conn())
            cut.set()
            stall.wait(10)  # COMMIT and post-commit maintenance still running
            return None

    leader = batching._Member(lambda conn: None, (), 30.0, 'lead', lambda **kw: None)
    followers = [batching._Member(lambda conn: None, (), 0.3, f'f{i}', lambda **kw: None) for i in range(2)]
    queue = batching._Queue()
    queue.pending = [leader, *followers]
    queue.leading = leader.lead = True
    lead = threading.Thread(target=batching._lead, args=(_Db(), queue, leader), daemon=True)
    waiters = [threading.Thread(target=batching._follow, args=(queue, m), daemon=True) for m in followers]
    try:
        lead.start()
        assert cut.wait(5)
        for waiter in waiters:
            waiter.start()
        for waiter in waiters:
            waiter.join(3)
        assert not any(waiter.is_alive() for waiter in waiters)
        assert all(isinstance(m.error, batching.WriterMutexTimeout) for m in followers)
    finally:
        stall.set()
        lead.join(10)


def test_member_reaching_its_deadline_at_the_cut_is_run_not_deferred(monkeypatch):
    """The deadline check and the requeue are one critical section. A follower that times out
    between the two would see itself absent from the queue and wait with no bound."""
    monkeypatch.setattr(batching, '_run', lambda member, conn: None)
    batch = _members(3)
    batch[2].deadline = time.monotonic() + 0.3
    queue = batching._Queue()
    outcome = []
    queue.lock.acquire()  # a follower is deciding about its own cancellation at this moment
    worker = threading.Thread(
        target=lambda: outcome.append(batching._execute_members(_Conn(), batch, time.monotonic() - 5.0, queue)),
        daemon=True)
    try:
        worker.start()
        # the member's patience runs out while the cut waits for the lock
        wait_until(lambda: time.monotonic() > batch[2].deadline, what="member deadline passed")
    finally:
        queue.lock.release()
    worker.join(5)
    assert outcome == [[]] and len(batch) == 3 and queue.pending == []


def test_lead_starts_the_hold_clock_at_prepare_admission(monkeypatch):
    """The budget counts from mutex acquisition. A BEGIN that waits after prepare_admission must
    leave the first transaction with the leader only."""
    clock = [time.monotonic()]
    ran = []
    monkeypatch.setattr(batching.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(batching, '_run', lambda member, conn: ran.append(member) or None)

    class _Db:
        def _execute_write(self, write, *, prepare_admission, **kwargs):
            admit = prepare_admission()
            clock[0] += 5.0  # BEGIN waited on another writer
            admit()
            write(_Conn())
            return None

    members = _members(4)
    queue = batching._Queue()
    queue.pending = list(members)
    queue.leading = members[0].lead = True
    batching._lead(_Db(), queue, members[0])
    assert ran == [members[0]]
    assert queue.pending[:3] == members[1:]
