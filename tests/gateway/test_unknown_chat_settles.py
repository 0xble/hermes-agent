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

    from gateway.config import PlatformConfig
    from tests.gateway.test_command_bypass_active_session import _StubAdapter
    from gateway.platforms.base import SendResult

    class Adapter(_StubAdapter):
        async def send(self, chat_id, content, *, metadata, **kwargs):
            assert (chat_id, metadata['thread_id']) == ('chat', 'topic')
            trace.append(('notice', content))
            return SendResult(success=True, message_id='notice')

    adapter = Adapter(PlatformConfig(enabled=True, token='fixture', typing_indicator=False), Platform.TELEGRAM)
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
            # Recovery now checks the lost sender before it schedules the follower.
            assert verdict == {'s': 'ready' if enabled else 'unknown_execution'}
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
            from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE
            import asyncio
            await asyncio.gather(*list(getattr(authority, 'lost_turn_notices', ())))
            assert notices == [LOST_CHAT_TURN_NOTICE]
            assert [text for kind, text in trace if kind == 'notice'] == [f'⚠️ {LOST_CHAT_TURN_NOTICE}']
        print(f'{loss}: {statuses[lost]}, followers completed in order, trace={trace!r}')
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["none", "principal", "sender", "route", "stop", "automation"])
async def test_recovery_checks_every_member_of_the_lost_execution(tmp_path, monkeypatch, changed):
    from copy import deepcopy

    from gateway.session_lost_chat import verified_chat

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat", chat_type="group",
                           thread_id="topic", user_id="user")
    config = GatewayConfig.from_dict({"gateway": {"auto_discard_lost_chat_turns": True}})
    store = SessionStore(tmp_path / "sessions", config)
    runner = SimpleNamespace(config=config, session_store=store, _adapter_for_source=lambda src: adapter,
                             _is_user_authorized_for_source=lambda src, **kwargs: True,
                             _adapter_flag=lambda *args: False, _adapter_profile_for_source=lambda src: None,
                             _authorization_home_for_source=lambda src: None)
    adapter = object()
    route = store._generate_session_key(source)
    live = LiveSession(source, route)
    ref = SessionRef('p', 's')
    authority = SimpleNamespace(runner=runner, _drain_stopping=lambda ref, live: False,
                                route_epoch=lambda route: int(changed == "stop"), physical_target=lambda ref: "s")

    async def verify(runner, payload, target, source, adapter):
        return source, route

    monkeypatch.setattr("gateway.session_envelope.check_native_route", verify)
    try:
        event = MessageEvent(text="first", source=source, message_id="first")
        row = {"principal_id": "messaging:test", "payload": snapshot_native(runner, event)}
        other = deepcopy(row)
        native = other["payload"]["native_text_v1"]
        other["payload"]["text"] = "second"
        native["event"]["message_id"] = "second"
        mutations = {
            "principal": (other, "principal_id", "messaging:other"),
            "sender": (native["source"], "user_id", "other"),
            "route": (native, "route", "foreign"),
            "automation": (native, "automation", {}),
        }
        if changed in mutations:
            target, field, value = mutations[changed]
            target[field] = value
        assert await verified_chat(authority, ref, [row, other], live, 0) == (changed == "none")
    finally:
        store.close_all_db_handles()
