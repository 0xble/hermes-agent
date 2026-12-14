"""A cron fire's drain must not die on a concurrent session publish, and a drain that died anyway
must not strand the queued fire behind a firer that keeps polling it as live."""
import asyncio
from types import SimpleNamespace

import pytest

from hermes_state_runtime import RuntimeStoreError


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
            return None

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
            return None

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


@pytest.mark.asyncio
async def test_rearmed_drain_claims_the_stranded_fire_exactly_once(owner):
    """After the re-arm the durable head claim is the only start: a second claimer gets nothing."""
    from gateway import session_cron
    from hermes_state_runtime import claim_session_input
    authority, scheduled = owner
    receipt = await session_cron.operation(
        authority, 'submit', {'job_id': 'job', 'request_id': 'fire', 'extra_prompt': None})
    authority.sessions[receipt['session_id']].task = await _finished(RuntimeError('crashed'))
    scheduled.clear()
    await session_cron.operation(authority, 'status', receipt)
    assert scheduled == [receipt['session_id']]

    first = claim_session_input(authority.db, epoch=authority.epoch, session_id=receipt['session_id'])
    second = claim_session_input(authority.db, epoch=authority.epoch, session_id=receipt['session_id'])
    assert isinstance(first, dict)
    assert first['admission_id'] == receipt['admission_id'] and first['generation'] == 1
    assert second is None
    assert (await session_cron.operation(authority, 'status', receipt))['status'] == 'started'
