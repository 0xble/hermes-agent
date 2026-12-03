"""A slow canonical write must not end a managed worker on one 20 s persist answer timeout.

The store resends the SAME journal entry to the same owner with bounded backoff, and the owner's
stored (execution, sequence, digest) receipt resolves every resend to one commit. Only a missing
answer is resent, and only while the worker's Stop reader is watching: a Stop, the end of that
reader, the budget, or an owner replacement ends the resends with the last answer timeout, which
the worker reports as the owner link's loss exactly as one unanswered persist.
"""
import threading
import time
from types import SimpleNamespace

import pytest

from agent import runtime_session_store as rss
from agent.managed_worker import worker_error_reason
from agent.runtime_session_store import (RuntimeSessionStore, WorkerAnswerTimeout, WorkerOwnerLinkLost,
                                         WorkerPersistenceError)
from dataclasses import asdict

from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session

EXECUTION = 'admission-worker:persist-retry'


@pytest.fixture
def clock(monkeypatch):
    """A virtual clock: the full production budget without wall-clock sleeps."""
    state = SimpleNamespace(now=0.0, waits=[], on_wait=None)

    def wait_for_stop(watch, seconds):
        state.waits.append(seconds)
        if state.on_wait is not None:
            state.on_wait(len(state.waits))
        if watch.stopped.is_set():
            return True
        state.now += seconds
        return watch.stopped.is_set()

    monkeypatch.setattr(rss, 'time', SimpleNamespace(monotonic=lambda: state.now, sleep=lambda s: None))
    monkeypatch.setattr(rss, '_wait_for_stop', wait_for_stop)
    return state


class Owner:
    """The canonical owner over a real SessionDB. ``faults`` script the next transcript persists:
    ``'late'`` commits on the owner (in its own thread) after the worker stopped waiting,
    ``'lost'`` never reaches it, a callable runs first, and an exception is a returned refusal."""

    def __init__(self, db, clock, faults=()):
        self.db, self.clock, self.faults = db, clock, list(faults)
        self.epoch = None
        self.watch = SimpleNamespace(stopped=threading.Event(), finish=threading.Event())
        self.stop_at = None
        self.sends, self.methods, self.late = [], [], []

    def __call__(self, method, **params):
        self.methods.append(method)
        if method == 'worker.adopt':
            return asdict(self.db.worker_executions.adopt(epoch=self.epoch, **params, adoption_secret='private'))
        fault = None
        if params['operation'] == 'session.create':
            self.reserve(params['payload'])
        if params['operation'].startswith('transcript.'):
            self.sends.append({k: params[k] for k in ('sequence', 'operation', 'payload')})
            fault = self.faults.pop(0) if self.faults else None
        while callable(fault):
            fault = fault()
        if fault in ('late', 'lost'):
            if fault == 'late':
                commit = threading.Thread(target=self.db.worker_executions.persist_operation, kwargs=params)
                commit.start()
                self.late.append(commit)
            if self.clock is not None:
                self.clock.now += 20  # the worker's answer wait
            raise WorkerAnswerTimeout(f"worker.persist phase=answer timeout=20s execution_id={params['execution_id']}")
        if isinstance(fault, Exception):
            raise fault
        try:
            return self.db.worker_executions.persist_operation(**params)
        except RuntimeStoreError as exc:  # WorkerRPC's typing of an owner error response
            raise WorkerPersistenceError(str(exc)) from exc

    def reserve(self, payload):
        """The gateway reserves the worker's row with its routing identity before launch; a worker
        may only restate it. Stamp the identity this test's agent derives (cwd, repo, profile)."""
        from persistence.sqlite.workers._lifecycle import _IDENTITY_FIELDS
        fields = {key: payload[key] for key in sorted(_IDENTITY_FIELDS) if payload.get(key) is not None}
        if fields:
            assignments = ','.join(f'{key}=?' for key in fields)
            raw_holder(self.db)._execute_write(lambda conn: conn.execute(
                f'UPDATE sessions SET {assignments} WHERE id=?', (*fields.values(), 's')))

    def stop_now(self):
        self.stop_at = self.clock.now if self.clock is not None else time.monotonic()
        self.watch.stopped.set()

    def join(self):
        for commit in self.late:
            commit.join(10)
            assert not commit.is_alive()


