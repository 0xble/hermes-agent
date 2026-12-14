"""A preclaim ``admission_conflict`` settles that head instead of pausing its FIFO for good."""
import asyncio

import pytest

from persistence.core.errors import AuthorityRefusal
from persistence.core.errors import StoreContention
from tests.gateway.test_session_authority_cancel_settlement import REF, _authority, _submit


@pytest.mark.asyncio
async def test_conflicted_head_settles_with_its_refusal_and_the_successor_runs(tmp_path, monkeypatch):
    from gateway import session_api_turn, session_finite
    from gateway.config import Platform

    db, authority = _authority(tmp_path, monkeypatch, platform=Platform.API_SERVER)
    executed = []

    def check_api_turn(authority, ref, payload):
        if payload['text'] == 'stale':
            raise AuthorityRefusal('admission_conflict')  # its route moved under it, on every drain
    monkeypatch.setattr(session_api_turn, 'check_api_turn', check_api_turn)

    async def execute(authority, ref, row):
        executed.append(row['payload']['text'])
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)

    with db:
        authority._schedule = lambda ref: None
        head = await _submit(authority, 'stale')
        await _submit(authority, 'follower')
        waiter = authority.waiters.setdefault(head.admission_id, asyncio.get_running_loop().create_future())
        del authority._schedule
        authority._schedule(REF)
        await asyncio.wait_for(authority.sessions['s'].task, 5)

        assert executed == ['follower']
        statuses = {r.request_id: (r.status, r.outcome)
                    for r in authority.persistence.admissions.list(session_id='s', pending_only=False)}
        assert statuses == {'stale': ('terminal', 'cancelled'), 'follower': ('terminal', 'completed')}
        assert waiter.exception().reason == 'admission_conflict'


@pytest.mark.asyncio
async def test_refusal_write_storage_error_retries_and_still_settles_that_head(tmp_path, monkeypatch):
    from gateway import session_api_turn, session_authority, session_finite
    from gateway.config import Platform

    db, authority = _authority(tmp_path, monkeypatch, platform=Platform.API_SERVER)
    monkeypatch.setattr(session_authority, '_CLAIM_RETRY_MIN_S', 0.0)
    executed, cancels = [], []

    def check_api_turn(authority, ref, payload):
        if payload['text'] == 'stale':
            raise AuthorityRefusal('admission_conflict')
    monkeypatch.setattr(session_api_turn, 'check_api_turn', check_api_turn)

    async def execute(authority, ref, row):
        executed.append(row['payload']['text'])
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)

    cancel = authority.persistence.admissions.cancel

    def locked_once(**kwargs):
        cancels.append(kwargs['admission_id'])
        if len(cancels) == 1:
            raise StoreContention('database is locked')
        return cancel(**kwargs)
    monkeypatch.setattr(authority.persistence.admissions, 'cancel', locked_once)

    with db:
        authority._schedule = lambda ref: None
        head = await _submit(authority, 'stale')
        await _submit(authority, 'follower')
        waiter = authority.waiters.setdefault(head.admission_id, asyncio.get_running_loop().create_future())
        del authority._schedule
        authority._schedule(REF)
        await asyncio.wait_for(authority.sessions['s'].task, 5)

        assert cancels == [head.admission_id, head.admission_id]
        assert executed == ['follower']
        statuses = {r.request_id: (r.status, r.outcome)
                    for r in authority.persistence.admissions.list(session_id='s', pending_only=False)}
        assert statuses == {'stale': ('terminal', 'cancelled'), 'follower': ('terminal', 'completed')}
        assert waiter.exception().reason == 'admission_conflict'


@pytest.mark.asyncio
async def test_storage_error_after_the_refusal_commits_still_publishes_its_completion_once(tmp_path, monkeypatch):
    from gateway import session_api_turn, session_authority, session_finite, session_queued_controls
    from gateway.config import Platform

    db, authority = _authority(tmp_path, monkeypatch, platform=Platform.API_SERVER)
    monkeypatch.setattr(session_authority, '_CLAIM_RETRY_MIN_S', 0.0)
    executed, frames, committed = [], [], []

    def check_api_turn(authority, ref, payload):
        if payload['text'] == 'stale':
            raise AuthorityRefusal('admission_conflict')
    monkeypatch.setattr(session_api_turn, 'check_api_turn', check_api_turn)

    async def execute(authority, ref, row):
        executed.append(row['payload']['text'])
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)

    cancel, rows = authority.persistence.admissions.cancel, session_queued_controls.pending_rows

    def cancel_and_note(**kwargs):
        row = cancel(**kwargs)
        committed.append(row.status)
        return row

    def locked_once_after_the_commit(*args, **kwargs):
        if committed == ['terminal']:
            committed.append('locked')
            raise StoreContention('database is locked')  # inside the settlement's pending read
        return rows(*args, **kwargs)
    monkeypatch.setattr(authority.persistence.admissions, 'cancel', cancel_and_note)
    monkeypatch.setattr(session_queued_controls, 'pending_rows', locked_once_after_the_commit)

    with db:
        authority._schedule = lambda ref: None
        head = await _submit(authority, 'stale')
        await _submit(authority, 'follower')
        authority.sessions['s'].event_stream.observers.add(frames.append)
        del authority._schedule
        authority._schedule(REF)
        await asyncio.wait_for(authority.sessions['s'].task, 5)

        assert 'locked' in committed
        assert executed == ['follower']
        completions = [f['params'] for f in frames if f['params']['type'] == 'message.complete'
                       and f['params']['admission_id'] == head.admission_id]
        assert len(completions) == 1, frames
        assert completions[0]['payload']['outcome'] == 'cancelled'
        assert head.admission_id not in authority.cancel_obligations
        assert head.admission_id not in authority.refusal_obligations


