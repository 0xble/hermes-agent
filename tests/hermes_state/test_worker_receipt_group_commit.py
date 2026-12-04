"""Concurrent worker receipts share one commit without changing any receipt's answer."""
import threading
import time
from functools import partial
from typing import Any

import pytest

from tests.waiting import wait_until

from hermes_state import SessionDB
import hermes_state_receipt_batch as batching
import hermes_state_runtime as rt
from tests.fakes.runtime_owner import begin_runtime_epoch


@pytest.fixture
def store(tmp_path):
    db = SessionDB(tmp_path / 'state.db')
    epoch = begin_runtime_epoch(db, instance_id='owner')
    yield db, epoch
    db.close()


# The read pool holds 8 connections. Each receipt's ownership preflight borrows one, and a
# preflight past that falls back to the writer connection this helper holds, so a burst stays
# under the pool to queue every receipt deterministically.
BURST = 6


def _worker(db, epoch, name) -> dict[str, Any]:
    db.create_session(name, 'cli')
    scope: dict[str, Any] = dict(epoch=epoch, execution_id=f'exec-{name}', session_id=name, generation=0)
    rt.register_worker_execution(db, epoch=epoch, execution_id=scope['execution_id'], session_id=name,
                                 generation=0, kind='compute', adoption_secret='secret')
    return scope


def _receipt(db, scope, sequence, payload, operation='session.activity'):
    return partial(rt.mutate_worker_execution, db, **scope, sequence=sequence, operation=operation,
                   payload=payload)


def _activity(when):
    return {'ts': float(when), 'description': 'working', 'provenance': None}


def _commits(db):
    statements = []
    db._conn.set_trace_callback(lambda sql: statements.append(sql))
    return lambda: sum(1 for sql in statements if sql.strip().upper() == 'COMMIT')


def _burst(db, calls, *, queued=None):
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
    with db._lock:
        for thread in threads:
            thread.start()
        queue = batching._queue(db)
        wait_until(lambda: queue.leading and len(queue.pending) == len(calls), timeout=10)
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
        assert db.get_session(scope['session_id'])['last_activity_at'] == 1000 + i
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
    assert isinstance(errors[1], rt.RuntimeStoreError) and errors[1].reason == 'invalid_params'
    assert [errors[i] for i in (0, 2, 3)] == [None] * 3
    for scope in good:
        assert db.get_session(scope['session_id'])['last_activity_at'] == 5
    # The failed receipt rolled back to its savepoint: no receipt row, no sequence advance.
    with db._read_ctx() as conn:
        assert conn.execute('SELECT last_sequence FROM worker_executions WHERE execution_id=?',
                            (bad['execution_id'],)).fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM worker_receipts WHERE execution_id=?',
                            (bad['execution_id'],)).fetchone()[0] == 0


def test_sequence_and_digest_fences_hold_inside_a_batch(store):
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
    results, errors = _burst(db, calls)
    assert results[:2] == [{'value': None}] * 2 and errors[:2] == [None, None]
    assert errors[2].reason == 'admission_conflict'
    assert errors[3].reason == 'invalid_params'
    assert db.get_session('w')['last_activity_at'] == 10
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
    assert isinstance(errors[2], rt.RuntimeStoreError) and errors[2].reason == 'privacy_denied'
    assert db.get_session('private')['last_activity_at'] is None
    with db._read_ctx() as conn:
        assert conn.execute('SELECT COUNT(*) FROM worker_receipts WHERE execution_id=?',
                            (private['execution_id'],)).fetchone()[0] == 0


def test_member_callback_runs_in_its_callers_context_not_the_leaders():
    """The batched callback sees its caller's incognito scope, so its in-transaction privacy
    check is the one the solo path would run, whichever thread leads."""
    from agent.incognito import incognito_scope, is_incognito
    with incognito_scope(True, session_id='scoped'):
        member = batching._Member(lambda conn: is_incognito(), ('scoped',), 1.0)
    seen = []
    leader = threading.Thread(target=lambda: seen.append((is_incognito(), batching._run(member, None))))
    leader.start()
    leader.join(5)
    assert seen == [(False, True)]


def test_a_failed_shared_commit_sends_every_member_to_its_solo_write(store, monkeypatch):
    db, epoch = store
    scopes = [_worker(db, epoch, f'c{i}') for i in range(3)]
    real = db._execute_write
    failed = []

    def fail_batches_once(fn, *args, **kwargs):
        if getattr(fn, '_state_operation', None) == 'worker.receipt_batch' and not failed:
            def fail_after(conn):
                fn(conn)
                failed.append(True)
                raise OSError('simulated I/O failure after the batch ran')
            setattr(fail_after, '_state_operation', fn._state_operation)
            return real(fail_after, *args, **kwargs)
        return real(fn, *args, **kwargs)

    monkeypatch.setattr(db, '_execute_write', fail_batches_once)
    calls = [_receipt(db, scope, 1, _activity(3)) for scope in scopes]
    results, errors = _burst(db, calls)
    assert failed == [True]
    assert errors == [None] * 3 and results == [{'value': None}] * 3
    for scope in scopes:
        assert db.get_session(scope['session_id'])['last_activity_at'] == 3


def test_heavy_operations_never_join_a_batch(store, monkeypatch):
    db, epoch = store
    scope = _worker(db, epoch, 'finisher')
    queued = []
    monkeypatch.setattr(batching, '_queue', lambda db: queued.append(True) or pytest.fail('batched'))
    rt.mutate_worker_execution(db, **scope, sequence=1, operation='execution.finish', payload={})
    assert queued == []


def _burst_rounds(db, scopes, rounds):
    """Every worker sends one receipt per round, all at once. Returns (commits, wall, latencies)."""
    count = _commits(db)
    latencies: list[float] = []
    lock = threading.Lock()

    def one(scope, sequence):
        started = time.monotonic()
        rt.mutate_worker_execution(db, **scope, sequence=sequence, operation='session.activity',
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
        db = SessionDB(tmp_path / mode / 'state.db')
        try:
            epoch = begin_runtime_epoch(db, instance_id=mode)
            scopes = [_worker(db, epoch, f'{mode}-{i}') for i in range(workers)]
            with monkeypatch.context() as patch:
                if mode == 'solo':
                    patch.setattr(batching, 'submit', lambda db, guarded, owners, operation, *, patience_s, solo:
                                  solo(patience_s))
                commits, wall, latencies = _burst_rounds(db, scopes, rounds)
            for scope in scopes:
                assert db.get_session(scope['session_id'])['last_activity_at'] == rounds
            report[mode] = (commits, wall, latencies[len(latencies) // 2], latencies[int(len(latencies) * 0.9)])
        finally:
            db.close()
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
    from hermes_state_write import WriterMutexTimeout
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
        assert db.get_session(scope['session_id'])['last_activity_at'] == 6
