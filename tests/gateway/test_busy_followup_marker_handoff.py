"""A busy follow-up's crash marker survives until its reply is in the delivery ledger (N49).

The first message's adapter lifecycle adopts its turn's durable active-turn marker and releases
it only once the reply is ledgered, so a kill between the terminal commit and the ledger write
leaves a marked turn whose persisted reply the next boot sends. A follow-up sent while the
session is busy goes through ``dispatch_shared_busy`` instead and must get the same hand-off.
Real GatewayRunner, adapter, SessionAuthority, drain and ``execute_admission`` over SQLite; only
the agent turn is a stand-in that marks the turn active like ``_hmwa_prepare_turn`` does.
"""
import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform

from tests.gateway.test_shared_busy_receive_loop import Adapter
from tests.waiting import async_wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize(('platform', 'expected_ids'), [
    (Platform.TELEGRAM, ('sent-1', 'sent-2')),
    (Platform.SLACK, ('1700000000.000001', '1700000000.000002')),
])
async def test_delivery_handoff_preserves_marker_and_assistant_identity(monkeypatch, platform, expected_ids):
    from gateway.outbound_reply import stamp_gateway_assistant_entry
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from tests.fakes.runtime_owner import initialize_session_authority
    from gateway.session_results import execution_result

    monkeypatch.setenv(f'{platform.value.upper()}_ALLOWED_USERS', 'fixture-user')
    runner = GatewayRunner(GatewayConfig())
    adapter = Adapter(platform)
    adapter.gateway_runner = runner  # as GatewayRunner._create_adapter binds every adapter
    runner.adapters = {platform: adapter}
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id='busy-chat', chat_type='dm', user_id='fixture-user')
    key = runner.session_store._generate_session_key(source)
    gate = asyncio.Event()

    async def turn(event, source, quick_key, run_generation):
        await runner._mark_durable_active_turn(event, quick_key)
        adapter.turn_started[event.text].set()
        if event.text == 'one':
            await gate.wait()
        reply = {'role': 'assistant', 'content': 'reply to ' + event.text}
        stamp_gateway_assistant_entry(reply, event)
        await runner.async_session_store.append_to_transcript(runner.session_store._entries[key].session_id, reply)
        captured = execution_result.get()
        assert captured is not None
        captured['result'] = {'final_response': reply['content'], 'messages': [reply]}
        return reply['content']
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)

    marker_at_ledger = {}
    record = adapter._record_delivery_obligation

    async def ledger(event, session_key, text, *args, **kwargs):
        # A kill right here must still leave this turn marked: the reply is not yet owed by a row.
        marker_at_ledger[text] = runner.session_store._entries[key].active_turn_token
        return await record(event, session_key, text, *args, **kwargs)
    monkeypatch.setattr(adapter, '_record_delivery_obligation', ledger)

    await adapter.handle_message(MessageEvent(text='one', source=source, message_id='m1'))
    await asyncio.wait_for(adapter.turn_started['one'].wait(), 5)
    await asyncio.wait_for(adapter.handle_message(MessageEvent(text='two', source=source, message_id='m2')), 5)
    gate.set()
    await async_wait_until(lambda: 'reply to two' in adapter.sent and not adapter._background_tasks, 15)
    assert adapter.sent == ['reply to one', 'reply to two']
    assert marker_at_ledger['reply to one'] is not None
    assert marker_at_ledger['reply to two'] is not None, 'the busy follow-up released its marker before the ledger write'
    await async_wait_until(lambda: runner.session_store._entries[key].active_turn_token is None, timeout=5)
    await asyncio.gather(*tuple(getattr(runner.session_store, '_outbound_stamp_tasks', ())))
    rows = authority.persistence.messages.read_transcript(runner.session_store._entries[key].session_id)
    assert [(row.content, row.platform_message_id) for row in rows if row.role == 'assistant'] == [
        ('reply to one', expected_ids[0]), ('reply to two', expected_ids[1]),
    ]


@pytest.mark.asyncio
async def test_unsettled_reply_identity_stays_with_the_owed_answer():
    from gateway.outbound_reply import reply_uid_for_final
    from gateway.session_ingress import _hand_over_turn_marker, retain_unsettled_delivery

    execution = SimpleNamespace(_transcript_message_uid='assistant-row', voice_reply_consumed=False)
    waiter = SimpleNamespace()
    delivery = (object(), execution, 'route', 'captured answer', None)
    authority = SimpleNamespace(marker_adopters={'turn': waiter}, waiter_replies={'turn': delivery})

    await _hand_over_turn_marker(authority, 'turn', execution)
    assert reply_uid_for_final(waiter, {}) == 'assistant-row'

    # A failed settlement gives the waiter a pause notice instead of the answer.
    retain_unsettled_delivery(authority, 'turn')
    assert reply_uid_for_final(waiter, {}) is None
    retained_event = authority.unsettled_deliveries['turn'][1]
    assert reply_uid_for_final(retained_event, {}) == 'assistant-row'
