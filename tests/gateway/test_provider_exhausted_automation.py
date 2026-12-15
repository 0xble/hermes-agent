"""An unattended turn that ends on provider exhaustion is re-offered by its durable FIFO.

The stored receipt of the 2026-12-06 delegation result (admission 226344) settled ``failed``,
``api_calls`` 1, with one assistant failed-turn message and no tools. Nothing ever re-offered it.
"""
from types import SimpleNamespace

import pytest

from gateway import session_automation_retry as retry
from gateway.session_automation_retry import provider_exhausted_unexecuted, retry_state
from gateway.session_contract import SessionRef
from hermes_state_runtime import get_session_admission, list_session_admissions
from tests.gateway.test_automation_notification_category import _native_owner

_BOUNDARY = {'role': 'assistant', 'content': '', 'display_kind': 'failed_turn',
             'display_metadata': {'error': 'HTTP 503: rate_limit_error', 'error_surface': {'code': 'rate_limit'}}}


def _receipt_226344(**overrides):
    """The stored result shape of admission 226344, field for field where it matters."""
    return {'api_calls': 1, 'completed': False, 'failed': True, 'failure_reason': 'rate_limit',
            'failure_retryable': True, 'interrupted': False, 'partial': False, 'history_offset': 86,
            'error': 'HTTP 503: auth_unavailable: no auth available (rate_limit_error)',
            'final_response': 'custom rate-limited every one of 3 attempts', 'compacted_in_place': False,
            '_messages_are_turn_suffix': True, 'messages': [dict(_BOUNDARY)], **overrides}


_TOOL_CALL = {'role': 'assistant', 'content': '', 'tool_calls': [{'id': 'c1', 'type': 'function',
                                                                   'function': {'name': 'terminal', 'arguments': '{}'}}]}
