"""An unattended turn that ends on provider exhaustion is re-offered by its durable FIFO.

The stored receipt of the 2026-12-06 delegation result (admission 226344) settled ``failed``,
``api_calls`` 1, with one assistant failed-turn message and no tools. Nothing ever re-offered it.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway import session_automation_retry as retry
from gateway.session_automation_retry import provider_exhausted_unexecuted, retry_state
from gateway.session_contract import SessionRef
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_automation_runtime_retry import get_session_admission, list_session_admissions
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
    # Fail closed on anything but the single failed-call shape.
    (_receipt_226344(messages=[]), False),
    (_receipt_226344(messages=[{'role': 'user', 'content': 'only input'}]), False),
    (_receipt_226344(messages=[dict(_BOUNDARY), dict(_BOUNDARY)]), False),
    (_receipt_226344(messages=[dict(_BOUNDARY), {'role': 'user', 'content': 'nudge'}]), False),
    (_receipt_226344(messages=[{**_BOUNDARY, 'content': [{'type': 'tool_use', 'id': 't', 'name': 'x'}]}]), False),
    (_receipt_226344(api_calls=2), False),
    (_receipt_226344(api_calls=None), False),
    (_receipt_226344(queued_followup=True), False),
    # History repair shrank the list: the agent's proven boundary wins over a stale offset.
    ({**_receipt_226344(_messages_are_turn_suffix=False), 'history_offset': 3, 'current_turn_user_idx': 0,
      'messages': [{'role': 'user', 'content': 'x'}, _TOOL_CALL, _TOOL_ROW, dict(_BOUNDARY)]}, False),
    ({**_receipt_226344(_messages_are_turn_suffix=False), 'history_offset': 2, 'current_turn_user_idx': 2,
      'messages': [{'role': 'user', 'content': 'a'}, {'role': 'assistant', 'content': 'b'},
                   {'role': 'user', 'content': 'x'}, dict(_BOUNDARY)]}, True),
])
def test_only_a_toolless_provider_exhaustion_is_replayable(result, expected):
    assert provider_exhausted_unexecuted(result) is expected


def _use_retry_clock(monkeypatch, clock):
    time = SimpleNamespace(time=lambda: clock.now)
    monkeypatch.setattr(retry, 'time', time)
    monkeypatch.setattr('persistence.sqlite.authority._automation_retry.time', time)


async def _drive(tmp_path, monkeypatch, result_for_first_run, *, grouped=False):
    """A delegation result admitted behind a human seed; the first run returns *result_for_first_run*."""
    from gateway.session_results import execution_result
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    clock = SimpleNamespace(now=1000.0)
    _use_retry_clock(monkeypatch, clock)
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
    if grouped:
        second = dict(event, delegation_id='deleg-second', completion_ids=['deleg-second'])
        assert await runner._inject_watch_notification('Second result', second) is True
    return runner, authority, ref, clock, seen


@pytest.mark.asyncio
async def test_refused_result_batch_requeues_every_receipt_before_retry(tmp_path, monkeypatch):
    refusal = {'pre_execution_runtime_refusal': True, 'api_calls': 0, 'messages': []}
    _runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, refusal, grouped=True)
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert len(row['batch_ids']) == 1
        ids = [row['admission_id'], *row['batch_ids']]
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        queued = list_session_admissions(authority, session_id=ref.session_id)
        assert [r['admission_id'] for r in queued] == ids
        assert all(r['status'] == 'queued' and r['generation'] is None for r in queued)
        for identity in ids:
            assert retry_state(authority.persistence, identity) == {'attempt': 1, 'due_at': 1010.0}
        assert (await authority._claim_next(ref, live))[0] == 'automation_wait'
        clock.now = 1010.0
        await authority._drain(ref)
        assert len(seen) == 2 and 'Finished research' in seen[0] and 'Second result' in seen[1]
        assert list_session_admissions(authority, session_id=ref.session_id) == []
        assert all(retry_state(authority.persistence, identity) == {} for identity in ids)
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_the_226344_receipt_is_requeued_with_backoff_then_delivered_once(tmp_path, monkeypatch):
    _runner, authority, ref, clock, seen = await _drive(
        tmp_path, monkeypatch, _receipt_226344(failure_resets_at=1000.0 + 120))
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        queued, = list_session_admissions(authority, session_id=ref.session_id)
        assert queued['admission_id'] == row['admission_id'] and queued['status'] == 'queued'
        # Floored at the provider's own reset, not retried inside the outage.
        assert retry_state(authority.persistence, row['admission_id']) == {
            'attempt': 1, 'exhausted': True, 'since': 1000.0, 'due_at': 1120.0}
        assert seen == []

        clock.now = 1119.0
        assert (await authority._claim_next(ref, live))[0] == 'automation_wait'
        clock.now = 1120.0
        await authority._drain(ref)
        assert len(seen) == 1 and 'Finished research' in seen[0]
        assert list_session_admissions(authority, session_id=ref.session_id) == []
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'completed')
        assert retry_state(authority.persistence, row['admission_id']) == {}
    finally:
        authority.persistence.close()


async def _always_exhausted(_event):
    from gateway.session_results import execution_result
    execution_result.get()['result'] = _receipt_226344()


@pytest.mark.asyncio
@pytest.mark.parametrize('legacy_copy', [False, True])
async def test_kanban_wake_keeps_one_retry_across_legacy_admission_and_reset(tmp_path, monkeypatch, legacy_copy):
    from gateway.session_automation import admit_route_wake, move_route_wakes
    from gateway.session_settlement_recovery import settle_and_deliver
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    key = metadata['gateway_session_key']
    clock = SimpleNamespace(now=1000.0)
    _use_retry_clock(monkeypatch, clock)
    with authority.persistence:
        async def seed(_event):
            return None
        monkeypatch.setattr(runner, '_handle_message', seed)
        await authority._drain(ref)
        event = runner._synthetic_prompt_event(source, 'WAKE', internal=True, reply_expected=False)
        if legacy_copy:
            event.metadata['gateway_internal_retry_count'] = 1
        assert await admit_route_wake(runner, adapter, source, 'WAKE', 'kanban-wake', event=event)
        monkeypatch.setattr(runner, '_handle_message', _always_exhausted)
        live = authority.sessions[ref.session_id]
        if not legacy_copy:
            row, _ = await authority._claim_next(ref, live)
            assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
            before = retry_state(authority.persistence, row['admission_id'])
            entry = runner.session_store.reset_session(key)
            await move_route_wakes(runner, key, ref.session_id)
            ref = SessionRef(authority.profile_id, entry.session_id)
            live = authority.sessions[ref.session_id]
            moved, = list_session_admissions(authority, session_id=ref.session_id)
            assert retry_state(authority.persistence, moved['admission_id']) == before
            assert retry_state(authority.persistence, row['admission_id']) == {}
            assert (await authority._claim_next(ref, live))[0] == 'automation_wait'
            clock.now = before['due_at']
        row, _ = await authority._claim_next(ref, live)
        response, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        await settle_and_deliver(authority, live, ref, row, response, outcome)
        assert get_session_admission(authority, admission_id=row['admission_id'])['outcome'] == 'failed'
        assert not list_session_admissions(authority, session_id=ref.session_id)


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
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'failed')
        assert list_session_admissions(authority, session_id=ref.session_id) == []
        assert retry_state(authority.persistence, row['admission_id']) == {}
        assert seen == []
        with raw_holder(authority.persistence)._read_ctx() as conn:
            tail = conn.execute("SELECT content, display_kind FROM messages WHERE content LIKE ? "
                                "ORDER BY id DESC LIMIT 1", ('%rate or credit limit%',)).fetchone()
        assert tail is not None and tail[1] == 'failed_turn'
        assert 'verify their effects' in tail[0] and 'delegation deleg-exhausted' in tail[0]
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_second_exhaustion_is_not_re_offered_and_leaves_a_recovery_note(tmp_path, monkeypatch):
    runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
        runner._handle_message = _always_exhausted
        row, _ = await authority._claim_next(ref, live)
        response, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        from gateway.session_settlement_recovery import settle_and_deliver
        await settle_and_deliver(authority, live, ref, row, response, outcome)
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'failed')
        assert retry_state(authority.persistence, row['admission_id']) == {}
        assert seen == []
    finally:
        authority.persistence.close()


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
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert retry_state(authority.persistence, row['admission_id']) == {}
        assert seen == []
        assert _stopped_note(authority) is not None  # the transcript says the Stop ended the work
    finally:
        authority.persistence.close()


def _stopped_note(authority):
    with raw_holder(authority.persistence)._read_ctx() as conn:
        return conn.execute("SELECT content FROM messages WHERE content LIKE ? ORDER BY id DESC LIMIT 1",
                            ('%waiting to be retried and was stopped%',)).fetchone()


def _durable_stops(authority):
    with raw_holder(authority.persistence)._read_ctx() as conn:
        return {key.removeprefix('automation_stop:'): float(value) for key, value in conn.execute(
            "SELECT key, value FROM state_meta WHERE key LIKE 'automation_stop:%'")}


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
        clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
        runner._handle_message = capture
        row, _ = await authority._claim_next(ref, live)
        await authority._execute_claimed(ref, live, row)
        second = seen_events[-1]
        assert second is not first
        assert exhausted_re_offer(second, _receipt_226344()) is False
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_human_turn_that_hits_a_rate_limit_is_never_re_offered(tmp_path, monkeypatch):
    from gateway.session_automation_retry import defer_claimed_refusal
    _runner, authority, ref, _clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    try:
        row, _ = await authority._claim_next(ref, authority.sessions[ref.session_id])
        human = {**row, 'payload': {'text': 'hi'}, 'source': 'human'}
        assert not retry.is_automation(human)
        await defer_claimed_refusal(authority, ref, human, _receipt_226344())  # settles, never raises Deferred
        assert retry_state(authority.persistence, row['admission_id']) == {}
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('result, requeued', [
    ({'failed': True, 'completed': False, 'failure_retryable': True, 'failure_reason': 'server_error',
      'api_calls': 1, 'history_offset': 0, 'messages': [{'role': 'user', 'content': 'x'}, dict(_BOUNDARY)]}, True),
    # A gateway timeout can report a positive API count with no messages while a tool is running.
    ({'failed': True, 'completed': False, 'failure_retryable': True, 'api_calls': 3, 'history_offset': 0,
      'messages': []}, False),
    ({'failed': True, 'api_calls': 0, 'history_offset': 0, 'messages': []}, False),
    ({'failed': True, 'completed': False, 'failure_retryable': True, 'failure_reason': 'server_error',
      'api_calls': 1, 'history_offset': 0, '_compressed': True,
      'messages': [{'role': 'user', 'content': 'x'}, dict(_BOUNDARY)]}, False),
    ({'failed': True, 'completed': False, 'failure_retryable': True, 'failure_reason': 'server_error'}, False),
    ({'failed': True, 'completed': False, 'failure_retryable': True, 'failure_reason': 'server_error',
      'history_offset': 1, 'messages': [{'role': 'user', 'content': 'x'}, _TOOL_CALL, _TOOL_ROW]}, False),
    (_receipt_226344(messages=[_TOOL_CALL, _TOOL_ROW, dict(_BOUNDARY)]), False),
    (_receipt_226344(), True),
    # Missing call evidence normalizes to 0: the legacy copy needs the same single failed call.
    (_receipt_226344(api_calls=0), False),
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

@pytest.mark.parametrize('request_id, eligible', [
    ('["async_delegation","deleg-1",""]', True),
    ('["kanban-wake","route","abc"]', True),
    ('["goal-continuation","route","abc"]', False),
    ('["goal-wait","owner",1,2]', False),
    ('["loop-tick","route","abc"]', False),
    ('["internal-failure-retry","route","abc"]', False),
])
def test_scheduler_owned_and_legacy_copies_are_never_re_offered_by_the_fifo(request_id, eligible):
    """Goal and loop wakes keep their own durable retry owner, and the legacy one-copy retry is
    itself the spent budget: the FIFO adds no second re-offer for any of them."""
    row = {'payload': {'local_automation_v1': {}}, 'request_id': request_id}
    assert retry.re_offer_eligible(row) is eligible


@pytest.mark.asyncio
@pytest.mark.parametrize('request_id, metadata', [
    ('["internal-failure-retry","route","abc"]', {}),
    ('["kanban-wake","route","abc"]', {'gateway_internal_retry_count': 1}),
])
async def test_a_legacy_retry_copy_that_exhausts_is_spent_on_both_paths(request_id, metadata, monkeypatch):
    from gateway.session_automation_retry import claim_exhaustion_state, legacy_retry_verdict
    row = {'payload': {'local_automation_v1': {}}, 'request_id': request_id, 'admission_id': 'a1'}
    event = SimpleNamespace(metadata=metadata)
    claim_exhaustion_state(event, row, {'state': {}, 'claimed_at': 0.0, 'stopped': False})
    assert event._exhausted_reoffer_spent is True
    assert legacy_retry_verdict(event, _receipt_226344()) is False
    server_error = {'failed': True, 'failure_reason': 'server_error', 'api_calls': 1,
                    '_messages_are_turn_suffix': True, 'messages': [dict(_BOUNDARY)]}
    assert legacy_retry_verdict(event, server_error) is False


def test_a_fifo_re_offer_that_then_fails_otherwise_is_not_copied_by_the_legacy_path():
    from gateway.session_automation_retry import legacy_retry_verdict
    event = SimpleNamespace(metadata={}, _exhausted_reoffer_spent=True)
    server_error = {'failed': True, 'failure_reason': 'server_error', 'api_calls': 1,
                    '_messages_are_turn_suffix': True, 'messages': [dict(_BOUNDARY)]}
    assert legacy_retry_verdict(event, server_error) is False


def test_an_exhausted_queued_tail_never_replays_the_opener_that_ran_tools():
    """The chain's captured result is the tail's: mark it as a follow-up so the opener is settled."""
    from gateway.session_automation_retry import held_runtime_refusal
    from gateway.session_results import execution_result
    captured = {'automation_claim': True, 'result': _receipt_226344()}
    token = execution_result.set(captured)
    try:
        chain = {**_receipt_226344(), 'queued_terminal_goal_identity': {}}
        assert held_runtime_refusal(SimpleNamespace(internal=True, metadata={}), chain) is False
    finally:
        execution_result.reset(token)
    terminal = captured['terminal_result']
    assert terminal['queued_followup'] is True
    assert provider_exhausted_unexecuted(terminal) is False
    assert provider_exhausted_unexecuted(chain) is False
    assert not retry.unseen_completion(dict(terminal, api_calls=0, history_offset=0, messages=[], final_response=''))


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['queued', 'latched', 'adopted'])
async def test_a_turn_a_person_steered_into_is_not_re_offered(tmp_path, monkeypatch, kind):
    _runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        if kind == 'queued':
            authority.steer_transfers[ref.session_id] = (row['generation'], {'steered-admission': True})
        else:
            authority.pending_steers[ref.session_id] = (row['generation'], [('latched text', None, None, True)])
            if kind == 'adopted':
                from tests.gateway.test_prompt_queued_controls import Agent
                agent = Agent()
                authority.adopt_agent(ref.session_id, row['generation'], agent)
                assert agent.steers == ['latched text']
        _, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        assert retry_state(authority.persistence, row['admission_id']) == {}
        assert seen == []
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_late_queued_steer_stays_in_fifo_while_exhaustion_commits(tmp_path, monkeypatch):
    from gateway.session_contract import SessionActor
    from gateway.session_queued_controls import steer_queued
    from persistence.core.errors import AuthorityRefusal
    from tests.gateway.test_prompt_queued_controls import Agent, interactive
    _runner, authority, ref, _clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    actor = SessionActor('viewer', authority.profile_id, frozenset({'session:control', 'session:submit'}), 'viewer')
    connection = SimpleNamespace(actor=actor, authority=authority)
    commit = retry._commit_refusal
    with authority.persistence:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        interactive(authority.persistence, ref.session_id)
        authority.adopt_agent(ref.session_id, row['generation'], Agent())
        follow, _ = authority.persistence.admissions.admit(
            epoch=authority.epoch, session_id=ref.session_id, principal_id='viewer',
            request_id='follow', payload={'text': 'follow'})

        async def steer_during_commit(*args, **kwargs):
            try:
                await steer_queued(connection, ref, {'admission_id': follow.admission_id})
            except AuthorityRefusal as exc:
                assert exc.reason == 'steer_unavailable'
            return await commit(*args, **kwargs)

        monkeypatch.setattr(retry, '_commit_refusal', steer_during_commit)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        pending = get_session_admission(authority, admission_id=follow.admission_id)
        assert (pending['status'], pending['outcome']) == ('queued', None)
        assert ref.session_id not in authority.steer_transfers


@pytest.mark.asyncio
async def test_stop_during_cooldown_stops_only_the_exhausted_wake(tmp_path, monkeypatch):
    from gateway.session_automation import admit_route_wake
    runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    with authority.persistence:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        adapter = runner._adapter_for_source(live.source)
        assert await admit_route_wake(runner, adapter, live.source, 'fresh', 'kanban-wake')
        await runner._hm_stop_owner_turn(live.route)
        assert 'route:' + live.route in _durable_stops(authority)
        await authority._drain(ref)  # due now: no cooldown wait for a stopped re-offer
        assert get_session_admission(authority, admission_id=row['admission_id'])['outcome'] == 'interrupted'
        assert seen == ['fresh']


@pytest.mark.asyncio
async def test_shutdown_requeue_preserves_spent_exhaustion_budget(tmp_path, monkeypatch):
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART
    from gateway.session_results import execution_result
    runner, authority, ref, clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())

    async def shutdown(_event):
        runner._draining = True
        execution_result.get()['result'] = dict(interrupted=True, api_calls=0, messages=[],
                                                interrupt_message=_INTERRUPT_REASON_GATEWAY_RESTART)

    with authority.persistence:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        clock.now += 3600
        monkeypatch.setattr(runner, '_handle_message', shutdown)
        row, _ = await authority._claim_next(ref, live)
        assert await authority._run_claimed(ref, live, row)
        assert get_session_admission(authority, admission_id=row['admission_id'])['status'] == 'queued'
        assert retry_state(authority.persistence, row['admission_id'])['exhausted']
        runner._draining = False
        monkeypatch.setattr(runner, '_handle_message', _always_exhausted)
        row, _ = await authority._claim_next(ref, live)
        assert (await authority._execute_claimed(ref, live, row))[1] != 'deferred'


@pytest.mark.asyncio
@pytest.mark.parametrize('grouped', [False, True])
@pytest.mark.parametrize('cancel_drain', [False, True])
@pytest.mark.parametrize('result', [
    _receipt_226344(),
    {'pre_execution_runtime_refusal': True, 'api_calls': 0, 'messages': []},
    {'interrupted': True, 'interrupt_source': 'gateway_user_turn_preemption', 'api_calls': 0, 'messages': []},
], ids=['exhaustion', 'refusal', 'unseen'])
async def test_a_stop_accepted_while_the_requeue_commits_never_runs_the_re_offer(
        tmp_path, monkeypatch, cancel_drain, result, grouped):
    """The Stop lands after the requeue's in-write check: its stamp for this request, set before the
    requeue commits, fences the re-offer, and the next claim settles it interrupted unrun."""
    from gateway.session_controls import AuthorityConnection
    from gateway.session_runtime_workers import mutation_tasks
    from tests.gateway.test_prompt_queued_controls import _completions
    runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, result, grouped=grouped)
    conn = AuthorityConnection(authority, object(), {'user_id': 'human'})
    accepted = retry._stop_accepted
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def block_commit(*args):
        stopped = accepted(*args)
        if not release.is_set():
            # Pause after the in-write check, while the started claim is still visible to Stop.
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(30)
        return stopped

    monkeypatch.setattr(retry, '_stop_accepted', block_commit)
    try:
        live = authority.sessions[ref.session_id]
        frames = []
        live.event_stream.observers.add(frames.append)
        row, _ = await authority._claim_next(ref, live)
        if grouped:
            # Stop must pause the next human input before waiting for the retry writer.
            from gateway.platforms.event import MessageEvent
            from gateway.session_ingress_context import native_callback
            from tests.gateway.test_automation_notification_category import _SOURCE
            adapter = runner._adapter_for_source(live.source)
            event = MessageEvent(text='follow-up', source=adapter.build_source(**_SOURCE, message_id='next'),
                                 message_id='next')
            with native_callback(runner, event, tmp_path):
                follower = await authority.admit_native(event)
            pending = get_session_admission(authority, admission_id=follower.admission_id)
        task = asyncio.create_task(authority._execute_claimed(ref, live, row))
        await asyncio.wait_for(entered.wait(), 30)
        stop = asyncio.create_task(conn.interrupt(ref, {'execution_generation': row['generation'],
                                                       'hold_queue': grouped}))
        while not stop.done() and authority.pending_stops.get(ref.session_id) != row['generation']:
            await asyncio.sleep(0)
        held_before_commit = set(live.held_requests)
        if cancel_drain:
            task.cancel()
        release.set()
        assert (await stop)['execution_state'] in ('running', 'idle')
        if cancel_drain:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task == (None, 'deferred')
        await asyncio.gather(*mutation_tasks(authority))
        members = (row, *row.get('batch_rows', ()))
        assert len(members) == (2 if grouped else 1)
        stops = _durable_stops(authority)
        assert all(retry._request_key(member) in stops for member in members)
        if grouped:
            assert held_before_commit == {pending['request_id']}
            assert (await authority._claim_next(ref, live))[0] == 'held'
            await authority.cancel_queued(conn.actor, ref, follower.admission_id)
            frames.clear()
        await authority._drain(ref)
        for member in members:
            settled = get_session_admission(authority, admission_id=member['admission_id'])
            assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
            assert retry_state(authority.persistence, member['admission_id']) == {}
        assert _completions(frames) == [(r['admission_id'], 'cancelled') for r in members]
        clock.now += 3600
        await authority._drain(ref)
        assert seen == []
        assert list_session_admissions(authority, session_id=ref.session_id) == []
    finally:
        release.set()
        authority.persistence.close()


def test_a_goal_or_loop_wake_gets_no_not_run_again_note_because_its_owner_re_arms_it():
    from gateway.session_automation_retry import exhausted_automation_notice
    for producer in ('goal-continuation', 'goal-wait', 'loop-tick'):
        row = {'payload': {'local_automation_v1': {}}, 'request_id': f'["{producer}","route","x"]'}
        assert exhausted_automation_notice(_receipt_226344(), row) is None


def test_a_zero_call_boundary_is_not_the_single_failed_call():
    """Missing call evidence normalizes to 0: only exactly one failed call proves the 226344 shape."""
    assert provider_exhausted_unexecuted(_receipt_226344(api_calls=0)) is False
    assert provider_exhausted_unexecuted(_receipt_226344(user_intervened=True)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize('move', ['reset', 'shutdown'])
async def test_stop_ends_a_cooldown_that_a_reset_or_shutdown_requeue_restamped(tmp_path, monkeypatch, move):
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART
    from gateway.session_automation import admit_route_wake, move_route_wakes
    from gateway.session_results import execution_result
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    key = metadata['gateway_session_key']
    clock = SimpleNamespace(now=1000.0)
    _use_retry_clock(monkeypatch, clock)
    ran = []

    async def seed(_event):
        return None

    async def shutdown(_event):
        runner._draining = True
        execution_result.get()['result'] = dict(interrupted=True, api_calls=0, messages=[],
                                                interrupt_message=_INTERRUPT_REASON_GATEWAY_RESTART)

    async def record(event):
        ran.append(event.text)

    with authority.persistence:
        monkeypatch.setattr(runner, '_handle_message', seed)
        await authority._drain(ref)
        assert await admit_route_wake(runner, adapter, source, 'WAKE', 'kanban-wake')
        monkeypatch.setattr(runner, '_handle_message', _always_exhausted)
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        if move == 'reset':
            entry = runner.session_store.reset_session(key)
            await move_route_wakes(runner, key, ref.session_id)
            ref = SessionRef(authority.profile_id, entry.session_id)
            live = authority.sessions[ref.session_id]
        else:
            clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
            monkeypatch.setattr(runner, '_handle_message', shutdown)
            row, _ = await authority._claim_next(ref, live)
            assert await authority._run_claimed(ref, live, row)
            runner._draining = False
        waiting, = list_session_admissions(authority, session_id=ref.session_id)
        assert waiting['status'] == 'queued' and waiting['owner_epoch'] is not None
        await runner._hm_stop_owner_turn(live.route)
        monkeypatch.setattr(runner, '_handle_message', record)
        await authority._drain(ref)
        settled = get_session_admission(authority, admission_id=waiting['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        clock.now += 3600
        await authority._drain(ref)
        assert ran == []


@pytest.mark.asyncio
@pytest.mark.parametrize('race', ['running', 'requeued'])
async def test_a_stop_racing_the_re_offer_claim_never_lets_it_run(tmp_path, monkeypatch, race):
    """The drain claims the due re-offer and the Stop lands after the claim read its view. Running,
    it gets the exact-generation Stop. Requeued by a fast refusal after an interrupt that found no
    running handle, the route stamp still ends it instead of returning it to the FIFO."""
    from gateway.session_results import execution_result
    runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())

    async def stop_mid_claim(_event):
        retry.note_route_stop(authority, ref)  # the interrupt found no running handle
        execution_result.get()['result'] = {'pre_execution_runtime_refusal': True, 'api_calls': 0, 'messages': []}

    with authority.persistence:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
        claimed, _ = await authority._claim_next(ref, live)
        if race == 'running':
            await runner._hm_stop_owner_turn(live.route)
            assert authority.pending_stops.get(ref.session_id) == claimed['generation']
            return
        monkeypatch.setattr(runner, '_handle_message', stop_mid_claim)
        assert await authority._run_claimed(ref, live, claimed)
        assert get_session_admission(authority, admission_id=row['admission_id'])['status'] == 'queued'
        await authority._drain(ref)  # due now: the stamp postdates the failed claim
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert seen == []


@pytest.mark.asyncio
async def test_a_cancelled_stop_still_ends_the_re_offer(tmp_path, monkeypatch):
    from gateway.session_runtime_workers import mutation_tasks
    from tests.gateway.test_prompt_queued_controls import _completions
    runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    write = retry._durable_write

    def slow(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(30)
        return write(*args)

    try:
        live = authority.sessions[ref.session_id]
        frames = []
        live.event_stream.observers.add(frames.append)
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        monkeypatch.setattr(retry, '_durable_write', slow)
        task = asyncio.create_task(runner._hm_stop_owner_turn(live.route))
        await asyncio.wait_for(entered.wait(), 30)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*mutation_tasks(authority))
        await authority._drain(ref)
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert _completions(frames)[-1] == (row['admission_id'], 'cancelled')  # the ordinary Stop completion
        assert seen == []
    finally:
        release.set()
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_drain', [False, True])
async def test_a_stop_after_a_committed_then_raised_requeue_still_ends_it(tmp_path, monkeypatch, cancel_drain):
    import sqlite3
    from gateway.session_runtime_workers import mutation_tasks
    _runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    record, failures = retry._record_refusal, []
    committed, release = threading.Event(), threading.Event()

    def committed_then_raised(authority_, ref_, row_, **kwargs):
        result = record(authority_, ref_, row_, **kwargs)
        if not failures:
            failures.append(True)
            # The Stop lands after the in-write check (``interrupt``'s deferring branch); the write
            # then reports a transient error.
            authority_.pending_stops[ref_.session_id] = row_['generation']
            retry.note_claim_stop(authority_, retry._request_key(row_))
            committed.set()
            assert release.wait(30)
            raise sqlite3.OperationalError('disk I/O error')
        return result

    monkeypatch.setattr(retry, '_record_refusal', committed_then_raised)
    monkeypatch.setattr(retry, '_WRITE_RETRY_MIN_S', 0.0)
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        task = asyncio.create_task(authority._execute_claimed(ref, live, row))
        await asyncio.wait_for(asyncio.to_thread(committed.wait, 30), 35)
        if cancel_drain:
            task.cancel()
        release.set()
        if cancel_drain:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task == (None, 'deferred')
        await asyncio.gather(*mutation_tasks(authority))
        await authority._drain(ref)
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert retry_state(authority.persistence, row['admission_id']) == {}
        clock.now += 3600
        await authority._drain(ref)
        assert seen == []
    finally:
        release.set()
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_natively_steered_turn_is_not_re_offered(tmp_path, monkeypatch):
    """A messaging /steer reaches the running agent directly, bypassing the authority's maps."""
    from tests.gateway.test_prompt_queued_controls import Agent
    _runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        agent = Agent()
        authority.adopt_agent(ref.session_id, row['generation'], agent)
        agent._turn_user_intervened = True
        _, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        assert retry_state(authority.persistence, row['admission_id']) == {}
        assert seen == []
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('tail', [
    {'api_calls': 0, 'messages': [], 'final_response': ''},  # silent, unflagged: looks unseen
    _receipt_226344(),
    {'pre_execution_runtime_refusal': True, 'api_calls': 0, 'messages': []},
], ids=['silent', 'exhausted', 'refused'])
async def test_a_chain_tail_without_goal_metadata_never_replays_the_opener(tmp_path, monkeypatch, tail):
    """A silence-recovery continuation or a tail carrying its own inbound id has no
    ``queued_terminal_goal_identity``: the executor capture's chain mark still vetoes every retry."""
    from gateway.session_results import execution_result
    _runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())

    async def opener_then_tail(event):
        if event.internal:
            execution_result.get()['chained'] = True  # what mark_chain_followup records
            execution_result.get()['result'] = dict(tail, queued_terminal_inbound_id='tail-1')

    _runner._handle_message = opener_then_tail
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        _, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        assert retry_state(authority.persistence, row['admission_id']) == {}
        assert seen == []
        event = SimpleNamespace(metadata={}, _exhausted_reoffer_spent=False)
        assert retry.legacy_retry_verdict(event, dict(_receipt_226344(), queued_followup=True)) is False
    finally:
        authority.persistence.close()


