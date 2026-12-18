"""A cron fire's drain must not die on a concurrent session publish, and a drain that died anyway
must not strand the queued fire behind a firer that keeps polling it as live."""
import asyncio
from types import SimpleNamespace

import pytest

from hermes_state_runtime import RuntimeStoreError
from tests.waiting import async_wait_until


def test_off_loop_authorize_survives_a_concurrent_session_publish():
    from gateway.session_local import LocalSessionAdapter
    from gateway.session_local_recovery import local_source
    authority = SimpleNamespace(sessions={}, runner=SimpleNamespace())
    adapter = LocalSessionAdapter(authority)
    source = local_source(authority, 'session', 'cron-owner')
    adapter.register_source(source)

    class PublishedMeanwhile:
        @property
        def source(self):
            authority.sessions['new'] = SimpleNamespace(source=None)  # the owner loop publishes

    authority.sessions.update(other=PublishedMeanwhile(), session=SimpleNamespace(source=source))
    assert adapter.authorize_source(source)
    del authority.sessions['session']
    assert not adapter.authorize_source(source)


def test_runtime_work_count_survives_a_concurrent_session_publish(monkeypatch):
    from gateway import session_runtime_workers

    authority = SimpleNamespace(sessions={})

    class PublishedMeanwhile:
        route = 'r'

        @property
        def task(self):
            authority.sessions['new'] = SimpleNamespace(task=None, route='n')

    authority.sessions['s'] = PublishedMeanwhile()
    runner = SimpleNamespace(_running_agents={})
    monkeypatch.setattr(session_runtime_workers, 'all_authorities', lambda _runner: [authority])
    assert session_runtime_workers.uncounted_runtime_work(runner) == 0


@pytest.fixture
def owner(tmp_path, monkeypatch):
    from cron import jobs
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority
    from hermes_state import SessionDB
    from tests.fakes.runtime_owner import begin_runtime_epoch

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(jobs, 'get_job', lambda jid: {'id': jid, 'prompt': 'p', 'model': 'm'})
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    db = SessionDB(tmp_path / 'state.db')
    runner = SimpleNamespace(_draining=False, session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                             adapters={})
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', db=db,
                                 epoch=begin_runtime_epoch(db, instance_id='test'))
    runner.session_authority = authority
    scheduled = []
    monkeypatch.setattr(authority, '_schedule', lambda ref: scheduled.append(ref.session_id))
    yield authority, scheduled
    db.close()


async def _finished(exc):
    async def body():
        if exc is not None:
            raise exc
    task = asyncio.ensure_future(body())
    await asyncio.gather(task, return_exceptions=True)
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize('death, rearmed', [
    (RuntimeError('dictionary changed size during iteration'), True),  # the observed crash
    (RuntimeStoreError('unknown_execution'), False),  # a deliberate stop its recovery lifts
    (None, False),  # a drain that returned normally
])
async def test_status_poll_rearms_only_a_crashed_drain(owner, death, rearmed):
    from gateway import session_cron
    authority, scheduled = owner
    receipt = await session_cron.operation(
        authority, 'submit', {'job_id': 'job', 'request_id': 'fire', 'extra_prompt': None})
    scheduled.clear()
    authority.sessions[receipt['session_id']].task = await _finished(death)

    status = await session_cron.operation(authority, 'status', receipt)

    assert status['status'] == 'queued' and status['generation'] is None
    assert scheduled == ([receipt['session_id']] if rearmed else [])


@pytest.mark.asyncio
async def test_status_poll_leaves_a_live_drain_and_a_cancelled_fire_alone(owner):
    from gateway import session_cron
    from gateway.session_contract import SessionActor
    authority, scheduled = owner
    receipt = await session_cron.operation(
        authority, 'submit', {'job_id': 'job', 'request_id': 'fire', 'extra_prompt': None})
    live = authority.sessions[receipt['session_id']]
    gate = asyncio.Event()
    live.task = asyncio.ensure_future(gate.wait())
    scheduled.clear()
    try:
        assert (await session_cron.operation(authority, 'status', receipt))['status'] == 'queued'
        assert scheduled == []  # a live pump owns the head; no second drain
    finally:
        gate.set()
        await live.task

    # Cancel wins before any claim: the crashed pump is not re-armed for a settled fire.
    live.task = await _finished(RuntimeError('dictionary changed size during iteration'))
    actor = SessionActor('cron-owner', authority.profile_id,
                         frozenset({'session:create', 'session:submit', 'session:control'}), 'ticker')
    assert await session_cron.operation(authority, 'cancel', receipt, actor) == {'ok': True}
    scheduled.clear()  # cancel's own wake; only a status re-arm is under test
    status = await session_cron.operation(authority, 'status', receipt)
    assert status['status'] == 'terminal' and status['generation'] is None
    assert scheduled == []


