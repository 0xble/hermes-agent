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
        with pytest.raises(AuthorityRefusal, match='admission_conflict'):
            waiter.result()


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
        with pytest.raises(AuthorityRefusal, match='admission_conflict'):
            waiter.result()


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


def _observe_next_cancel(authority, monkeypatch):
    entered = asyncio.Event()
    commit = authority._commit_cancel

    async def competing(*args, **kwargs):
        entered.set()
        return await commit(*args, **kwargs)

    monkeypatch.setattr(authority, '_commit_cancel', competing)
    return entered


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit_first', [False, True])
async def test_rejected_refusal_does_not_consume_concurrent_cancel(tmp_path, monkeypatch, explicit_first):
    import threading
    from gateway import session_finite, session_queue_hold

    db, authority = _authority(tmp_path, monkeypatch)
    cancel = authority.persistence.admissions.cancel
    entered = asyncio.Event()
    finish = threading.Event()
    loop = asyncio.get_running_loop()
    frames, executed = [], []

    def race(**kwargs):
        monkeypatch.setattr(authority.persistence.admissions, 'cancel', cancel)
        row = cancel(**kwargs)
        loop.call_soon_threadsafe(entered.set)
        assert finish.wait(5)
        return row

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
        from tests.gateway.test_session_authority_cancel_settlement import ACTOR
        operations = [authority._refuse_head(REF, live, head.admission_id, 'admission_conflict'),
                      authority.cancel_queued(ACTOR, REF, head.admission_id)]
        first = asyncio.create_task(operations[explicit_first])
        await asyncio.wait_for(entered.wait(), 5)
        await _submit(authority, 'follower')
        del authority._schedule
        competing = _observe_next_cancel(authority, monkeypatch)
        second = asyncio.create_task(operations[not explicit_first])
        await asyncio.wait_for(competing.wait(), 5)
        finish.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), 5)
        row = results[not explicit_first]
        assert (row.status, row.outcome) == ('terminal', 'cancelled')
        assert waiter.done() and waiter.result() is None
        await asyncio.wait_for(live.task, 5)
        assert executed == ['follower']
        assert len([f for f in frames if f['params']['type'] == 'message.complete'
                    and f['params']['admission_id'] == head.admission_id]) == 1

@pytest.mark.asyncio
@pytest.mark.parametrize('delay', ['receipt', 'publication', 'ambiguous'])
async def test_explicit_replay_preserves_conflict_settlement(tmp_path, monkeypatch, delay):
    import threading
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR

    db, authority = _authority(tmp_path, monkeypatch)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    frames = []
    receipt, cancel = authority.receipt, authority.persistence.admissions.cancel

    async def delayed(*args):
        before = await receipt(*args)
        entered.set()
        assert await asyncio.to_thread(release.wait, 5)
        return before

    def after_commit(**kwargs):
        monkeypatch.setattr(authority.persistence.admissions, 'cancel', cancel)
        row = cancel(**kwargs)
        if delay == 'ambiguous':
            raise StoreContention('lost commit response')
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return row

    with db:
        authority._schedule = lambda ref: None
        key = (await _submit(authority, 'stale')).admission_id
        live = authority.sessions['s']
        live.event_stream.observers.add(frames.append)
        waiter = authority.waiters[key] = loop.create_future()
        if delay == 'receipt':
            monkeypatch.setattr(authority, 'receipt', delayed)
            explicit = asyncio.create_task(authority.cancel_queued(ACTOR, REF, key))
            await asyncio.wait_for(entered.wait(), 5)
            await authority._refuse_head(REF, live, key, 'admission_conflict')
            release.set()
            await explicit
        else:
            monkeypatch.setattr(authority.persistence.admissions, 'cancel', after_commit)
            refusal = asyncio.create_task(authority._refuse_head(REF, live, key, 'admission_conflict'))
            if delay == 'ambiguous':
                with pytest.raises(StoreContention):
                    await refusal
                await authority.cancel_queued(ACTOR, REF, key)
            else:
                await asyncio.wait_for(entered.wait(), 5)
                competing = _observe_next_cancel(authority, monkeypatch)
                explicit = asyncio.create_task(authority.cancel_queued(ACTOR, REF, key))
                await asyncio.wait_for(competing.wait(), 5)
                release.set()
                await asyncio.gather(refusal, explicit)
        with pytest.raises(AuthorityRefusal, match='admission_conflict'):
            waiter.result()
        assert len([f for f in frames if f['params']['type'] == 'message.complete']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [False, True])
async def test_rehomed_cancellation_settles_only_at_destination(tmp_path, monkeypatch, explicit):
    import threading
    from gateway import session_finite
    from gateway.session_authority import LiveSession
    from gateway.session_contract import SessionRef, Submission
    from tests.fixtures.storage_seed import seed_session
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR

    db, authority = _authority(tmp_path, monkeypatch)
    loop = asyncio.get_running_loop()
    moved, release = asyncio.Event(), threading.Event()
    source_frames, destination_frames, executed = [], [], []
    admissions = authority.persistence.admissions
    cancel = admissions.cancel

    def relocate(**kwargs):
        monkeypatch.setattr(admissions, 'cancel', cancel)
        assert admissions.rehome_queued(epoch=authority.epoch, old_session_id='s', new_session_id='next',
                                        principal_prefix='human') == [key]
        try:
            return cancel(**kwargs)
        finally:
            loop.call_soon_threadsafe(moved.set)
            assert release.wait(5)

    async def execute(owner, ref, row):
        executed.append((ref.session_id, row['request_id']))
        return 'done'

    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    with db:
        authority._schedule = lambda ref: None
        seed_session(authority.persistence, 'next', 'test')
        dest = SessionRef('owned', 'next')
        source = authority.sessions['s']
        target = authority.sessions['next'] = LiveSession(source.source, 'other')
        source.event_stream.observers.add(source_frames.append)
        target.event_stream.observers.add(destination_frames.append)
        key = (await _submit(authority, 'stale')).admission_id
        waiter = authority.waiters[key] = loop.create_future()
        monkeypatch.setattr(admissions, 'cancel', relocate)
        first = asyncio.create_task(authority.cancel_queued(ACTOR, REF, key) if explicit else
                                    authority._refuse_head(REF, source, key, 'admission_conflict'))
        await asyncio.wait_for(moved.wait(), 5)
        await authority.submit(ACTOR, Submission(request_id='next-input', ref=dest,
                                                  payload={'text': 'next'}, intent='queue'))
        del authority._schedule
        competing = _observe_next_cancel(authority, monkeypatch)
        second = asyncio.create_task(authority._refuse_head(dest, target, key, 'admission_conflict'))
        await asyncio.wait_for(competing.wait(), 5)
        release.set()
        if explicit:
            with pytest.raises(AuthorityRefusal, match='not_found'):
                await first
        else:
            await first
        await second
        with pytest.raises(AuthorityRefusal, match='admission_conflict'):
            waiter.result()
        assert target.task is not None
        await asyncio.wait_for(target.task, 5)
        assert executed == [('next', 'next-input')]
        for stream, count in ((source_frames, 0), (destination_frames, 1)):
            assert len([f for f in stream if f['params']['type'] == 'message.complete'
                        and f['params']['admission_id'] == key]) == count