_TOOL_ROW = {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'}


@pytest.mark.parametrize('result, expected', [
    (_receipt_226344(), True),
    (_receipt_226344(failure_reason='billing'), True),
    (_receipt_226344(failure_reason='upstream_rate_limit'), True),
    # The live result before ``compact_result``: prior transcript, this turn's input, the boundary.
    ({**_receipt_226344(_messages_are_turn_suffix=False), 'history_offset': 2,
      'messages': [{'role': 'user', 'content': 'earlier'}, {'role': 'assistant', 'content': 'done'},
                   {'role': 'user', 'content': 'result'}, dict(_BOUNDARY)]}, True),
    # A turn that ran a tool before the provider gave out is never replayed.
    (_receipt_226344(messages=[_TOOL_CALL, _TOOL_ROW, dict(_BOUNDARY)]), False),
    (_receipt_226344(messages=[_TOOL_CALL, dict(_BOUNDARY)]), False),
    (_receipt_226344(messages=[_TOOL_ROW]), False),
    (_receipt_226344(messages=[{'role': 'assistant', 'content': 'partial answer'}, dict(_BOUNDARY)]), False),
    ({**_receipt_226344(_messages_are_turn_suffix=False), 'history_offset': 1,
      'messages': [{'role': 'user', 'content': 'earlier'}, _TOOL_CALL, _TOOL_ROW, dict(_BOUNDARY)]}, False),
    (_receipt_226344(partial=True), False),
    (_receipt_226344(interrupted=True), False),
    (_receipt_226344(failed=False), False),
    (_receipt_226344(failure_reason='context_overflow'), False),
    (_receipt_226344(failure_reason='content_policy_blocked'), False),
    (_receipt_226344(failure_reason='auth'), False),
    (_receipt_226344(messages='not a list'), False),
    (None, False),
])
def test_only_a_toolless_provider_exhaustion_is_replayable(result, expected):
    assert provider_exhausted_unexecuted(result) is expected


async def _drive(tmp_path, monkeypatch, result_for_first_run):
    """A delegation result admitted behind a human seed; the first run returns *result_for_first_run*."""
    from gateway.session_results import execution_result
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(retry, 'time', SimpleNamespace(time=lambda: clock.now))
    seen = []

    async def execute(event):
        if not event.internal:
            return
        if not seen and not clock.replayed:
            clock.replayed = True
            execution_result.get()['result'] = result_for_first_run
            return
        seen.append(event.text)
        execution_result.get()['result'] = {'final_response': '', 'messages': [], 'api_calls': 1}

    clock.replayed = False
    monkeypatch.setattr(runner, '_handle_message', execute)
    await authority._drain(ref)
    event = dict(type='async_delegation', delegation_id='deleg-exhausted',
                 session_key=metadata['gateway_session_key'], parent_session_id=ref.session_id,
                 completion_ids=['deleg-exhausted'])
    assert await runner._inject_watch_notification('Finished research', event) is True
    return runner, authority, ref, clock, seen


@pytest.mark.asyncio
async def test_the_226344_receipt_is_requeued_with_backoff_then_delivered_once(tmp_path, monkeypatch):
    _runner, authority, ref, clock, seen = await _drive(
        tmp_path, monkeypatch, _receipt_226344(failure_resets_at=1000.0 + 120))
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        queued, = list_session_admissions(authority.db, session_id=ref.session_id)
        assert queued['admission_id'] == row['admission_id'] and queued['status'] == 'queued'
        # Floored at the provider's own reset, not retried inside the outage.
        assert retry_state(authority.db, row['admission_id']) == {'attempt': 1, 'exhausted': True, 'due_at': 1120.0}
        assert seen == []

        clock.now = 1119.0
        assert (await authority._claim_next(ref, live))[0] == 'automation_wait'
        clock.now = 1120.0
        await authority._drain(ref)
        assert len(seen) == 1 and 'Finished research' in seen[0]
        assert list_session_admissions(authority.db, session_id=ref.session_id) == []
        settled = get_session_admission(authority.db, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'completed')
        assert retry_state(authority.db, row['admission_id']) == {}
    finally:
        authority.db.close()


async def _always_exhausted(_event):
    from gateway.session_results import execution_result
    execution_result.get()['result'] = _receipt_226344()


@pytest.mark.asyncio
async def test_a_failed_turn_that_ran_tools_is_not_requeued_and_leaves_a_recovery_note(tmp_path, monkeypatch):
    ran_tools = _receipt_226344(messages=[_TOOL_CALL, _TOOL_ROW, dict(_BOUNDARY)])
    _runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, ran_tools)
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        response, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        from gateway.session_settlement_recovery import settle_and_deliver
        await settle_and_deliver(authority, live, ref, row, response, outcome)
        settled = get_session_admission(authority.db, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'failed')
        assert list_session_admissions(authority.db, session_id=ref.session_id) == []
        assert retry_state(authority.db, row['admission_id']) == {}
        assert seen == []
        with authority.db._read_ctx() as conn:
            tail = conn.execute("SELECT content, display_kind FROM messages WHERE content LIKE ? "
                                "ORDER BY id DESC LIMIT 1", ('%rate or credit limit%',)).fetchone()
        assert tail is not None and tail[1] == 'failed_turn'
        assert 'verify their effects' in tail[0] and 'delegation deleg-exhausted' in tail[0]
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_a_second_exhaustion_is_not_re_offered_and_leaves_a_recovery_note(tmp_path, monkeypatch):
    runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        clock.now = retry_state(authority.db, row['admission_id'])['due_at']
        runner._handle_message = _always_exhausted
        row, _ = await authority._claim_next(ref, live)
        response, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        from gateway.session_settlement_recovery import settle_and_deliver
        await settle_and_deliver(authority, live, ref, row, response, outcome)
        settled = get_session_admission(authority.db, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'failed')
        assert retry_state(authority.db, row['admission_id']) == {}
        assert seen == []
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_a_stop_accepted_before_exhaustion_settles_the_claim_interrupted_not_requeued(tmp_path, monkeypatch):
    from gateway.session_contract import SessionActor
    from gateway.session_results import execution_result
    runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    actor = SessionActor('app-viewer', authority.profile_id, frozenset({'session:control'}), 'viewer')

    async def stopped_then_exhausted(event):
        if event.internal:
            await authority.interrupt(actor, ref, authority._handle(ref).execution_generation)
            execution_result.get()['result'] = _receipt_226344()

    runner._handle_message = stopped_then_exhausted
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        response, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        from gateway.session_settlement_recovery import settle_and_deliver
        await settle_and_deliver(authority, live, ref, row, response, outcome)
        settled = get_session_admission(authority.db, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert retry_state(authority.db, row['admission_id']) == {}
        assert seen == []
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_post_turn_hook_never_copies_an_exhausted_automation_event(tmp_path, monkeypatch):
    """The hook answers from the claim-time snapshot, so the defer step's rewrite or clear of the
    retry clock cannot flip it, and a turn that ran tools never falls through to the legacy copy."""
    from gateway.session_automation_retry import exhausted_re_offer
    seen_events = []
    runner, authority, ref, clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    inner = runner._handle_message

    async def capture(event):
        seen_events.append(event)
        await inner(event)

    runner._handle_message = capture
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        first = seen_events[-1]
        assert exhausted_re_offer(first, _receipt_226344()) is True
        ran_tools = _receipt_226344(messages=[_TOOL_CALL, _TOOL_ROW, dict(_BOUNDARY)])
        assert exhausted_re_offer(first, ran_tools) is False
        assert exhausted_re_offer(first, _receipt_226344(failure_reason='auth')) is None
        assert exhausted_re_offer(first, {'failed': False}) is None
        assert exhausted_re_offer(SimpleNamespace(), _receipt_226344()) is None

        # The re-offer's own claim: spent, so the hook reports no retry even after the clock clears.
        clock.now = retry_state(authority.db, row['admission_id'])['due_at']
        runner._handle_message = capture
        row, _ = await authority._claim_next(ref, live)
        await authority._execute_claimed(ref, live, row)
        second = seen_events[-1]
        assert second is not first
        assert exhausted_re_offer(second, _receipt_226344()) is False
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_a_human_turn_that_hits_a_rate_limit_is_never_re_offered(tmp_path, monkeypatch):
    from gateway.session_automation_retry import defer_claimed_refusal
    _runner, authority, ref, _clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    try:
        row, _ = await authority._claim_next(ref, authority.sessions[ref.session_id])
        human = {**row, 'payload': {'text': 'hi'}, 'source': 'human'}
        assert not retry.is_automation(human)
        await defer_claimed_refusal(authority, ref, human, _receipt_226344())  # settles, never raises Deferred
        assert retry_state(authority.db, row['admission_id']) == {}
    finally:
        authority.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('result, requeued', [
    ({'failed': True, 'completed': False, 'failure_retryable': True, 'failure_reason': 'server_error',
      'history_offset': 0, 'messages': [{'role': 'user', 'content': 'x'}]}, True),
    ({'failed': True, 'completed': False, 'failure_retryable': True, 'failure_reason': 'server_error',
      'history_offset': 1, 'messages': [{'role': 'user', 'content': 'x'}, _TOOL_CALL, _TOOL_ROW]}, False),
    (_receipt_226344(messages=[_TOOL_CALL, _TOOL_ROW, dict(_BOUNDARY)]), False),
    (_receipt_226344(), True),
])
async def test_the_legacy_synthetic_retry_never_copies_a_turn_that_ran_tools(result, requeued, monkeypatch):
    """An internal event outside the durable FIFO still takes the legacy one-copy retry, but only
    when its own messages show no tool call or tool row."""
    from unittest.mock import MagicMock
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner

    async def current(_runner, _event):
        return True
    monkeypatch.setattr('gateway.wake.automatic_event_is_current', current)
    runner = object.__new__(GatewayRunner)
    runner._is_goal_continuation_event = lambda event: False
    runner._delivery_adapter_for = lambda source: object()
    runner._session_key_for_source = lambda source: 'session-key'
    runner._enqueue_fifo = MagicMock()
    source = SimpleNamespace(platform=Platform.SLACK)
    event = MessageEvent(text='background result', source=source, internal=True, metadata={})
    assert await GatewayRunner._retry_failed_synthetic_event(runner, event, source, result) is requeued
    assert runner._enqueue_fifo.call_count == int(requeued)