@pytest.fixture
def real_drain(owner, monkeypatch):
    """The owner with its real ``_schedule``/``_drain``/claim; only the claimed turn's body is stubbed,
    recording each start and holding it open until the test releases it."""
    from gateway.session_authority import SessionAuthority
    authority, _ = owner
    monkeypatch.setattr(authority, '_schedule', SessionAuthority._schedule.__get__(authority))
    starts, release = [], asyncio.Event()

    async def run_claimed(ref, live, row):
        starts.append((row['admission_id'], row['generation']))
        await release.wait()
        return False
    monkeypatch.setattr(authority, '_run_claimed', run_claimed)
    return authority, starts, release


async def _stranded_fire(authority, monkeypatch, job_id='job'):
    """A fire queued behind a drain that died on the observed crash, before it claimed anything."""
    from gateway import session_cron
    schedule = authority._schedule
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    receipt = await session_cron.operation(
        authority, 'submit', {'job_id': job_id, 'request_id': 'fire', 'extra_prompt': None})
    monkeypatch.setattr(authority, '_schedule', schedule)
    authority.sessions[receipt['session_id']].task = await _finished(
        RuntimeError('dictionary changed size during iteration'))
    return receipt


@pytest.mark.asyncio
async def test_concurrent_polls_rearm_one_real_drain_that_starts_the_fire_exactly_once(real_drain, monkeypatch):
    from gateway import session_cron
    authority, starts, release = real_drain
    receipt = await _stranded_fire(authority, monkeypatch)
    live = authority.sessions[receipt['session_id']]

    polls = await asyncio.gather(*(session_cron.operation(authority, 'status', receipt) for _ in range(3)))
    # A poll whose read lands after the re-armed claim validly sees it started.
    assert 'queued' in {poll['status'] for poll in polls} <= {'queued', 'started'}
    await async_wait_until(lambda: starts, what='the re-armed drain starts the fire')
    rearmed = live.task
    status = await session_cron.operation(authority, 'status', receipt)
    assert live.task is rearmed  # a live pump is never replaced by a later poll
    release.set()
    await rearmed
    assert starts == [(receipt['admission_id'], 1)]
    assert status['status'] == 'started' and status['generation'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_first', [True, False], ids=['cancel_then_poll', 'start_then_cancel'])
async def test_cancel_and_rearmed_start_never_both_run_the_fire(real_drain, monkeypatch, cancel_first):
    from gateway import session_cron
    from gateway.session_contract import SessionActor
    authority, starts, release = real_drain
    receipt = await _stranded_fire(authority, monkeypatch)
    actor = SessionActor('cron-owner', authority.profile_id,
                         frozenset({'session:create', 'session:submit', 'session:control'}), 'ticker')
    if cancel_first:
        assert await session_cron.operation(authority, 'cancel', receipt, actor) == {'ok': True}
        status = await session_cron.operation(authority, 'status', receipt)
        # Cancel's own wake may run a real drain: let it finish, then nothing may have started.
        await asyncio.gather(authority.sessions[receipt['session_id']].task, return_exceptions=True)
        assert starts == []
        assert status['status'] == 'terminal' and status['generation'] is None
    else:
        await session_cron.operation(authority, 'status', receipt)
        await async_wait_until(lambda: starts, what='the re-armed drain starts the fire')
        assert await session_cron.operation(authority, 'cancel', receipt, actor) == {'ok': True}
        # The claim won: cancel latches a stop on that one execution instead of settling a second time.
        assert authority._cron_cancellations[receipt['admission_id']].is_set()
        assert starts == [(receipt['admission_id'], 1)]
    release.set()
    task = authority.sessions[receipt['session_id']].task
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('stopping', ['retiring', 'retired', 'draining', 'handover', 'shutdown'])
async def test_a_poll_that_shutdown_or_retirement_overtakes_starts_no_pump(owner, monkeypatch, stopping):
    from gateway import session_cron
    authority, scheduled = owner
    receipt = await session_cron.operation(
        authority, 'submit', {'job_id': 'job', 'request_id': 'fire', 'extra_prompt': None})
    authority.sessions[receipt['session_id']].task = await _finished(RuntimeError('crashed'))
    scheduled.clear()
    read = session_cron._read_admission

    def stop_while_reading(*args):
        # Retirement's one-time task join runs while the poll waits on its read.
        if stopping == 'draining':
            authority.runner._draining = True
        elif stopping == 'shutdown':
            # stop() publishes its stop task before _draining is set, and _draining is cleared again
            # after the authority join: the stop task alone must fence the re-arm.
            authority.runner._stop_task = object()
        elif stopping == 'handover':
            # A zero-cut handover released its token lock and has no stop task yet: it still
            # finishes its own chats, but the queued fire is left for the successor.
            authority.runner._draining = True
            authority.runner._zero_cut_handover_state = {'token_lock_released': True}
        else:
            setattr(authority, stopping, True)
        return read(*args)
    monkeypatch.setattr(session_cron, '_read_admission', stop_while_reading)

    status = await session_cron.operation(authority, 'status', receipt)

    assert status['status'] == 'queued' and scheduled == []  # rows stay queued for the next owner


@pytest.mark.asyncio
@pytest.mark.parametrize('drain', ['rearmed', 'submitted'])
@pytest.mark.parametrize('job_id', ['job', 'team:daily'])
async def test_a_released_handover_between_schedule_and_claim_leaves_the_fire_queued(
        real_drain, monkeypatch, drain, job_id):
    """A pump scheduled while admission was open claims after the handover released its token: the
    old owner still finishes its chats, but the queued fire is left for the successor."""
    from gateway import session_cron
    authority, starts, release = real_drain
    if drain == 'rearmed':
        receipt = await _stranded_fire(authority, monkeypatch, job_id)
        live = authority.sessions[receipt['session_id']]
        await live.claim_gate.acquire()
        assert (await session_cron.operation(authority, 'status', receipt))['status'] == 'queued'
    else:
        schedule = authority._schedule
        gates = []

        def schedule_behind_held_gate(ref):
            # The submit's own pump, scheduled while admission is open, waits on the claim gate.
            gate = authority.sessions[ref.session_id].claim_gate
            if not gates:
                gates.append(asyncio.ensure_future(gate.acquire()))
            schedule(ref)
        monkeypatch.setattr(authority, '_schedule', schedule_behind_held_gate)
        receipt = await session_cron.operation(
            authority, 'submit', {'job_id': job_id, 'request_id': 'fire', 'extra_prompt': None})
        await gates[0]
        live = authority.sessions[receipt['session_id']]
    pump = live.task
    assert pump is not None and not pump.done()

    authority.runner._draining = True
    authority.runner._zero_cut_handover_state = {'token_lock_released': True}
    live.claim_gate.release()
    await async_wait_until(lambda: pump.done() or starts, what='the pump claims or stops')
    release.set()
    await asyncio.gather(pump, return_exceptions=True)

    assert starts == []
    status = await session_cron.operation(authority, 'status', receipt)
    assert status['status'] == 'queued' and status['generation'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('marker', ['_stop_task', '_zero_cut_stop_task'])
async def test_shutdown_after_cron_preflight_still_fences_the_claim(real_drain, monkeypatch, marker):
    from gateway import session_authority, session_cron
    authority, starts, release = real_drain
    receipt = await _stranded_fire(authority, monkeypatch)
    claim = session_authority.claim_session_input

    def stop_before_write(*args, **kwargs):
        # The owner publishes its stop task while the claim waits for the writer, before _draining.
        setattr(authority.runner, marker, object())
        return claim(*args, **kwargs)

    monkeypatch.setattr(session_authority, 'claim_session_input', stop_before_write)
    release.set()
    await session_cron.operation(authority, 'status', receipt)
    await authority.sessions[receipt['session_id']].task

    assert getattr(authority.runner, marker) is not None and not authority.runner._draining
    assert starts == []
    status = await session_cron.operation(authority, 'status', receipt)
    assert status['status'] == 'queued' and status['generation'] is None


@pytest.mark.asyncio
async def test_released_owner_finishes_chat_with_a_cron_shaped_request_id(real_drain, tmp_path):
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from hermes_state_runtime import admit_session_input

    authority, starts, release = real_drain
    actor = SessionActor('owner', authority.profile_id, frozenset({'session:create', 'session:submit'}), 'cli')
    ref = create_local_session(authority, actor, {
        'request_id': 'chat', 'source': 'cli', 'cwd': str(tmp_path), 'model': 'm', 'toolsets': []})
    receipt = admit_session_input(authority.db, epoch=authority.epoch, principal_id=actor.subject,
                                  session_id=ref.session_id, request_id='cron:job:fire', payload={'text': 'hello'})
    authority.runner._draining = True
    authority.runner._zero_cut_handover_state = {'token_lock_released': True}
    release.set()
    authority._schedule(ref)
    await authority.sessions[ref.session_id].task
    assert starts == [(receipt['admission_id'], 1)]