def test_mark_chain_followup_marks_the_executor_capture():
    from gateway.session_results import execution_result
    captured = {}
    token = execution_result.set(captured)
    try:
        retry.mark_chain_followup()
    finally:
        execution_result.reset(token)
    assert captured == {'chained': True}


def _legacy_runner(monkeypatch):
    from unittest.mock import MagicMock
    from gateway.run import GatewayRunner

    async def current(_runner, _event):
        return True
    monkeypatch.setattr('gateway.wake.automatic_event_is_current', current)
    runner = object.__new__(GatewayRunner)
    runner._is_goal_continuation_event = lambda event: False
    runner._delivery_adapter_for = lambda source: object()
    runner._session_key_for_source = lambda source: 'session-key'
    runner._enqueue_fifo = MagicMock()
    return runner


_SERVER_ERROR = {'failed': True, 'completed': False, 'failure_retryable': True, 'failure_reason': 'server_error',
                 'api_calls': 1, 'history_offset': 0, 'messages': [{'role': 'user', 'content': 'x'}, dict(_BOUNDARY)]}


@pytest.mark.asyncio
@pytest.mark.parametrize('chain', ['captured', 'merged'])
async def test_the_legacy_copy_never_replays_a_chain_opener(monkeypatch, chain):
    """A clean-looking failed tail carrying only its own inbound id: the chain mark on the executor
    capture, or on the merged result the hook receives, still vetoes the copy."""
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_results import execution_result
    runner = _legacy_runner(monkeypatch)
    source = SimpleNamespace(platform=Platform.SLACK)
    event = MessageEvent(text='background result', source=source, internal=True, metadata={})
    tail = dict(_SERVER_ERROR, queued_terminal_inbound_id='tail-1')
    token = execution_result.set({'chained': True} if chain == 'captured' else {})
    try:
        if chain == 'merged':
            from gateway.session_automation_retry import mark_chain_result
            tail = mark_chain_result(tail)
        assert await GatewayRunner._retry_failed_synthetic_event(runner, event, source, tail) is False
    finally:
        execution_result.reset(token)
    assert runner._enqueue_fifo.call_count == 0