@pytest.mark.asyncio
@pytest.mark.parametrize('when', ['recheck', 'retry', 'retire', 'rehome'])
async def test_refusal_preserves_stopped_or_retiring_input(tmp_path, monkeypatch, when):
    from gateway import session_api_turn, session_authority, session_queue_hold
    from gateway.config import Platform

    db, authority = _authority(tmp_path, monkeypatch, platform=Platform.API_SERVER)
    monkeypatch.setattr(session_authority, '_CLAIM_RETRY_MIN_S', 0.0)
    loop = asyncio.get_running_loop()
    checks = []
    cancel = authority.persistence.admissions.cancel

    async def stop():
        assert session_queue_hold.hold(authority, REF, 0)

    def conflict(owner, ref, payload):
        checks.append(payload['text'])
        if len(checks) == 2 and when == 'recheck':
            asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=5)
        raise AuthorityRefusal('admission_conflict')

    def interrupt(**kwargs):
        monkeypatch.setattr(authority.persistence.admissions, 'cancel', cancel)
        if when == 'retry':
            asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=5)
            raise StoreContention('locked')
        if when == 'retire':
            authority.retiring = True
        if when == 'rehome':
            moved = authority.persistence.admissions.rehome_queued(
                epoch=authority.epoch, old_session_id='s', new_session_id='next', principal_prefix='human')
            assert moved == [kwargs['admission_id']]
        return cancel(**kwargs)

    monkeypatch.setattr(session_api_turn, 'check_api_turn', conflict)
    monkeypatch.setattr(authority.persistence.admissions, 'cancel', interrupt)
    with db:
        authority._schedule = lambda ref: None
        from tests.fixtures.storage_seed import seed_session
        seed_session(authority.persistence, 'next', 'test')
        head = await _submit(authority, 'stale')
        await asyncio.wait_for(authority._drain(REF), 5)
        assert checks == ['stale', 'stale']
        assert authority.persistence.admissions.get(admission_id=head.admission_id).status == 'queued'
        assert head.admission_id not in authority.cancel_obligations
        assert head.admission_id not in authority.refusal_obligations


@pytest.mark.asyncio
async def test_conflict_cancellation_stops_on_lost_ownership(tmp_path, monkeypatch):
    from gateway import session_api_turn
    from gateway.config import Platform

    db, authority = _authority(tmp_path, monkeypatch, platform=Platform.API_SERVER)
    attempts = []

    def conflict(authority, ref, payload):
        raise AuthorityRefusal('admission_conflict')

    def revoked(**kwargs):
        attempts.append(kwargs['admission_id'])
        assert len(attempts) == 1, 'stale owner retried cancellation'
        raise AuthorityRefusal('stale_epoch')

    monkeypatch.setattr(session_api_turn, 'check_api_turn', conflict)
    monkeypatch.setattr(authority.persistence.admissions, 'cancel', revoked)
    with db:
        authority._schedule = lambda ref: None
        head = await _submit(authority, 'stale')
        waiter = authority.waiters.setdefault(head.admission_id, asyncio.get_running_loop().create_future())
        await asyncio.wait_for(authority._drain(REF), 5)
        assert attempts == [head.admission_id]
        assert waiter.exception().reason == 'stale_epoch'
        assert authority.persistence.admissions.get(admission_id=head.admission_id).status == 'queued'
        assert head.admission_id not in authority.cancel_obligations
        assert head.admission_id not in authority.refusal_obligations


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit_first', [False, True])
async def test_rejected_refusal_does_not_consume_concurrent_cancel(tmp_path, monkeypatch, explicit_first):
    import threading
    from gateway import session_finite, session_queue_hold

    db, authority = _authority(tmp_path, monkeypatch)
    cancel = authority.persistence.admissions.cancel
    rejected, started = asyncio.Event(), asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()
    frames, executed = [], []

    def race(**kwargs):
        if kwargs.get('accept'):
            row = None if explicit_first else cancel(**kwargs)
            loop.call_soon_threadsafe(rejected.set)
            asyncio.run_coroutine_threadsafe(started.wait(), loop).result(timeout=5)
            return cancel(**kwargs) if explicit_first else row
        row = cancel(**kwargs) if explicit_first else None
        loop.call_soon_threadsafe(started.set)
        assert finish.wait(5)
        return row if explicit_first else cancel(**kwargs)

    async def execute(owner, ref, row):
        executed.append(row['payload']['text'])
        return 'done'

    monkeypatch.setattr(authority.persistence.admissions, 'cancel', race)
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    with db:
        authority._schedule = lambda ref: None
        head = await _submit(authority, 'stale')
        live = authority.sessions['s']
        live.event_stream.observers.add(frames.append)
        waiter = authority.waiters.setdefault(head.admission_id, loop.create_future())
        if not explicit_first:
            assert session_queue_hold.hold(authority, REF, 0)
        refusal = asyncio.create_task(authority._refuse_head(REF, live, head.admission_id, 'admission_conflict'))
        await asyncio.wait_for(rejected.wait(), 5)
        await _submit(authority, 'follower')
        del authority._schedule
        explicit = asyncio.create_task(authority._commit_cancel(REF, head.admission_id, head))
        try:
            await asyncio.wait_for(refusal, 5)
        finally:
            finish.set()
        row = await asyncio.wait_for(explicit, 5)
        assert (row['status'], row['outcome']) == ('terminal', 'cancelled')
        assert waiter.done() and waiter.result() is None
        await asyncio.wait_for(live.task, 5)
        assert executed == ['follower']
        assert len([f for f in frames if f['params']['type'] == 'message.complete'
                    and f['params']['admission_id'] == head.admission_id]) == 1