def _setup(tmp_path, clock, faults, *, watched=True):
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, 's', 'cli')
    owner = Owner(db, clock, faults)
    owner.epoch = begin_runtime_epoch(db, instance_id='first')
    scope = dict(epoch=owner.epoch, execution_id=EXECUTION, session_id='s', generation=0)
    db.worker_executions.register(**scope, kind='compute', adoption_secret='private')
    store = RuntimeSessionStore(owner, scope, tmp_path / 'outbox')
    if watched:
        store.stop_watch = owner.watch  # execute() hands the store its WorkerControls
    return db, owner, store


def _contents(db):
    return [row.content for row in db.messages.read_transcript('s')]


def _receipts(db):
    return raw_holder(db)._read_one('SELECT COUNT(*) FROM worker_receipts')[0]


def _assert_ended_as_link_loss(store, owner, failed):
    """The pre-retry outcome of an unanswered persist: the link's loss, entry kept journaled."""
    assert isinstance(failed, WorkerAnswerTimeout)
    assert worker_error_reason(failed) == 'managed_worker_failed'
    assert store.journal['pending'][0]['sequence'] == owner.sends[0]['sequence']
    assert store.failure_link_lost is True
    with pytest.raises(WorkerOwnerLinkLost) as flushed:  # the turn-end flush the worker reports
        store.flush_token_counts()
    assert worker_error_reason(flushed.value) == 'managed_worker_failed'


def _stop_ack_seconds():
    from gateway.session_managed_worker import STOP_ACK_SECONDS
    return STOP_ACK_SECONDS


@pytest.mark.parametrize('fault', ['late', 'lost'])
def test_answer_timeout_then_success_keeps_the_worker_alive_and_writes_once(tmp_path, clock, fault):
    db, owner, store = _setup(tmp_path, clock, [fault])
    try:
        rows = [{'role': 'user', 'content': 'slow write'}]
        assert store.append_messages_batch('s', rows) == 1
        owner.join()
        assert rows[0]['_row_id'] > 0
        assert store.failure is None and store.journal['pending'] == []
        # The resend was the identical entry, resolved by the owner's receipt: one row, one receipt.
        assert len(owner.sends) == 2 and owner.sends[0] == owner.sends[1]
        assert _contents(db) == ['slow write'] and _receipts(db) == 1
        assert clock.waits == [rss.PERSIST_ANSWER_RETRY_DELAYS[0]]
        assert 'worker.adopt' not in owner.methods
        # Still alive: the next write takes the next sequence, and the turn closes cleanly.
        assert store.append_messages_batch('s', [{'role': 'assistant', 'content': 'after'}]) == 1
        assert owner.sends[2]['sequence'] == owner.sends[0]['sequence'] + 1
        assert store.flush_token_counts() is True
        assert store.finish()['status'] == 'terminal'
        assert _contents(db) == ['slow write', 'after']
    finally:
        owner.join()
        store.close()
        db.close()


def test_no_resend_starts_past_the_budget(tmp_path, clock):
    db, owner, store = _setup(tmp_path, clock, ['lost'] * 50)
    try:
        with pytest.raises(WorkerAnswerTimeout) as failed:
            store.append_messages_batch('s', [{'role': 'user', 'content': 'never answered'}])
        attempts = len(owner.sends)
        assert 3 < attempts < 10 and all(send == owner.sends[0] for send in owner.sends)
        assert max(clock.waits) <= max(rss.PERSIST_ANSWER_RETRY_DELAYS)
        # Every attempt started inside the budget (the first at 0, each after its 20 s answer wait
        # and backoff); the backoff that reached the budget started no further attempt.
        starts = [20 * i + sum(clock.waits[:i]) for i in range(attempts)]
        assert max(starts) < rss.PERSIST_ANSWER_RETRY_SECONDS
        assert clock.now == pytest.approx(20 * attempts + sum(clock.waits))
        _assert_ended_as_link_loss(store, owner, failed.value)
        assert _contents(db) == [] and _receipts(db) == 0
    finally:
        store._outbox_owner.close()
        db.close()


