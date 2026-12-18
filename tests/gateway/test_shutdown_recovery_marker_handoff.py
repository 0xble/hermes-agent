"""Shutdown's recovery decision follows the crash marker across native FIFO handoffs.

When both bounded resume-marker writes miss their deadlines, the interrupted turn's active-turn
token is the only durable interruption evidence. Native FIFO turns run on a restored event and hand
that token to the adapter event that sends the reply, so the decision must move with the token.
Real GatewayRunner, adapter, SessionAuthority and drain over SQLite; only the agent turn is a
stand-in that marks the turn active like ``_hmwa_prepare_turn`` does.
"""
import asyncio
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform

from tests.gateway.test_shared_busy_receive_loop import Adapter
from tests.waiting import async_wait_until


@pytest.mark.asyncio
@pytest.mark.parametrize('succeeded', [False, True], ids=['interrupted', 'succeeded'])
async def test_adopted_marker_keeps_shutdown_recovery_token(monkeypatch, succeeded):
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.run_shutdown import GatewayShutdownMixin
    from gateway.session import SessionStore
    from gateway.session_results import execution_result
    from tests.fakes.runtime_owner import initialize_session_authority

    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', 'fixture-user')
    runner = GatewayRunner(GatewayConfig())
    adapter = Adapter(Platform.TELEGRAM)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.TELEGRAM: adapter}
    await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id='cut-chat', chat_type='dm', user_id='fixture-user')
    key = runner.session_store._generate_session_key(source)
    executed, tokens = [], []

    async def turn(event, source, quick_key, run_generation):
        await runner._mark_durable_active_turn(event, quick_key)
        tokens.append(event._gateway_active_turn_token)
        # Shutdown flags the running turn; both marker writes then miss their deadlines.
        GatewayShutdownMixin._flag_shutdown_recovery_owed(runner)
        executed.append((event, getattr(event, '_gateway_shutdown_recovery_owed', False)))
        event._agent_turn_succeeded = succeeded
        reply = 'done' if succeeded else 'interrupted'
        execution_result.get()['result'] = {
            'final_response': reply, 'messages': [], 'interrupted': not succeeded, 'api_calls': 1,
        }
        return reply
    monkeypatch.setattr(runner, '_handle_message_with_agent', turn)

    await adapter.handle_message(MessageEvent(text='one', source=source, message_id='m1'))
    await async_wait_until(lambda: adapter.sent and not adapter._background_tasks, 15)
    assert executed and executed[0][1] is True, 'shutdown did not flag the running turn'
    assert not hasattr(executed[0][0], '_gateway_active_turn_token'), 'the turn ran on its sender, not a restored copy'
    await asyncio.sleep(0)
    store = runner.session_store
    store.close_all_db_handles()

    reopened = SessionStore(store.sessions_dir, store.config)
    try:
        reopened._ensure_loaded()
        expected = None if succeeded else tokens[0]
        assert reopened._entries[key].active_turn_token == expected
    finally:
        reopened.close_all_db_handles()


@pytest.mark.asyncio
async def test_requeued_claim_waives_recovery_on_its_adopted_or_held_marker():
    from gateway.session_ingress import _hand_over_turn_marker, shutdown_recovery_owed, waive_shutdown_recovery

    def executed_event():
        return SimpleNamespace(_gateway_active_turn_session_key='k', _gateway_active_turn_token='t',
                               _gateway_shutdown_recovery_owed=True, _agent_turn_succeeded=False)

    # A live waiter adopts the marker and, with it, the recovery decision.
    waiter = SimpleNamespace(_gateway_shutdown_recovery_owed=False)
    authority = SimpleNamespace(marker_adopters={'turn': waiter}, pending_deliveries={})
    await _hand_over_turn_marker(authority, 'turn', executed_event())
    assert waiter._gateway_active_turn_token == 't' and shutdown_recovery_owed(waiter)
    waive_shutdown_recovery(authority, 'turn')
    assert not shutdown_recovery_owed(waiter)

    # No waiter: the owed marker is parked for settlement instead of a release that cannot clear it.
    authority = SimpleNamespace(marker_adopters={}, pending_deliveries={})
    event = executed_event()
    await _hand_over_turn_marker(authority, 'turn', event)
    assert authority.held_turn_markers == {'turn': event}
    waive_shutdown_recovery(authority, 'turn')
    assert not shutdown_recovery_owed(event)