@pytest.mark.asyncio
async def test_the_legacy_copy_never_replays_an_absorbed_human_message(monkeypatch):
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    runner = _legacy_runner(monkeypatch)
    source = SimpleNamespace(platform=Platform.SLACK)
    event = MessageEvent(text='background result', source=source, internal=True,
                         metadata={'notification_origin': 'process_registry_synthetic'})
    event._hermes_absorbed_events = [MessageEvent(text='a person asked', source=source)]
    assert await GatewayRunner._retry_failed_synthetic_event(runner, event, source, dict(_SERVER_ERROR)) is False
    assert runner._enqueue_fifo.call_count == 0


@pytest.mark.asyncio
async def test_a_preempted_unseen_delegation_is_still_re_offered(tmp_path, monkeypatch):
    """A gateway preemption sets the adopted agent's ``_turn_user_intervened``. That is not a
    person's steer: the unseen-delegation retry exists to re-offer exactly this completion."""
    from tests.gateway.test_prompt_queued_controls import Agent
    preempted = {'interrupted': True, 'interrupt_source': 'gateway_user_turn_preemption', 'api_calls': 0,
                 'messages': []}
    _runner, authority, ref, _clock, _seen = await _drive(tmp_path, monkeypatch, preempted)
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        agent = Agent()
        authority.adopt_agent(ref.session_id, row['generation'], agent)
        agent._turn_user_intervened = True
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        assert get_session_admission(authority, admission_id=row['admission_id'])['status'] == 'queued'
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('trail', [[None], None, [{'internal': True, 'metadata': {}}]],
                         ids=['restored-human', 'unknown-legacy', 'untrusted'])