def test_a_resend_that_joined_a_failed_write_resends_again(tmp_path, clock):
    """The owner's write behind the first send ran out of writer-lock patience while a resend was
    joined to it, so that resend is answered storage_unavailable. The write has ended and nothing
    is wrong with the entry: the next resend starts a fresh write, which lands."""
    db, owner, store = _setup(tmp_path, clock, ['lost', WorkerPersistenceError('storage_unavailable')])
    try:
        assert store.append_messages_batch('s', [{'role': 'user', 'content': 'slow then failed'}]) == 1
        assert len(owner.sends) == 3 and all(send == owner.sends[0] for send in owner.sends)
        assert clock.waits == list(rss.PERSIST_ANSWER_RETRY_DELAYS[:2])
        assert store.failure is None and store.journal['pending'] == []
        assert _contents(db) == ['slow then failed'] and _receipts(db) == 1
    finally:
        store.close()
        db.close()


def test_storage_unavailable_answers_still_end_inside_the_budget(tmp_path, clock):
    faults = ['lost'] + [WorkerPersistenceError('storage_unavailable')] * 200
    db, owner, store = _setup(tmp_path, clock, faults)
    try:
        with pytest.raises(WorkerAnswerTimeout) as failed:
            store.append_messages_batch('s', [{'role': 'user', 'content': 'never lands'}])
        assert clock.now <= rss.PERSIST_ANSWER_RETRY_SECONDS + 1e-9  # no resend starts past the budget
        _assert_ended_as_link_loss(store, owner, failed.value)
    finally:
        store._outbox_owner.close()
        db.close()


@pytest.mark.parametrize('refusal', ['invalid_params', 'privacy_denied', 'stale_generation'])
def test_an_answered_refusal_ends_the_resends_and_keeps_the_entry(tmp_path, clock, refusal):
    db, owner, store = _setup(tmp_path, clock, ['lost', WorkerPersistenceError(refusal)])
    try:
        with pytest.raises(WorkerPersistenceError, match=refusal) as failed:
            store.append_messages_batch('s', [{'role': 'user', 'content': 'refused'}])
        assert len(owner.sends) == 2 and clock.waits == [rss.PERSIST_ANSWER_RETRY_DELAYS[0]]
        assert worker_error_reason(failed.value) == 'managed_worker_exception'
        # Sent once without an answer, it may have committed: a later privacy refusal cannot
        # disprove that, so it is never discarded and its sequence is never reused.
        assert store.journal['pending'][0]['sequence'] == owner.sends[0]['sequence']
    finally:
        store._outbox_owner.close()
        db.close()


@pytest.mark.parametrize('when', ['backoff', 'attempt'])
def test_a_stop_ends_the_resends_inside_the_stop_window(tmp_path, clock, when):
    faults = ['lost'] * 50
    if when == 'attempt':  # the Stop lands while the first resend awaits its answer
        faults[1] = lambda: (owner.stop_now(), 'lost')[1]
    else:  # the Stop lands during the second backoff
        clock.on_wait = lambda n: owner.stop_now() if n == 2 else None
    db, owner, store = _setup(tmp_path, clock, faults)
    try:
        with pytest.raises(WorkerAnswerTimeout) as failed:
            store.append_messages_batch('s', [{'role': 'user', 'content': 'stopped'}])
        assert clock.now - owner.stop_at <= (20 if when == 'attempt' else 0) <= _stop_ack_seconds()
        assert len(owner.sends) == 2  # no attempt starts after the Stop
        _assert_ended_as_link_loss(store, owner, failed.value)
    finally:
        store._outbox_owner.close()
        db.close()


