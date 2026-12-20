"""Lost topic turns settle without replay, and the verified FIFO keeps moving."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, SessionStore
from gateway.session_authority import LiveSession
from gateway.session_contract import SessionRef
from gateway.session_envelope import snapshot_native
from gateway.session_managed_worker import ManagedExecutionUnknown
from gateway.session_settlement_recovery import recover_failed_settlement
from persistence.conversation.messages import NewMessage
from tests.fixtures.storage_seed import seed_session
from tests.fakes.runtime_owner import initialize_session_authority
from tests.waiting import async_wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize('loss', ['boot', 'worker', 'settlement'])
@pytest.mark.parametrize('policy', ['disabled', 'enabled', 'route-denied'])
async def test_lost_chat_turn_recovers_in_place(tmp_path, monkeypatch, loss, policy):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    config = GatewayConfig.from_dict({'gateway': {'auto_discard_lost_chat_turns': policy != 'disabled'}})
    store = SessionStore(tmp_path / 'sessions', config)
    db = store._scoped_persistence()
    runner = SimpleNamespace(config=config, persistence=db, session_store=store, _draining=False)
    enabled = policy == 'enabled'
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='chat', chat_type='group',
                           thread_id='topic', user_id='user')
    route = store._generate_session_key(source)
    trace = []

    class Adapter:
        async def send(self, chat, text, *, metadata):
            assert (chat, metadata['thread_id']) == ('chat', 'topic')
            trace.append(('notice', text))

    adapter = Adapter()
    runner._adapter_for_source = runner._delivery_adapter_for = lambda source: adapter
    runner._thread_metadata_for_source = lambda source: {'thread_id': source.thread_id}
    # Deny just the sender of the lost input, not its queued followers. Change authorization
    # after admission: a stored envelope is not proof the sender is still allowed.
    denied = False
    runner._is_user_authorized_for_source = lambda source, **kwargs: not (denied and source.user_id == 'lost-user')
    runner._adapter_flag = lambda *args: False
    runner._adapter_profile_for_source = lambda source: None
    runner._authorization_home_for_source = lambda source: None
    seed_session(db, 's', 'telegram')
    authority = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    monkeypatch.setattr(store, 'lookup_by_session_key',
                        lambda key: SimpleNamespace(session_id='s') if key == route else None)
    authority.sessions['s'] = LiveSession(source, route)
    ref = SessionRef('p', 's')

    def admit(text):
        sender = replace(source, user_id='lost-user') if text == 'LOST' else source
        payload = snapshot_native(runner, MessageEvent(text=text, source=sender, message_id=text))
        record, _ = db.admissions.admit(epoch=authority.epoch, principal_id='messaging:test',
                                   session_id='s', request_id=text, payload=payload)
        return record.admission_id

    try:
        lost, first, second = map(admit, ('LOST', 'ONE', 'TWO'))

        async def execute(owner, ref, row):
            nonlocal denied
            text = row['payload']['text']
            if text == 'LOST':
                denied = policy == 'route-denied'
            trace.append(('run', text))
            db.messages.append('s', NewMessage(role='user', content=text))
            if text == 'LOST' and loss == 'worker':
                await recover_failed_settlement(owner, row)
                raise ManagedExecutionUnknown('managed_worker_unknown')
            db.messages.append('s', NewMessage(role='assistant', content='ACK ' + text))
            return 'ACK ' + text

        monkeypatch.setattr('gateway.session_finite.execute_finite_admission', execute)
        if loss == 'boot':
            claimed = db.admissions.claim(epoch=authority.epoch, session_id='s')
            assert claimed and claimed.admission_id == lost
            db.messages.append('s', NewMessage(role='user', content='LOST'))
            authority = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
            denied = policy == 'route-denied'
            verdict = await authority.recover_native_sessions([('s', source, adapter)])
            # Startup schedules the verified route. The drain rechecks the lost sender before settlement.
            assert verdict == {'s': 'unknown_execution' if policy == 'disabled' else 'ready'}
        else:
            if loss == 'settlement':
                from gateway.session_settlement_recovery import settle_with_retry

                async def fail_once(owner, live, ref, row, *args):
                    if row['admission_id'] == lost:
                        raise OSError('simulated failed settlement write')
                    return await settle_with_retry(owner, live, ref, row, *args)

                monkeypatch.setattr('gateway.session_settlement_recovery.settle_with_retry', fail_once)
            authority._schedule(ref)
        live = authority.sessions.get('s')
        if live is not None and live.task is not None:
            await async_wait_until(live.task.done, what='topic drain')
            live.task.result()
        notices = [m.content for m in db.messages.read_transcript('s') if m.display_kind == 'failed_turn']
        statuses = {row.admission_id: (row.status, row.outcome) for row in
                    db.admissions.list(session_id='s', pending_only=False)}
        # The current gateway batches compatible followers into one execution while
        # retaining their individual admission receipts and FIFO settlement.
        assert [text for kind, text in trace if kind == 'run'] == (
            ([] if loss == 'boot' else ['LOST']) + (['ONE\n\nTWO'] if enabled else []))
        if not enabled:
            assert statuses[lost] == ('unknown', None)
            assert statuses[first] == statuses[second] == ('queued', None)
            assert not notices
            return
        assert statuses[lost] == ('terminal', 'completed' if loss == 'settlement' else 'interrupted')
        assert statuses[first] == statuses[second] == ('terminal', 'completed')
        if loss == 'settlement':
            from gateway.session_results import admission_result
            captured = admission_result(db, lost)
            assert captured is not None and captured['result']['final_response'] == 'ACK LOST'
            assert not notices
        else:
            assert len(notices) == 1 and 'was not re-run' in notices[0]
            assert trace.count(('notice', notices[0])) == 1
            follower_run = next(i for i, item in enumerate(trace)
                                if item[0] == 'run' and item[1].startswith('ONE'))
            assert trace.index(('notice', notices[0])) < follower_run
        print(f'{loss}: {statuses[lost]}, followers completed in order, trace={trace!r}')
    finally:
        store.close_all_db_handles()