async def test_the_legacy_copy_never_replays_a_restored_absorbed_human_message(monkeypatch, trail):
    """After the native envelope round trip the merge trail lives in ``_native_absorbed_synthetic``,
    not live ``_hermes_absorbed_events``: a person's input there still vetoes the copy."""
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    runner = _legacy_runner(monkeypatch)
    source = SimpleNamespace(platform=Platform.SLACK)
    event = MessageEvent(text='background result\na person asked', source=source, internal=True,
                         metadata={'notification_origin': 'process_registry_synthetic'})
    event._native_absorbed_synthetic = trail
    assert await GatewayRunner._retry_failed_synthetic_event(runner, event, source, dict(_SERVER_ERROR)) is False
    assert runner._enqueue_fifo.call_count == 0


def test_a_trusted_restored_trail_is_not_mistaken_for_a_person():
    trusted = {'internal': True, 'metadata': {'notification_origin': 'delegation_result'}}
    event = SimpleNamespace(metadata={}, _native_absorbed_synthetic=[trusted])
    assert retry._absorbed_unproven(event) is False


@pytest.mark.asyncio
async def test_a_zero_call_exhaustion_does_not_bypass_the_proof_as_an_unseen_completion(tmp_path, monkeypatch):
    zero = {'failed': True, 'failure_reason': 'rate_limit', 'api_calls': 0, 'messages': [], 'final_response': ''}
    assert retry.unseen_completion(zero) is False
    _runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, zero)
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        _, outcome = await authority._execute_claimed(ref, live, row)
        assert outcome != 'deferred'
        assert retry_state(authority.persistence, row['admission_id']) == {}
        assert seen == []
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_cancelled_stop_still_interrupts_a_claim_that_read_the_clock_first(tmp_path, monkeypatch):
    """The drain claimed the due re-offer before the Stop: the stamp, the running-claim snapshot and
    its exact-generation interrupt share 1 loop step, so cancelling the Stop caller while its durable
    write is pending cannot skip the interrupt."""
    from gateway.session_runtime_workers import mutation_tasks
    runner, authority, ref, clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    write = retry._durable_write

    def slow(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(30)
        return write(*args)

    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
        claimed, _ = await authority._claim_next(ref, live)
        monkeypatch.setattr(retry, '_durable_write', slow)
        task = asyncio.create_task(runner._hm_stop_owner_turn(live.route))
        await asyncio.wait_for(entered.wait(), 30)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*mutation_tasks(authority))
        assert authority.pending_stops.get(ref.session_id) == claimed['generation']
        assert 'route:' + live.route in _durable_stops(authority)
    finally:
        release.set()
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_stop_stamp_survives_repeated_storage_failures_and_a_restart(tmp_path, monkeypatch):
    """The requeue committed; the Stop's durable stamp then fails transiently, more than once. The
    write keeps retrying, and once it lands the next process (no loop-side stamps) still ends it."""
    import sqlite3
    from gateway.session_runtime_workers import mutation_tasks
    _runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    write, failures = retry._durable_write, []

    def flaky(authority_, fn):
        if len(failures) < 3:
            failures.append(True)
            raise sqlite3.OperationalError('database is locked')
        return write(authority_, fn)

    monkeypatch.setattr(retry, '_WRITE_RETRY_MIN_S', 0.0)
    monkeypatch.setattr(retry, '_WRITE_RETRY_MAX_S', 0.0)
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        monkeypatch.setattr(retry, '_durable_write', flaky)
        request = retry._request_key(row)
        await retry.persist_claim_stop(authority, request, retry.note_claim_stop(authority, request))
        await asyncio.gather(*mutation_tasks(authority))
        assert len(failures) == 3 and request in _durable_stops(authority)
        retry._stops(authority).clear()  # a restart keeps only state.db
        clock.now += 3600
        await authority._drain(ref)
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert seen == []
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_deferred_claim_releases_its_post_delivery_cleanup(tmp_path, monkeypatch):
    """The deferred generation sends nothing: its cleanup fires now, not after a later generation
    of the same admission overwrote its slots."""
    from gateway import session_ingress
    _runner, authority, ref, _clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    fired = []
    owner = SimpleNamespace(claim_post_delivery=lambda *a: None)

    async def fire(session_key, generation):
        fired.append((session_key, generation))
    owner._fire_post_delivery_callback = fire
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        session_ingress._registry(authority, 'post_deliveries')[row['admission_id']] = (owner, 'k', 1)
        session_ingress._registry(authority, 'waiter_post_deliveries')[row['admission_id']] = (owner, 'k', 2)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        await asyncio.sleep(0)
        assert sorted(fired) == [('k', 1), ('k', 2)]
        assert row['admission_id'] not in session_ingress._registry(authority, 'post_deliveries')
        assert row['admission_id'] not in session_ingress._registry(authority, 'waiter_post_deliveries')
    finally:
        authority.persistence.close()