@pytest.mark.parametrize('watch', ['none', 'finished'])
def test_without_a_watching_stop_reader_one_unanswered_send_ends_it(tmp_path, clock, watch):
    """Before execute() hands over its controls (the constructor's replay) and after the owner's
    finish (the reader has returned), a Stop could not end the resends, so none starts."""
    db, owner, store = _setup(tmp_path, clock, ['lost'] * 5, watched=watch != 'none')
    if watch == 'finished':
        owner.watch.finish.set()
    try:
        with pytest.raises(WorkerAnswerTimeout) as failed:
            store.append_messages_batch('s', [{'role': 'user', 'content': 'once'}])
        assert len(owner.sends) == 1 and clock.waits == []
        _assert_ended_as_link_loss(store, owner, failed.value)
    finally:
        store._outbox_owner.close()
        db.close()


def test_a_resend_to_a_replaced_owner_ends_without_readoption(tmp_path, clock):
    """The resend goes to the same owner only: a successor's stale_epoch ends it as the link's
    loss (the successor settles the execution), never a worker.adopt, which the admission fence
    refuses across epochs for a managed worker anyway."""
    db, owner, store = _setup(tmp_path, clock, ['late'])

    def replaced():
        owner.join()
        owner.epoch = begin_runtime_epoch(db, instance_id='successor')
        return WorkerPersistenceError('stale_epoch')

    owner.faults.append(replaced)
    try:
        with pytest.raises(WorkerAnswerTimeout) as failed:
            store.append_messages_batch('s', [{'role': 'user', 'content': 'committed late'}])
        assert owner.methods.count('worker.adopt') == 0 and len(owner.sends) == 2
        _assert_ended_as_link_loss(store, owner, failed.value)
    finally:
        owner.join()
        store._outbox_owner.close()
        db.close()


def test_final_persist_session_survives_a_slow_owner_write(tmp_path, clock, monkeypatch):
    """The turn's last ``_persist_session`` must not end the turn as session_persistence."""
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('OPENROUTER_API_KEY', 'test-key')
    from run_agent import AIAgent
    db, owner, store = _setup(tmp_path, clock, [])
    try:
        agent = AIAgent(api_key='test-key', base_url='https://openrouter.ai/api/v1', model='test/model',
                        session_id='s', platform='cli', session_db=store, quiet_mode=True,
                        skip_context_files=True, skip_memory=True, save_trajectories=False)
        owner.faults.append('late')
        messages = [{'role': 'user', 'content': 'question'},
                    {'role': 'assistant', 'content': 'final answer', 'finish_reason': 'stop'}]
        agent._persist_session(messages, [])
        owner.join()
        assert store.failure is None and store.journal['pending'] == []
        assert _contents(db) == ['question', 'final answer']
    finally:
        owner.join()
        store.close()
        db.close()


def test_a_stop_wakes_a_real_backoff_promptly(tmp_path, monkeypatch):
    """Wall clock: the backoff really waits on the worker's Stop event."""
    monkeypatch.setattr(rss, 'PERSIST_ANSWER_RETRY_DELAYS', (8.0,))
    db, owner, store = _setup(tmp_path, None, ['lost'] * 50)
    stopper = threading.Timer(0.2, owner.stop_now)
    try:
        stopper.start()
        with pytest.raises(WorkerAnswerTimeout):
            store.append_messages_batch('s', [{'role': 'user', 'content': 'stopped'}])
        assert time.monotonic() - owner.stop_at < 2.0 and len(owner.sends) == 1
    finally:
        stopper.cancel()
        store._outbox_owner.close()
        db.close()