def test_a_timed_out_tail_after_a_successful_opener_keeps_its_owner_recorded_failure():
    """The owner recorded the tail's timeout; the executor's result is still the opener's success.
    The chain mark must not replace that authoritative failure with the opener."""
    from gateway.session_automation_retry import held_runtime_refusal
    from gateway.session_results import execution_result
    timeout = {'final_response': '', 'messages': [], 'failed': True, 'completed': False,
               'error': 'The agent timed out.', 'api_calls': 1}
    captured = {'automation_claim': True, 'chained': True,
                'result': {'final_response': 'opener done', 'messages': [], 'api_calls': 1},
                'terminal_result': timeout}
    token = execution_result.set(captured)
    try:
        assert held_runtime_refusal(SimpleNamespace(internal=True, metadata={}), captured['result']) is False
    finally:
        execution_result.reset(token)
    terminal = captured['terminal_result']
    assert terminal['failed'] is True and terminal['error'] == 'The agent timed out.'
    assert terminal['queued_followup'] is True


def test_a_chained_tail_exhaustion_keeps_its_own_boundary():
    """A tail (possibly a person's queued turn) exhausted after an automation opener succeeded:
    no automation notice replaces the tail's own failed-turn boundary."""
    from gateway.session_automation_retry import exhausted_automation_notice
    row = {'payload': {'local_automation_v1': {}}, 'request_id': '["async_delegation","d",""]'}
    assert exhausted_automation_notice(_receipt_226344(queued_followup=True), row) is None
    assert exhausted_automation_notice(_receipt_226344(), row) is not None


@pytest.mark.asyncio
async def test_a_cooldown_expiring_while_the_stop_mark_retries_never_runs_the_re_offer(tmp_path, monkeypatch):
    """The Stop's durable stamp keeps failing transiently; meanwhile the cooldown expires and the
    drain claims the row. The loop-side stamp settles that claim interrupted unrun."""
    import sqlite3
    from gateway.session_runtime_workers import mutation_tasks
    runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    write, failing = retry._durable_write, asyncio.Event()
    allow = threading.Event()
    loop = asyncio.get_running_loop()

    def flaky(authority_, fn):
        if not allow.is_set():
            loop.call_soon_threadsafe(failing.set)
            raise sqlite3.OperationalError('database is locked')
        return write(authority_, fn)

    monkeypatch.setattr(retry, '_WRITE_RETRY_MIN_S', 0.01)
    monkeypatch.setattr(retry, '_WRITE_RETRY_MAX_S', 0.01)
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        monkeypatch.setattr(retry, '_durable_write', flaky)
        stop = asyncio.create_task(runner._hm_stop_owner_turn(live.route))
        await asyncio.wait_for(failing.wait(), 30)
        clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
        assert _durable_stops(authority) == {}
        await authority._drain(ref)  # crosses the deadline between failed and successful mark attempts
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert seen == []
        allow.set()
        await stop
        await asyncio.gather(*mutation_tasks(authority))
        assert seen == []
        assert 'route:' + live.route in _durable_stops(authority)
    finally:
        allow.set()
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_stop_during_cooldown_leaves_a_named_recovery_note(tmp_path, monkeypatch):
    """The requeue archived the input and its failed-turn boundary: the stopped retry must say why
    the work never ran again."""
    runner, authority, ref, _clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        await runner._hm_stop_owner_turn(live.route)
        await authority._drain(ref)
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert seen == []
        with raw_holder(authority.persistence)._read_ctx() as conn:
            tail = conn.execute("SELECT content, display_kind FROM messages WHERE content LIKE ? "
                                "ORDER BY id DESC LIMIT 1", ('%waiting to be retried%',)).fetchone()
        assert tail is not None and tail[1] == 'failed_turn'
        assert 'delegation deleg-exhausted' in tail[0] and 'not run again' in tail[0]
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_an_unreadable_retry_clock_at_claim_is_retried_not_settled_failed(tmp_path, monkeypatch):
    """A transient read failure of the retry clock after the claim commits is not an executed
    failure: the read retries and the fresh delegation result is delivered once."""
    import sqlite3
    _runner, authority, ref, _clock, _seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    read, failures = retry._claim_view, []

    def flaky(*args):
        if not failures:
            failures.append(True)
            raise sqlite3.OperationalError('database is locked')
        return read(*args)

    monkeypatch.setattr(retry, '_WRITE_RETRY_MIN_S', 0.0)
    monkeypatch.setattr(retry, '_WRITE_RETRY_MAX_S', 0.0)
    monkeypatch.setattr(retry, '_claim_view', flaky)
    monkeypatch.setattr(retry, 'retry_ready', lambda *_a: _true())
    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        _response, outcome = await authority._execute_claimed(ref, live, row)
        assert failures == [True]
        assert outcome == 'deferred'  # the first run is the exhaustion; the claim itself did not fail
    finally:
        authority.persistence.close()