def test_the_lease_refresher_does_not_wait_out_a_resend(tmp_path, monkeypatch):
    """The renewal cannot land before the unanswered entry (the owner fences sequence order), so
    the refresher's own patience bounds its wait: a busy result is a missed tick, never a lost
    lease, and the next tick renews once the entry has landed. A blocked write plus a blocked
    renewal therefore cannot outlast the lease's TTL."""
    from agent import turn_facade_lease
    from agent.turn_facade_lease import LEASE_TTL_SECONDS, DurableTurnLease
    monkeypatch.setattr(rss, 'PERSIST_ANSWER_RETRY_DELAYS', (0.5,))
    monkeypatch.setattr(turn_facade_lease, '_REFRESH_WRITE_PATIENCE_S', 0.2)
    db, owner, store = _setup(tmp_path, None, ['lost', 'lost', 'lost'])
    assert store.try_acquire_session_turn_lease('s', 'holder', ttl_seconds=LEASE_TTL_SECONDS)
    interrupts = []
    agent = SimpleNamespace(session_id='s', interrupt=lambda message, **kwargs: interrupts.append(message))
    lease = DurableTurnLease(agent, store, 's', 'holder', expires_at=time.time() + LEASE_TTL_SECONDS)
    lease.turn_active = True
    writer = threading.Thread(target=store.append_messages_batch, args=('s', [{'role': 'user', 'content': 'slow'}]))
    try:
        writer.start()
        deadline = time.monotonic() + 5
        while not owner.sends and time.monotonic() < deadline:
            time.sleep(0.01)
        started = time.monotonic()
        assert lease.refresh_tick() is None  # a missed tick while the resends run
        assert time.monotonic() - started < 1.0 and writer.is_alive()
        writer.join(10)
        assert not writer.is_alive() and len(owner.sends) == 4
        assert lease.refresh_tick() is None  # the entry landed: this tick renews
        assert interrupts == [] and lease.interrupt_message is None
        assert _contents(db) == ['slow']
    finally:
        writer.join(10)
        store.close()
        db.close()


def test_a_stop_ends_a_redial_through_a_restarting_owner(tmp_path, monkeypatch):
    """After an answer timeout the link is dropped, so a resend redials. An owner that is
    restarting keeps refusing for up to OWNER_RESTART_TIMEOUT (90 s); the worker's Stop ends that
    redial at once, as the owner link's loss."""
    from hermes_state_errors import GatewayOwnerRestartError
    rpc = rss.WorkerRPC(tmp_path)
    rpc.stopped = threading.Event()
    dials = []

    def refused(deadline):
        dials.append(deadline)
        raise ConnectionRefusedError('owner restarting')

    monkeypatch.setattr(rpc, '_dial', refused)
    stopper = threading.Timer(0.3, rpc.stopped.set)
    try:
        started = time.monotonic()
        stopper.start()
        with pytest.raises(GatewayOwnerRestartError, match='Stop while redialing') as failed:
            rpc('worker.persist', execution_id=EXECUTION, session_id='s', generation=0)
        assert time.monotonic() - started < 2.0 and len(dials) > 1
        assert worker_error_reason(failed.value) == 'managed_worker_failed'
    finally:
        stopper.cancel()


def test_a_child_store_resends_under_the_workers_stop_reader(tmp_path):
    from agent.runtime_session_child import reserve_child_store
    watch = SimpleNamespace(stopped=threading.Event(), finish=threading.Event())
    child_scope = {'session_id': 'child', 'execution_id': 'admission-worker:child-1', 'generation': 0}
    parent = SimpleNamespace(scope={'session_id': 's', 'execution_id': 'admission-worker:p', 'generation': 0},
                             rpc=lambda method, **params: {}, path=tmp_path / 'parent' / 'pending.json',
                             stop_watch=watch, _apply=lambda operation, payload: {'child': child_scope})
    child = reserve_child_store(parent)
    try:
        assert child.stop_watch is watch
    finally:
        child._outbox_owner.close()