async def _true():
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [False, True], ids=['same-process', 'after-restart'])
async def test_a_route_rotation_during_a_stop_write_backoff_never_runs_the_re_offer(tmp_path, monkeypatch, restart):
    """/new moves the waiting re-offer to a fresh admission and session while the Stop's durable write
    is still backing off. The stamp is the route's, which the move keeps: the replacement settles
    interrupted unrun, in this process and, once the write lands, in the next one."""
    import sqlite3
    from gateway.session_automation import admit_route_wake, move_route_wakes
    from gateway.session_runtime_workers import mutation_tasks
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    key = metadata['gateway_session_key']
    clock = SimpleNamespace(now=1000.0)
    _use_retry_clock(monkeypatch, clock)
    monkeypatch.setattr(retry, '_WRITE_RETRY_MIN_S', 0.01)
    monkeypatch.setattr(retry, '_WRITE_RETRY_MAX_S', 0.01)
    write, failing, allow = retry._durable_write, asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    ran = []

    def flaky(authority_, fn):
        if not allow.is_set():
            loop.call_soon_threadsafe(failing.set)
            raise sqlite3.OperationalError('database is locked')
        return write(authority_, fn)

    async def seed(_event):
        return None

    async def record(event):
        ran.append(event.text)

    try:
        monkeypatch.setattr(runner, '_handle_message', seed)
        await authority._drain(ref)
        assert await admit_route_wake(runner, adapter, source, 'WAKE', 'kanban-wake')
        monkeypatch.setattr(runner, '_handle_message', _always_exhausted)
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        monkeypatch.setattr(retry, '_durable_write', flaky)
        stop = asyncio.create_task(runner._hm_stop_owner_turn(live.route))
        await asyncio.wait_for(failing.wait(), 30)
        stop.cancel()  # the caller goes away; the shielded write keeps retrying
        entry = runner.session_store.reset_session(key)
        await move_route_wakes(runner, key, ref.session_id)
        ref = SessionRef(authority.profile_id, entry.session_id)
        live = authority.sessions[ref.session_id]
        waiting, = list_session_admissions(authority, session_id=ref.session_id)
        assert waiting['admission_id'] != row['admission_id'] and waiting['status'] == 'queued'
        if restart:
            allow.set()
            await asyncio.gather(*mutation_tasks(authority), return_exceptions=True)
            assert 'route:' + key in _durable_stops(authority)
            retry._stops(authority).clear()  # a restart keeps only state.db
        clock.now = retry_state(authority.persistence, waiting['admission_id'])['due_at']
        monkeypatch.setattr(runner, '_handle_message', record)
        await authority._drain(ref)
        settled = get_session_admission(authority, admission_id=waiting['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert ran == []
    finally:
        allow.set()
        authority.persistence.close()


@pytest.mark.asyncio
async def test_a_stop_landing_while_the_claim_reads_its_clock_is_still_honored(tmp_path, monkeypatch):
    """The claim's read returns the pre-Stop snapshot after the Stop's durable stamp committed. The
    loop-side stamp is read after the snapshot and never removed, so the claim still settles it."""
    from gateway.session_runtime_workers import mutation_tasks
    _runner, authority, ref, clock, seen = await _drive(tmp_path, monkeypatch, _receipt_226344())
    read, entered, release = retry._claim_view, asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def held(*args):
        snapshot = read(*args)
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(30)
        return snapshot

    try:
        live = authority.sessions[ref.session_id]
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
        monkeypatch.setattr(retry, '_claim_view', held)
        claimed, _ = await authority._claim_next(ref, live)
        run = asyncio.create_task(authority._execute_claimed(ref, live, claimed))
        await asyncio.wait_for(entered.wait(), 30)
        await retry.persist_route_stop(authority, ref, retry.note_route_stop(authority, ref))
        await asyncio.gather(*mutation_tasks(authority))
        release.set()
        response, outcome = await run
        from gateway.session_settlement_recovery import settle_and_deliver
        await settle_and_deliver(authority, live, ref, claimed, response, outcome)
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
        assert seen == []
    finally:
        release.set()
        authority.persistence.close()


@pytest.mark.parametrize('native', [
    {'automation': {'kind': 'kanban-wake'}, 'attended_activity': {'received_at': 1.0}},
    {'automation': {'kind': 'kanban-wake'}, 'absorbed_synthetic': [None]},
], ids=['attended-receipt', 'absorbed-person'])
def test_an_envelope_recording_a_persons_activity_is_not_re_offered(native):
    """The FIFO re-offer agrees with the row's own unattended verdict: explicit evidence of a person
    on a restored automation envelope fails closed."""
    row = {'principal_id': 'automation:kanban', 'request_id': '["kanban-wake","route","abc"]',
           'payload': {'native_text_v1': native}}
    assert retry.re_offer_eligible(row) is False
    unattended = dict(row, payload={'native_text_v1': {'automation': {'kind': 'kanban-wake'}}})
    assert retry.re_offer_eligible(unattended) is True


@pytest.mark.asyncio
@pytest.mark.parametrize('stopped', [False, True], ids=['re-offer', 'stopped'])
async def test_a_local_failed_delegation_re_offer_is_not_a_second_unattended_wake(tmp_path, monkeypatch, stopped):
    """The exhausted first claim spent the last unattended wake. Its re-offer is the same wake, not a
    new one, so it runs rather than turning into a note; a re-offer a Stop ended settles interrupted
    with its recovery note instead of being recorded as a delivered note."""
    from gateway.session_completion_notes import UNATTENDED_WAKE_LIMIT
    from gateway.session_results import execution_result
    from tests.gateway.test_session_end_delegations import _admissions, _local
    from tests.gateway.test_unviewed_completion_notes import _target
    from tests.gateway.test_unviewed_delegation_failure_turn import _batch, _notes
    from agent.subagents import background as delegation
    delegation._reset_for_tests()
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    clock = SimpleNamespace(now=1000.0)
    _use_retry_clock(monkeypatch, clock)
    seen = []

    async def handle(event):
        if not seen:
            seen.append(None)
            execution_result.get()['result'] = _receipt_226344()
            return
        seen.append(event.text)
        return 'ok'

    try:
        live = authority.sessions[ref.session_id]
        route, target = live.route, _target(runner, authority, ref)
        runner._handle_message = handle
        live.unattended_wakes = UNATTENDED_WAKE_LIMIT - 1
        evt = dict(_batch(route, 'deleg_exhausted', 'error'), parent_session_id=target)
        assert await runner._deliver_async_delegation_group([evt]) is True
        row, _ = await authority._claim_next(ref, live)
        assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
        assert _admissions(authority, ref)[0]['status'] == 'queued'
        assert retry_state(authority.persistence, row['admission_id'])['exhausted']
        assert live.unattended_wakes == UNATTENDED_WAKE_LIMIT
        if stopped:
            retry.note_route_stop(authority, ref)
        clock.now = retry_state(authority.persistence, row['admission_id'])['due_at']
        await authority._drain(ref)
        settled = get_session_admission(authority, admission_id=row['admission_id'])
        assert _notes(authority, target, 'deleg_exhausted') == []
        if stopped:
            assert (settled['status'], settled['outcome']) == ('terminal', 'interrupted')
            assert seen == [None] and _stopped_note(authority) is not None
        else:
            assert (settled['status'], settled['outcome']) == ('terminal', 'completed')
            assert len(seen) == 2 and 'deleg_exhausted' in seen[1]
            assert live.unattended_wakes == UNATTENDED_WAKE_LIMIT
    finally:
        delegation._reset_for_tests()
        authority.persistence.close()
