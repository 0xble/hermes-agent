"""A judged goal continuation always ends with an owner that will run it.

The post-turn judge runs 10-40 s after delivery. If its durable admission is refused at that
moment (route envelope not yet committed, authority draining, queue full), nothing retries it:
the goal stays active with no wait and no queued turn until a human types. The continuation is
handed to the durable goal-wait watcher instead, which admits it exactly once and defers to a
human turn. A shutdown-flushed slot wake transfers to the same watcher rather than being
appended to the transcript as a prompt that never ran.
"""
import asyncio
import json
from unittest.mock import patch
import uuid

import pytest

from gateway.session_persistence import authority_persistence
from hermes_cli.goals import manager as goals
from persistence.core.errors import AuthorityRefusal
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_goal_wait_durable_admission import (
    admit_session_input, list_session_admissions, publish_compression_child,
)

pytest_plugins = ("tests.gateway.test_goal_wait_durable_admission",)


def _judge_continue():
    return patch("hermes_cli.goals.manager.judge_goal",
                 return_value=("continue", "still needs work", False, None, False))


async def _run_hook(runner, source, key):
    entry = runner.session_store.lookup_by_session_key(key)
    with _judge_continue(), \
            patch("hermes_cli.goals.manager._evidence_only_read_only_status", return_value=False), \
            patch("hermes_cli.goals.manager._goal_progress_fingerprint", side_effect=lambda _e: uuid.uuid4().hex):
        await runner._post_turn_goal_continuation(
            session_entry=entry, source=source, final_response="partial progress")


def _refuse(monkeypatch, authority, how):
    if how == "no_receipt":
        monkeypatch.setattr("gateway.session_automation.committed_route_envelope", lambda *a, **k: None)
    else:
        async def refuse(*_args, **_kwargs):
            raise AuthorityRefusal(how)
        monkeypatch.setattr(authority, "admit_automation", refuse)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["no_receipt", "runtime_draining", "queue_full"])
async def test_refused_continuation_is_admitted_later_by_the_watcher(parked, monkeypatch, caplog, how):
    runner, adapter, authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()

    with monkeypatch.context() as refusal:
        _refuse(refusal, authority, how)
        await _run_hook(runner, source, key)
    assert rows() == []
    assert key not in adapter._pending_messages
    assert goals.load_goal(sid).waiting_since > 0, "continuation dropped with no owner"

    with caplog.at_level("INFO", logger="gateway.run_goal_wait"):
        await runner._goal_wakeup_fire_one(sid)
        await runner._goal_wakeup_fire_one(sid)
    admitted = rows()
    assert len(admitted) == 1 and admitted[0]["status"] == "queued", admitted
    assert any("goal wakeup: continuation for session" in r.getMessage() and "admitted" in r.getMessage()
               for r in caplog.records)
    assert goals.load_goal(sid).status == "active"


@pytest.mark.asyncio
async def test_started_continuation_does_not_absorb_its_queued_successor(parked):
    runner, _, authority, source, sid, key, manager, rows, _ = parked
    manager.stop_waiting()
    entry = runner.session_store.lookup_by_session_key(key)
    with _judge_continue():
        await runner._post_turn_goal_continuation(
            session_entry=entry, source=source, final_response="first", user_initiated=True)
        claimed = authority_persistence(authority).admissions.claim(epoch=authority.epoch, session_id=sid)
        assert claimed
        for text in ("second", "third"):
            await runner._post_turn_goal_continuation(
                session_entry=entry, source=source, final_response=text, user_initiated=True)
    started, successor = rows()
    assert [started["status"], successor["status"]] == ["started", "queued"]
    assert started["request_id"] != successor["request_id"]
    assert all(json.loads(r["request_id"])[0] == "goal-continuation" for r in (started, successor))


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
async def test_same_round_coalesced_continuation_executes_once_and_can_recover(parked, monkeypatch, resume):
    from gateway.session_contract import SessionRef
    from hermes_cli.session_controls import refresh_goal_continuation

    runner, _, authority, source, sid, key, manager, rows, _ = parked
    manager.stop_waiting()
    entry = runner.session_store.lookup_by_session_key(key)
    with _judge_continue():
        await runner._post_turn_goal_continuation(
            session_entry=entry, source=source, final_response="first", user_initiated=True)
        # Delivery has finished but the second turn's judge still owns its verdict.
        with patch.object(runner, "_pending_post_turn_bookkeeping", {key: 1}, create=True):
            claim, _ = await authority._claim_next(SessionRef(authority.profile_id, sid), authority.sessions[sid])
            assert claim == "automation_wait"
        await runner._post_turn_goal_continuation(
            session_entry=entry, source=source, final_response="second", user_initiated=True)
    admitted, = rows()
    assert admitted["status"] == "queued"
    current = goals.GoalManager(sid)
    assert current.state.turns_used == 2
    if resume:
        current.pause()
        current.resume()
    executed = []

    async def prepare(event, *args, **kwargs):
        if refresh_goal_continuation(event, sid) is not None:
            executed.append(event)
        return "continued"

    monkeypatch.setattr(runner, "_handle_message_with_agent", prepare)
    monkeypatch.setattr(runner, "_defer_post_turn_hooks", lambda **kw: asyncio.sleep(0))
    await authority._drain(SessionRef(authority.profile_id, sid))
    assert [row["status"] for row in rows()] == ["terminal"]
    assert len(executed) == int(not resume)
    if not resume:
        assert await runner._rearm_failed_goal_continuation(
            event=executed[0], agent_result={"failed": True}, source=source, session_entry=entry,
        ) == "rearmed"
        assert goals.load_goal(sid).waiting_since > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_human,stamped", [(False, True), (True, True), (True, False)])
async def test_pre_upgrade_continuation_cannot_absorb_a_new_judgment(parked, monkeypatch, extra_human, stamped):
    from gateway import session_route_wake
    from gateway.platforms.event import MessageEvent
    from gateway.run_goals import post_turn_bookkeeping_pending
    from gateway.session_contract import SessionRef
    from tests.waiting import async_wait_until

    runner, adapter, authority, source, sid, key, manager, rows, _ = parked
    manager.stop_waiting()
    entry = runner.session_store.lookup_by_session_key(key)
    admit = session_route_wake.admit_route_wake_receipt

    async def previous_format(*args, **kwargs):
        # The old gateway stamped the goal and dispatch time but had no round identity.
        kwargs["identity"] = json.dumps(["goal-continuation", key, uuid.uuid4().hex], separators=(",", ":"))
        kwargs["event"].metadata.pop("goal_continuation_round")
        kwargs["event"]._goal_round = None
        if not stamped:
            kwargs.pop("event")
            kwargs.pop("goal_wait_factory")
        return await admit(*args, **kwargs)

    ran = []

    async def execute(*args, **kwargs):
        ran.append("human" if kwargs.get("inbound_message_id") == "human-2" else "goal")
        return {"final_response": "ok", "api_calls": 0, "messages": []}

    monkeypatch.setattr(runner, "_run_agent", execute)
    monkeypatch.setattr(runner, "_handle_message_with_agent", type(runner)._handle_message_with_agent.__get__(runner))
    with _judge_continue():
        with patch.object(session_route_wake, "admit_route_wake_receipt", previous_format):
            await runner._post_turn_goal_continuation(
                session_entry=entry, source=source, final_response="first", user_initiated=True)
        assert len(rows()) == 1
        if extra_human:
            await adapter.handle_message(MessageEvent(
                text="Please continue", source=source, message_id="human-2", reply_expected=True))
            await async_wait_until(lambda: len(rows()) == 2, timeout=10, what="human row queued")
        await asyncio.wait_for(authority._drain(SessionRef(authority.profile_id, sid)), timeout=20)
        await async_wait_until(lambda: not post_turn_bookkeeping_pending(runner, key),
                               timeout=15, what="post-delivery judgment finished")
        await runner._goal_wakeup_fire_one(sid)
        await runner._goal_wakeup_fire_one(sid)
    assert ran == (["human", "goal"] if extra_human else ["goal"])


@pytest.mark.asyncio
async def test_admitted_continuation_is_not_also_handed_to_the_watcher(parked):
    runner, _adapter, _authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()

    await _run_hook(runner, source, key)
    await runner._goal_wakeup_fire_one(sid)

    assert len(rows()) == 1
    assert goals.load_goal(sid).waiting_since == 0


@pytest.mark.asyncio
async def test_watcher_defers_to_a_human_turn_that_arrived_after_handoff(parked, monkeypatch):
    runner, adapter, authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    with monkeypatch.context() as refusal:
        _refuse(refusal, authority, "runtime_draining")
        await _run_hook(runner, source, key)

    adapter._active_sessions[key] = asyncio.Event()
    await runner._goal_wakeup_fire_one(sid)

    assert rows() == []
    assert goals.load_goal(sid).waiting_since > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["shutdown", "adapter_shutdown"])
async def test_shutdown_slot_wake_gets_one_durable_turn(parked, reason):
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file
    from hermes_constants import get_hermes_home
    from pathlib import Path

    runner, _adapter, _authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    wake = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    before = runner.session_store.load_transcript(sid)
    assert flush_pending_to_file({key: wake}, reason=reason) == 1

    recover_pending_shutdown_flush(runner, candidates=[])
    recover_pending_shutdown_flush(runner, candidates=[])
    assert runner.session_store.load_transcript(sid) == before
    assert not list((Path(get_hermes_home()) / "pending_messages").glob("*.json"))
    assert goals.load_goal(sid).waiting_since > 0
    await runner._goal_wakeup_fire_one(sid)
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1 and rows()[0]["status"] == "queued"


@pytest.mark.asyncio
async def test_lost_receipt_with_failed_lookup_runs_the_wake_once(parked, monkeypatch):
    runner, _adapter, authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    original = authority.admit_automation

    async def commit_then_lose_receipt(*args, **kwargs):
        await original(*args, **kwargs)
        raise ConnectionError("acknowledgement lost after commit")

    def lookup_unavailable(*_args, **_kwargs):
        raise OSError("receipt lookup unavailable")

    with monkeypatch.context() as lost:
        lost.setattr(authority, "admit_automation", commit_then_lose_receipt)
        lost.setattr(type(authority_persistence(authority).admissions), "find", lookup_unavailable)
        await _run_hook(runner, source, key)
    assert len(rows()) == 1
    assert goals.load_goal(sid).waiting_since == 0, "a committed wake was also handed to the watcher"
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1


@pytest.mark.asyncio
async def test_flushed_native_retry_with_producer_id_gets_one_durable_turn(parked):
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file

    runner, _adapter, _authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    wake = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    # A restored native continuation keeps its producer admission identity as message_id.
    wake.message_id = json.dumps(["goal-continuation", key, "retry"])
    before = runner.session_store.load_transcript(sid)
    assert flush_pending_to_file({key: wake}, reason="shutdown") == 1

    recover_pending_shutdown_flush(runner, candidates=[])
    assert runner.session_store.load_transcript(sid) == before
    assert goals.load_goal(sid).waiting_since > 0, "proven synthetic retry stranded in the spool"
    await runner._goal_wakeup_fire_one(sid)
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1


@pytest.mark.asyncio
async def test_handed_off_continuation_executes_as_a_goal_turn(parked, monkeypatch):
    from tests.waiting import async_wait_until

    runner, _adapter, authority, source, sid, key, manager, rows, adapter_calls = parked
    manager.stop_waiting()
    with monkeypatch.context() as refusal:
        _refuse(refusal, authority, "runtime_draining")
        await _run_hook(runner, source, key)

    ran = []

    async def turn(event, *args, **kwargs):
        ran.append(dict(event.metadata))
        return "continued"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    monkeypatch.setattr(runner, "_defer_post_turn_hooks", lambda **_kw: asyncio.sleep(0))
    monkeypatch.setattr(authority, "_schedule", type(authority)._schedule.__get__(authority))
    await runner._goal_wakeup_fire_one(sid)
    await async_wait_until(lambda: bool(ran) and rows()[0]["status"] == "terminal",
                           timeout=20, what="handed-off continuation turn")
    assert len(ran) == 1 and ran[0].get("goal_continuation") is True
    assert len(rows()) == 1
    adapter_calls.assert_not_called()


def _remove_and_continue(manager):
    from hermes_cli.goal_command import dispatch_goal_command
    result = dispatch_goal_command(manager, 'remove subgoal 1', authorize_gate=lambda: None)
    assert result.prompt
    return result.prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["capacity", "lease"])
@pytest.mark.parametrize('control', ['none', 'wait', 'unwait', 'dispatched', 'resume', 'remove', 'add', 'subgoal_only', 'edited_before_dispatch'])
async def test_unexecuted_wake_reclaims_same_row_after_refusal(parked, monkeypatch, boundary, control):
    from types import SimpleNamespace
    from gateway import session_automation_retry as retry
    from gateway.session_contract import SessionRef
    from gateway.turn_lease import TurnLeaseTimeoutError
    from tests.gateway.test_max_concurrent_sessions import _occupy_session

    runner, _, authority, _, sid, key, _, rows, _ = parked
    ref = SessionRef(authority.profile_id, sid)
    if control == 'edited_before_dispatch':
        prior = goals.GoalManager(sid)
        prior.add_subgoal('temporary criterion')
        _remove_and_continue(prior)
    await runner._goal_wakeup_fire_one(sid)
    live = authority.sessions[sid]
    row, _ = await authority._claim_next(ref, live)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(retry, 'time', SimpleNamespace(time=lambda: clock.now))
    if boundary == "capacity":
        runner.config.max_concurrent_sessions = 1
        busy = _occupy_session(runner)
    else:
        runner._handle_message_with_agent.side_effect = TurnLeaseTimeoutError(
            sid, owner_key=key, generation=1, wait_seconds=0)
    assert await authority._execute_claimed(ref, live, row) == (None, 'deferred')
    assert rows()[0]['status'] == 'queued'
    if boundary == "capacity":
        runner._running_agents.pop(busy)
    from hermes_cli.session_controls import refresh_goal_continuation
    current = goals.GoalManager(sid)
    if control in ('wait', 'unwait', 'dispatched'):
        # A PID exit, unlike a timer, can dispatch during the old row's backoff.
        monkeypatch.setattr(goals, '_pid_alive', lambda pid: True)
        from hermes_cli.goal_command import dispatch_goal_command
        dispatch_goal_command(current, 'wait 123 new barrier', authorize_gate=lambda: None)
        if control != 'wait':
            if control == 'unwait':
                dispatch_goal_command(current, 'unwait', authorize_gate=lambda: None)
            else:
                monkeypatch.setattr(goals, '_pid_alive', lambda pid: False)
            await runner._goal_wakeup_fire_one(sid)
            dispatched = goals.load_goal(sid)
            assert dispatched is not None and not dispatched.waiting_since
    elif control == 'resume':
        current.pause()
        current.resume()
    elif control in ('add', 'remove', 'subgoal_only'):
        current.add_subgoal('new criterion')
        if control == 'remove':
            _remove_and_continue(current)
        elif control == 'subgoal_only':
            runner._apply_subgoal_command(current, 'remove 1')
            assert current.state is not None and not current.state.subgoals
    executed = []

    async def prepare(event, *args, **kwargs):
        if refresh_goal_continuation(event, sid) is not None:
            executed.append(event.metadata['goal_continuation_created_at'])

    runner._handle_message_with_agent.reset_mock(side_effect=True)
    runner._handle_message_with_agent.side_effect = prepare
    monkeypatch.setattr(runner, '_defer_post_turn_hooks', lambda **kw: asyncio.sleep(0))
    clock.now = retry.retry_state(authority_persistence(authority), row['admission_id'])['due_at']
    await authority._drain(ref)
    if control in ('unwait', 'dispatched'):
        assert current.state is not None and executed == [current.state.waiting_since]
        assert [item['status'] for item in rows()] == ['terminal', 'terminal']
        return
    assert len(executed) == int(control in ('none', 'add', 'subgoal_only', 'edited_before_dispatch'))
    settled, = rows()
    assert settled['status'] == 'terminal' and settled['admission_id'] == row['admission_id']


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse", [True, False])
@pytest.mark.parametrize('control', ['resume', 'remove'])
async def test_control_supersedes_delayed_judgment(parked, monkeypatch, refuse, control):
    from gateway import session_route_wake

    runner, _, _, source, sid, key, manager, rows, _ = parked
    manager.stop_waiting()
    admit = session_route_wake.admit_route_wake_receipt
    resumed = []

    async def resume_first(*args, **kwargs):
        current = goals.GoalManager(sid)
        if control == 'remove':
            current.add_subgoal('superseded criterion')
            resumed.append(_remove_and_continue(current))
        else:
            current.pause()
            resumed.append(current.resume())
        return None if refuse else await admit(*args, **kwargs)

    monkeypatch.setattr(session_route_wake, 'admit_route_wake_receipt', resume_first)
    await _run_hook(runner, source, key)
    state = goals.load_goal(sid)
    assert state is not None and resumed and not rows() and not state.waiting_since


@pytest.mark.asyncio
@pytest.mark.parametrize('control', ['wait', 'dispatched', 'resume', 'evaluation', 'remove'])
@pytest.mark.parametrize('budget', [0, 1])
async def test_late_failure_cannot_overwrite_new_owner(parked, control, budget):
    runner, _, _, source, sid, _, manager, _, _ = parked
    manager.stop_waiting()
    event = runner._synthetic_prompt_event(source, 'continue', reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    event.metadata['gateway_internal_retry_count'] = budget
    if control in ('wait', 'dispatched'):
        manager.wait_for_seconds(60, 'new barrier')
        if control == 'dispatched':
            manager.state.waiting_until = 1
            manager._save()
            await runner._goal_wakeup_fire_one(sid)
            dispatched = goals.load_goal(sid)
            assert dispatched is not None and not dispatched.waiting_since
    elif control == 'resume':
        manager.pause()
        manager.resume()
    elif control == 'remove':
        manager.add_subgoal('superseded criterion')
        _remove_and_continue(manager)
    else:
        manager.state.last_turn_at = event.metadata['goal_continuation_created_at'] + 1
        manager._save()
    before = goals.load_goal(sid)
    assert before is not None
    await runner._run_post_turn_hooks(agent_result={'failed': True, 'failure_retryable': True},
                                      source=source, is_internal=True, event=event)
    assert goals.load_goal(sid) == before


@pytest.mark.asyncio
@pytest.mark.parametrize('actor', ['user', 'agent'])
async def test_replacement_does_not_inherit_retry_budget(parked, actor):
    from hermes_cli.goals_autonomy import autonomous_edit

    _, _, _, _, sid, _, manager, _, _ = parked
    manager.state.waiting_retry_count = 1
    manager.state.spent_retry_wake_at = manager.state.waiting_since
    manager._save()
    args = dict(reason='new objective', goal='replacement objective')
    result = (manager.replace(actor='user', **args) if actor == 'user' else
              autonomous_edit(manager, kind='replace', **args))
    assert result['ok']
    state = goals.load_goal(sid)
    assert state is not None and not state.waiting_retry_count and not state.spent_retry_wake_at


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_goal', [True, False])
async def test_chain_refusal_never_replays_opener(parked, terminal_goal, monkeypatch):
    from unittest.mock import AsyncMock
    from gateway.turn_context import TurnContext
    from gateway.session_contract import SessionRef
    from gateway.session_results import finish_result
    from gateway.platforms.base import MessageEvent
    from gateway.session_automation_retry import held_runtime_refusal
    from gateway.session_results import execution_result

    runner, adapter, authority, source, sid, key, manager, rows, _ = parked
    await runner._goal_wakeup_fire_one(sid)
    ref = SessionRef(authority.profile_id, sid)
    row, _ = await authority._claim_next(ref, authority.sessions[sid])
    wake = runner._synthetic_prompt_event(source, 'continue', reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    human = MessageEvent(text='follow up', source=source)
    head, tail = (human, wake) if terminal_goal else (wake, human)
    raw = dict(failed=True, completed=False, api_calls=0, messages=[], tools=[],
               failure_retryable=True, pre_execution_runtime_refusal=True)
    captured: dict = dict(result=raw, automation_claim=not terminal_goal)
    token = execution_result.set(captured)
    try:
        ctx = TurnContext(source=source, session_key=key, session_id=sid, run_generation=1, history=[])
        monkeypatch.setattr(runner, '_run_agent', AsyncMock(return_value=raw))
        merged = await runner._run_agent_queued_followup(
            ctx, adapter, tail.text, tail, '', {'interrupted': True, 'messages': []}, None)
        identity = merged['queued_terminal_goal_identity']
        assert not held_runtime_refusal(head, merged)
        assert not captured.get('terminal_result', raw).get('pre_execution_runtime_refusal')
        finish_result(authority_persistence(authority), epoch=authority.epoch, row=row, response=None, outcome='completed',
                      result={'result': captured['terminal_result'], 'usage': {}})
        assert rows()[0]['status'] == 'terminal'
        head._post_turn_goal_identity = identity
        await runner._run_post_turn_hooks(agent_result=merged, source=source, is_internal=False, event=head)
    finally:
        execution_result.reset(token)
    state = goals.load_goal(sid)
    assert state is not None and state.status == 'active' and state.waiting_retry_count == int(terminal_goal)


@pytest.mark.asyncio
@pytest.mark.parametrize('terminal_goal', [True, False])
async def test_failure_settles_only_terminal_wake(parked, terminal_goal):
    from gateway.platforms.base import MessageEvent

    runner, _, _, source, sid, _, manager, _, _ = parked
    manager.stop_waiting()
    wake = runner._synthetic_prompt_event(source, 'continue', reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    wake.metadata['gateway_internal_retry_count'] = 1
    human = MessageEvent(text='follow up', source=source)
    head, tail = (human, wake) if terminal_goal else (wake, human)
    head._post_turn_goal_identity = runner._post_turn_goal_identity(tail, queued=True)
    await runner._run_post_turn_hooks(agent_result={'failed': True, 'failure_retryable': True},
                                      source=source, is_internal=head.internal, event=head)
    state = goals.load_goal(sid)
    assert state is not None and not state.waiting_since
    assert state.status == ('paused' if terminal_goal else 'active')


@pytest.mark.asyncio
@pytest.mark.parametrize("case, budget", [
    ("refused", 1), ("failed", 0), ("policy", 0), ("terminal", 0),
    ("chain_shutdown", 0), ("chain_shutdown", 1), ("restart", 0), ("restart", 1), ("executed", 0), ("not_requeued", 0),
])
async def test_recovered_failure_has_one_durable_retry_owner(parked, monkeypatch, case, budget):
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART
    from gateway.session_automation_retry import held_runtime_refusal
    from gateway.session_results import execution_result
    from tests.waiting import async_wait_until

    runner, adapter, authority, source, sid, key, manager, rows, _ = parked
    refused = case == "refused"
    manager.state.waiting_retry_count = budget
    manager._save()
    ran = []
    settled = asyncio.Event()
    hooks = runner._run_post_turn_hooks

    async def observe(**kwargs):
        await hooks(**kwargs)
        settled.set()

    async def turn(event, *args, **kwargs):
        ran.append(event)
        result = {"failed": True, "completed": False, "failure_retryable": True, "api_calls": int(not refused)}
        if case in ("chain_shutdown", "restart", "executed", "not_requeued"):
            runner._draining = case != "not_requeued"
            result = {"interrupted": True, "api_calls": int(case == "executed"),
                      "interrupt_message": _INTERRUPT_REASON_GATEWAY_RESTART, "interrupt_source": "gateway_shutdown"}
        elif case == "policy":
            result.update(failure_reason="content_policy_blocked")
        elif case == "terminal":
            result.update(failure_retryable=False)
        captured = execution_result.get()
        assert captured is not None
        captured["result"] = result
        if case == "chain_shutdown":
            result = dict(result, queued_terminal_goal_identity=runner._post_turn_goal_identity(tail, queued=True),
                          queued_terminal_source=source)
            assert not held_runtime_refusal(event, result)
            event._post_turn_goal_identity = result['queued_terminal_goal_identity']
        if refused:
            result["pre_execution_runtime_refusal"] = True
            if held_runtime_refusal(event, result):
                return None
        event._agent_turn_succeeded = False
        entry = runner.session_store.lookup_by_session_key(key)
        return await runner._hmwa_deliver_turn_response(event, source, entry, key, 1, result, [], "", "", False)

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    monkeypatch.setattr(runner, "_run_post_turn_hooks", observe)
    monkeypatch.setattr(authority, "_schedule", type(authority)._schedule.__get__(authority))
    if case == "chain_shutdown":
        from gateway.platforms.base import MessageEvent
        manager.stop_waiting()
        tail = runner._synthetic_prompt_event(source, 'continue', reply_expected=False,
            goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
        tail.metadata['gateway_internal_retry_count'] = budget
        await adapter.handle_message(MessageEvent(text='opener', source=source, message_id='opener'))
    else:
        await runner._goal_wakeup_fire_one(sid)
    if refused:
        # A refused claim delivers nothing. Run the deferred fallback without its cosmetic timeout.
        await async_wait_until(lambda: bool(ran) and hasattr(ran[0], "_post_turn_bookkeeping_fallback"),
                               timeout=10, what="refused claim bookkeeping")
        await ran[0]._post_turn_bookkeeping_fallback()
    expected = "queued" if refused or case == "restart" else "terminal"
    await async_wait_until(lambda: bool(ran) and rows()[0]["status"] == expected, timeout=10, what="FIFO settlement")
    if case == "restart":
        fallback = getattr(ran[0], "_post_turn_bookkeeping_fallback", None)
        if fallback is not None:
            await fallback()
    else:
        await asyncio.wait_for(settled.wait(), 10)
    state = goals.load_goal(sid)
    assert len(ran) == len(rows()) == 1 and not adapter._pending_messages
    assert state is not None
    if case in ("policy", "terminal"):
        assert state.status == "paused" and not state.waiting_since
        assert state.paused_reason == "non-retryable goal continuation failure"
        return
    assert state.status == "active"
    if expected == "queued":
        assert not state.waiting_since and not state.consecutive_continuation_failures
    else:
        assert state.waiting_since and state.waiting_retry_count == (budget or int(case == "failed"))
        if case == "chain_shutdown":
            assert not state.consecutive_continuation_failures


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [0, 1])
async def test_adapter_shutdown_before_first_call_keeps_budget(parked, budget):
    import time
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART
    from gateway.session_results import execution_result

    runner, _, _, source, sid, key, manager, rows, _ = parked
    manager.stop_waiting()
    event = runner._synthetic_prompt_event(source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    event.metadata["gateway_internal_retry_count"] = budget
    result = {"interrupted": True, "api_calls": 0, "interrupt_message": _INTERRUPT_REASON_GATEWAY_RESTART,
              "interrupt_source": "gateway_shutdown"}
    entry = runner.session_store.lookup_by_session_key(key)
    assert execution_result.get() is None
    delivered = await runner._hmwa_deliver_turn_response(event, source, entry, key, 1, result, [], "", "", False)
    event._agent_turn_succeeded = False
    await runner._run_post_turn_hooks(agent_result=delivered, source=source, is_internal=True, event=event)
    state = goals.load_goal(sid)
    assert state is not None and state.status == "active" and 0 < state.waiting_until <= time.time()
    assert not state.consecutive_continuation_failures and state.waiting_retry_count == budget and not rows()


@pytest.mark.asyncio
@pytest.mark.parametrize("preempted", [False, True])
async def test_flushed_retry_keeps_its_spent_retry_budget(parked, monkeypatch, preempted):
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file
    from tests.waiting import async_wait_until

    runner, _adapter, authority, source, sid, key, manager, _rows, _calls = parked
    manager.stop_waiting()
    wake = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    wake.metadata["gateway_internal_retry_count"] = 1  # the one failed-turn retry, already spent
    assert flush_pending_to_file({key: wake}, reason="shutdown") == 1
    recover_pending_shutdown_flush(runner, candidates=[])

    ran = []

    async def turn(event, *args, **kwargs):
        ran.append(event)
        return "continued"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    monkeypatch.setattr(runner, "_defer_post_turn_hooks", lambda **_kw: asyncio.sleep(0))
    monkeypatch.setattr(authority, "_schedule", type(authority)._schedule.__get__(authority))
    await runner._goal_wakeup_fire_one(sid)
    await async_wait_until(lambda: bool(ran), timeout=20, what="recovered retry turn")
    assert ran[0].metadata.get("gateway_internal_retry_count") == 1
    # Its failure is exhausted: no further retry is scheduled.
    assert await runner._retry_failed_synthetic_event(ran[0], source, {"failed": True}) is False
    result = ({"interrupted": True, "interrupt_source": "gateway_user_turn_preemption"}
              if preempted else {"failed": True})
    entry = runner.session_store.lookup_by_session_key(key)
    delivered = await runner._hmwa_deliver_turn_response(
        ran[0], source, entry, key, 1, result, [], "", "", preempted)
    ran[0]._agent_turn_succeeded = False
    await runner._run_post_turn_hooks(agent_result=delivered, source=source, is_internal=True, event=ran[0])
    state = goals.load_goal(sid)
    assert state.status == ("active" if preempted else "paused")
    assert not state.waiting_since and len(_rows()) == 1


@pytest.mark.asyncio
async def test_retained_spool_is_not_handed_off_twice(parked, monkeypatch):
    from pathlib import Path
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file
    from hermes_constants import get_hermes_home

    runner, _adapter, _authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    wake = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    assert flush_pending_to_file({key: wake}, reason="shutdown") == 1
    spool_dir = Path(get_hermes_home()) / "pending_messages"
    real_unlink = Path.unlink

    def stuck_unlink(self, *args, **kwargs):
        if self.parent == spool_dir:
            raise PermissionError("spool is read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", stuck_unlink)
    recover_pending_shutdown_flush(runner, candidates=[])
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1 and goals.load_goal(sid).waiting_since == 0

    # A reconnect or later boot reads the retained spool again while the first turn is queued.
    assert list(spool_dir.glob("*.json"))
    recover_pending_shutdown_flush(runner, candidates=[])
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1, "one certified slot produced two runnable turns"
    assert goals.load_goal(sid).waiting_since == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("attach", [False, True])
async def test_local_chat_goal_wait_is_admitted_by_the_watcher(tmp_path, monkeypatch, attach):
    from tests.gateway.test_session_end_delegations import _local

    runner, authority, ref, _ = await _local(tmp_path, monkeypatch)
    monkeypatch.setattr(goals, "_get_session_db", lambda: authority_persistence(authority))
    manager = goals.GoalManager(ref.session_id)
    manager.set("finish the local goal")
    manager.stop_waiting()
    # What a refused managed admission leaves behind: the watcher owns an immediately due wait.
    assert _hand_off(manager, authority)
    if attach:
        from types import SimpleNamespace

        async def attach_viewer(*args, **kwargs):
            authority.viewer_automation = {ref.session_id: SimpleNamespace(subscriptions={ref.session_id: True})}
            return True

        with patch('gateway.wake.automatic_route_available', attach_viewer):
            await runner._goal_wakeup_fire_one(ref.session_id)
        state = goals.load_goal(ref.session_id)
        assert state is not None and state.waiting_since
        authority.viewer_automation.clear()

    await runner._goal_wakeup_fire_one(ref.session_id)
    await runner._goal_wakeup_fire_one(ref.session_id)
    rows = [r for r in list_session_admissions(authority, session_id=ref.session_id, pending_only=False)
            if r["principal_id"].startswith("automation:")]
    assert len(rows) == 1, "the local chat's handed-off continuation never ran"
    assert goals.load_goal(ref.session_id).waiting_since == 0


@pytest.mark.asyncio
async def test_local_watcher_retry_interrupted_before_start(tmp_path, monkeypatch):
    from gateway.run import _INTERRUPT_REASON_GATEWAY_RESTART
    from gateway.session_automation import restore_local_automation
    from tests.gateway.test_session_end_delegations import _local

    runner, authority, ref, _ = await _local(tmp_path, monkeypatch)
    monkeypatch.setattr(goals, '_get_session_db', lambda: authority_persistence(authority))
    sid = ref.session_id
    manager = goals.GoalManager(sid)
    manager.set('finish the local goal')
    manager.stop_waiting()
    assert _hand_off(manager, authority)
    manager = goals.GoalManager(sid)
    assert manager.state is not None
    manager.state.waiting_retry_count = 1
    manager.state.consecutive_continuation_failures = 1
    manager._save()
    await runner._goal_wakeup_fire_one(sid)
    row, _ = await authority._claim_next(ref, authority.sessions[sid])
    event = restore_local_automation(authority, ref, row)
    assert event.metadata['gateway_internal_retry_count'] == 1
    await runner._run_post_turn_hooks(
        event=event, source=event.source, is_internal=True,
        agent_result={'interrupted': True, 'api_calls': 0, 'interrupt_source': 'gateway_shutdown',
                      'interrupt_message': _INTERRUPT_REASON_GATEWAY_RESTART})
    state = goals.load_goal(sid)
    assert state is not None and state.status == 'active' and state.waiting_since and state.waiting_retry_count == 1
    assert state.consecutive_continuation_failures == 1


def _hand_off(manager, authority):
    from hermes_cli.goals_evaluation import hand_off_continuation_to_watcher
    return hand_off_continuation_to_watcher(manager, lambda: True, db=authority_persistence(authority))


@pytest.mark.asyncio
async def test_lost_receipt_on_a_reset_local_chat_runs_the_wake_once(tmp_path, monkeypatch):
    """A local chat's automation commits under its chat id, not the reset transcript's id."""
    import dataclasses
    from gateway.session_mutations import mutate_session
    from tests.gateway.test_session_end_delegations import _local

    runner, authority, ref, actor = await _local(tmp_path, monkeypatch)
    monkeypatch.setattr(goals, "_get_session_db", lambda: authority_persistence(authority))
    row = authority_persistence(authority).sessions.get(ref.session_id)
    actor = dataclasses.replace(actor, capabilities=actor.capabilities | {"session:control"})
    reset = await mutate_session(authority, actor, ref, dict(
        session_id=ref.session_id, request_id="reset", expected_revision=row.runtime_revision,
        expected_generation=row.runtime_generation, operation="reset", payload={}))
    current = reset["target_session_id"]
    assert current != ref.session_id
    live = authority.sessions[ref.session_id]
    manager = goals.GoalManager(current)
    manager.set("finish the local goal")
    manager.stop_waiting()
    original = authority.admit_automation

    async def commit_then_lose_receipt(*args, **kwargs):
        await original(*args, **kwargs)
        raise ConnectionError("acknowledgement lost after commit")

    def automation_rows():
        with raw_holder(authority_persistence(authority))._read_ctx() as conn:
            return conn.execute("SELECT target_session_id FROM session_admissions "
                                "WHERE principal_id LIKE 'automation:%'").fetchall()

    with monkeypatch.context() as lost:
        lost.setattr(authority, "admit_automation", commit_then_lose_receipt)
        await _run_hook(runner, live.source, live.route)
    assert len(automation_rows()) == 1
    assert goals.load_goal(current).waiting_since == 0, "a committed local wake was also handed to the watcher"
    await runner._goal_wakeup_fire_one(current)
    assert len(automation_rows()) == 1


@pytest.mark.asyncio
async def test_retained_spool_of_a_replaced_goal_does_not_wake_its_successor(parked, monkeypatch):
    from pathlib import Path
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file
    from hermes_constants import get_hermes_home

    runner, _adapter, _authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    wake = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    assert flush_pending_to_file({key: wake}, reason="shutdown") == 1
    spool_dir = Path(get_hermes_home()) / "pending_messages"
    real_unlink = Path.unlink

    def stuck_unlink(self, *args, **kwargs):
        if self.parent == spool_dir:
            raise PermissionError("spool is read-only")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", stuck_unlink)
    recover_pending_shutdown_flush(runner, candidates=[])
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1

    # Goal A is replaced by goal B, which has no wait of its own; A's retained spool is read again.
    successor = goals.GoalManager(sid)
    successor.set("a different goal")
    successor.stop_waiting()
    assert successor.state.created_at != manager.state.created_at
    recover_pending_shutdown_flush(runner, candidates=[])
    assert goals.load_goal(sid).waiting_since == 0, "the replaced goal's wake re-armed its successor"
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1


@pytest.mark.asyncio
async def test_authored_edit_during_refused_admission_keeps_the_continuation(parked, monkeypatch):
    """A subgoal added while admission is in flight is not a newer decision; the wake still runs."""
    runner, _adapter, authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()

    async def edit_then_refuse(*_args, **_kwargs):
        await asyncio.to_thread(lambda: goals.GoalManager(sid).add_subgoal("also cover the edge case"))
        raise AuthorityRefusal("queue_full")

    with monkeypatch.context() as refusal:
        refusal.setattr(authority, "admit_automation", edit_then_refuse)
        await _run_hook(runner, source, key)
    state = goals.load_goal(sid)
    assert "also cover the edge case" in state.subgoals
    assert state.waiting_since > 0, "an authored edit dropped the judged continuation"
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1


@pytest.mark.asyncio
async def test_merged_slot_with_a_replaced_goal_wake_transfers_the_current_wake(parked):
    from pathlib import Path
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file
    from hermes_constants import get_hermes_home

    runner, _adapter, _authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    old = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    successor = goals.GoalManager(sid)
    successor.set("a different goal")
    successor.stop_waiting()
    current = runner._synthetic_prompt_event(
        source, successor.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=successor.state,
    )
    current._hermes_absorbed_events = [old]  # the slot merged the replaced goal's wake
    before = runner.session_store.load_transcript(sid)
    assert flush_pending_to_file({key: current}, reason="shutdown") == 1

    recover_pending_shutdown_flush(runner, candidates=[])
    assert runner.session_store.load_transcript(sid) == before
    assert not list((Path(get_hermes_home()) / "pending_messages").glob("*.json"))
    assert goals.load_goal(sid).waiting_since > 0, "mixed-instance slot retained with no owner"
    await runner._goal_wakeup_fire_one(sid)
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1


@pytest.mark.asyncio
async def test_human_turn_admitted_after_the_busy_probe_preempts_the_wake(parked, monkeypatch):
    from gateway import run_goal_wait

    runner, _adapter, authority, _source, sid, _key, _manager, rows, _calls = parked
    snapshot = run_goal_wait._route_snapshot

    def human_arrives(*args, **kwargs):
        # A person's message commits after the watcher's last busy check, before the wake writes.
        if not any(r["principal_id"].startswith("messaging:") for r in rows()):
            admit_session_input(authority, epoch=authority.epoch, principal_id="messaging:42",
                                session_id=sid, request_id="human-race", payload={"text": "hi"})
        return snapshot(*args, **kwargs)

    monkeypatch.setattr(run_goal_wait, "_route_snapshot", human_arrives)
    waiting_since = goals.load_goal(sid).waiting_since
    await runner._goal_wakeup_fire_one(sid)
    assert [r["principal_id"] for r in rows()] == ["messaging:42"], "wake queued behind a live human turn"
    assert goals.load_goal(sid).waiting_since == waiting_since


@pytest.mark.asyncio
async def test_compression_during_refused_admission_hands_the_wake_to_the_child(parked, monkeypatch):
    """Compression moves the goal row to its child mid-admission; the refusal hands off there."""
    runner, _adapter, authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    child = sid + "-child"

    async def compress_then_refuse(*_args, **_kwargs):
        def rotate():
            publish_compression_child(authority, sid, child)
            goals.migrate_goal_to_session(sid, child)
            runner.session_store.advance_compression_session(key, sid, child)
        await asyncio.to_thread(rotate)
        raise AuthorityRefusal("queue_full")

    with monkeypatch.context() as refusal:
        refusal.setattr(authority, "admit_automation", compress_then_refuse)
        await _run_hook(runner, source, key)
    assert goals.load_goal(sid).status == "cleared"
    assert goals.load_goal(child).waiting_since > 0, "rotated goal left with no wait and no admission"
    await runner._goal_wakeup_fire_one(child)
    await runner._goal_wakeup_fire_one(child)
    admitted = rows()
    assert len(admitted) == 1 and admitted[0]["target_session_id"] in {sid, child}, admitted
    assert goals.load_goal(child).waiting_since == 0


@pytest.mark.asyncio
async def test_merged_slot_keeps_the_current_wakes_spent_retry(parked):
    """A replaced goal's wake at the slot head must not reset the current wake's retry budget."""
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file

    runner, _adapter, _authority, source, sid, key, manager, _rows, _calls = parked
    manager.stop_waiting()
    old = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    successor = goals.GoalManager(sid)
    successor.set("a different goal")
    successor.stop_waiting()
    current = runner._synthetic_prompt_event(
        source, successor.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=successor.state,
    )
    current.metadata["gateway_internal_retry_count"] = 1  # the current wake already spent its retry
    old._hermes_absorbed_events = [current]  # the replaced goal's ordinary wake heads the slot
    assert flush_pending_to_file({key: old}, reason="shutdown") == 1

    recover_pending_shutdown_flush(runner, candidates=[])
    state = goals.load_goal(sid)
    assert state.waiting_since > 0
    assert state.waiting_retry_count == 1, "merged slot head reset the current wake's spent retry"


@pytest.mark.asyncio
async def test_handoff_racing_an_in_progress_migration_lands_on_the_child(parked, monkeypatch):
    """A refusal handoff between the child copy and the parent archive must not strand the goal."""
    import threading

    _runner, _adapter, authority, _source, sid, _key, manager, _rows, _calls = parked
    manager.stop_waiting()
    child = sid + "-child"
    publish_compression_child(authority, sid, child)
    real_save, handoffs = goals.save_goal, []

    def save_then_hand_off(session_id, state, **kwargs):
        real_save(session_id, state, **kwargs)
        if session_id == child and not handoffs:
            worker = threading.Thread(target=lambda: handoffs.append(_hand_off(manager, authority)))
            handoffs.append(worker)
            worker.start()
            worker.join(timeout=2)  # unserialized: lands before the parent archive

    monkeypatch.setattr(goals, "save_goal", save_then_hand_off)
    await asyncio.to_thread(goals.migrate_goal_to_session, sid, child)
    handoffs[0].join(timeout=20)
    assert handoffs[1:] == [True]
    assert goals.load_goal(sid).status == "cleared"
    assert goals.load_goal(child).waiting_since > 0, "handoff wrote the parent row the migration then archived"


@pytest.mark.asyncio
async def test_merged_slot_across_a_compression_boundary_gets_one_durable_turn(parked):
    from pathlib import Path
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file
    from hermes_constants import get_hermes_home

    runner, _adapter, authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    parent_wake = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    child = sid + "-child"
    publish_compression_child(authority, sid, child)
    assert goals.migrate_goal_to_session(sid, child)
    runner.session_store.advance_compression_session(key, sid, child)
    moved = goals.GoalManager(child)
    child_wake = runner._synthetic_prompt_event(
        source, moved.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=child, goal_state=moved.state,
    )
    child_wake._hermes_absorbed_events = [parent_wake]  # same goal, stamped across the rotation
    assert flush_pending_to_file({key: child_wake}, reason="shutdown") == 1

    recover_pending_shutdown_flush(runner, candidates=[])
    assert not list((Path(get_hermes_home()) / "pending_messages").glob("*.json"))
    assert goals.load_goal(child).waiting_since > 0, "parent/child merged slot retained with no owner"
    await runner._goal_wakeup_fire_one(child)
    await runner._goal_wakeup_fire_one(child)
    assert len(rows()) == 1


@pytest.mark.asyncio
async def test_superseded_member_does_not_spend_the_surviving_wakes_retry(parked):
    import time
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file

    runner, _adapter, _authority, source, sid, key, manager, _rows, _calls = parked
    manager.stop_waiting()
    older = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    older.metadata["gateway_internal_retry_count"] = 1
    older.metadata["goal_continuation_created_at"] = time.time() - 10
    manager.state.last_turn_at = time.time() - 5  # a later evaluation superseded the older retry
    manager._save()
    newer = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state,
    )
    newer._hermes_absorbed_events = [older]
    assert flush_pending_to_file({key: newer}, reason="shutdown") == 1

    recover_pending_shutdown_flush(runner, candidates=[])
    state = goals.load_goal(sid)
    assert state.waiting_since > 0
    assert state.waiting_retry_count == 0, "a superseded member's spent retry cost the newer wake its retry"


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [False, True])
async def test_cancelled_hook_settles_the_judged_wake_once(parked, monkeypatch, commit):
    from gateway.session_runtime_workers import mutation_tasks
    from gateway import session_route_wake

    runner, _adapter, authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    entered, release = asyncio.Event(), asyncio.Event()
    admit = session_route_wake.admit_route_wake_receipt

    async def held(*args, **kwargs):
        entered.set()
        await release.wait()
        return await admit(*args, **kwargs) if commit else None

    with monkeypatch.context() as capture:
        capture.setattr(session_route_wake, "admit_route_wake_receipt", held)
        hook = asyncio.create_task(_run_hook(runner, source, key))
        await asyncio.wait_for(entered.wait(), 10)
        hook.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await hook
        await asyncio.wait_for(asyncio.gather(*mutation_tasks(authority)), 10)
    assert bool(rows()) == commit
    assert bool(goals.load_goal(sid).waiting_since) != commit
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1


@pytest.mark.asyncio
async def test_older_spool_does_not_duplicate_queued_successor(parked):
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file

    runner, _adapter, _authority, source, sid, key, manager, rows, _calls = parked
    manager.stop_waiting()
    older = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    assert flush_pending_to_file({key: older}) == 1
    await _run_hook(runner, source, key)
    assert len(rows()) == 1 and rows()[0]["status"] == "queued"
    assert goals.load_goal(sid).last_turn_at > older.metadata["goal_continuation_created_at"]
    recover_pending_shutdown_flush(runner, candidates=[])
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1
    assert not goals.load_goal(sid).waiting_since


@pytest.mark.asyncio
@pytest.mark.parametrize("late", [False, True, "terminal", "rearming", "rearmed", "judging"])
async def test_separate_retry_spool_preserves_budget_after_older_handoff(parked, late, monkeypatch):
    import time
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file, flush_overflow_to_file

    runner, _adapter, _authority, source, sid, key, manager, _rows, _calls = parked
    manager.stop_waiting()
    older = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    older.metadata["goal_continuation_created_at"] = time.time() - 10
    manager.state.last_turn_at = time.time() - 5
    manager._save()
    retry = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    retry.metadata["gateway_internal_retry_count"] = 1
    assert flush_pending_to_file({key: older}) == 1
    recover_pending_shutdown_flush(runner, candidates=[])
    assert goals.load_goal(sid).waiting_since
    if late == "judging":
        from gateway.shutdown_goal_wakes import track_goal_settlement

        def callback():
            pass

        release_registration = track_goal_settlement(callback, retry)
        manager = goals.GoalManager(sid)
        manager.stop_waiting()
        def reconnect(*args, **kwargs):
            assert flush_overflow_to_file({key: [retry]}) == 1
            recover_pending_shutdown_flush(runner, candidates=[])
            return ("continue", "still needs work", False, None, False)

        try:
            with patch("hermes_cli.goals.manager.judge_goal", side_effect=reconnect), \
                    patch("hermes_cli.goals.manager._evidence_only_read_only_status", return_value=False):
                await runner._post_turn_goal_continuation(
                    session_entry=runner.session_store.lookup_by_session_key(key), source=source,
                    final_response="partial progress")
        finally:
            release_registration()
        state = goals.load_goal(sid)
        assert state is not None
        assert len(_rows()) + int(bool(state.waiting_since)) == 1
        assert len(state.handed_off_wakes) == 2
        return
    if late in ("terminal", "rearming", "rearmed"):
        from gateway.session_results import execution_result
        from tests.waiting import async_wait_until

        entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        hooks = runner._run_post_turn_hooks
        rearm = runner._rearm_failed_goal_continuation

        async def fail(event, *args, **kwargs):
            captured = execution_result.get()
            assert captured is not None
            captured["result"] = {"failed": True, "final_response": ""}
            event._agent_turn_succeeded = False

        async def hold(**kwargs):
            entered.set()
            await release.wait()
            return await rearm(**kwargs)

        async def observe(**kwargs):
            if late == "terminal":
                entered.set()
                await release.wait()
            await hooks(**kwargs)
            if late == "rearmed":
                entered.set()
            done.set()

        if late == "rearming":
            monkeypatch.setattr(runner, "_rearm_failed_goal_continuation", hold)
        monkeypatch.setattr(runner, "_run_post_turn_hooks", observe)
        monkeypatch.setattr(runner, "_handle_message_with_agent", fail)
        monkeypatch.setattr(_authority, "_schedule", type(_authority)._schedule.__get__(_authority))
        await runner._goal_wakeup_fire_one(sid)
        try:
            await asyncio.wait_for(entered.wait(), 10)
            await async_wait_until(lambda: _rows()[0]["status"] == "terminal", timeout=10, what="terminal wake")
            assert flush_overflow_to_file({key: [retry]}) == 1
            recover_pending_shutdown_flush(runner, candidates=[])
        finally:
            release.set()
        await asyncio.wait_for(done.wait(), 10)
        state = goals.load_goal(sid)
        assert state is not None and state.status == "paused" and state.paused_reason == "synthetic turn retry exhausted"
        assert not state.waiting_since and len(_rows()) == 1 and not _adapter._pending_messages
        return
    if late:
        from gateway import session_route_wake
        admit = session_route_wake.admit_route_wake_receipt
        with patch.object(session_route_wake, "admit_route_wake_receipt", wraps=admit) as capture:
            await runner._goal_wakeup_fire_one(sid)
        event = capture.await_args.kwargs["event"]
        assert len(_rows()) == 1 and not goals.load_goal(sid).waiting_since
        assert flush_overflow_to_file({key: [retry]}) == 1
        recover_pending_shutdown_flush(runner, candidates=[])
        await runner._run_post_turn_hooks(
            agent_result={"failed": True, "final_response": ""}, source=source, is_internal=True, event=event)
        state = goals.load_goal(sid)
        assert state.status == "paused" and state.paused_reason == "synthetic turn retry exhausted"
        assert not state.waiting_since and len(_rows()) == 1 and not _adapter._pending_messages
        return
    original = _authority.admit_automation

    async def merge_before_commit(*args, **kwargs):
        assert flush_overflow_to_file({key: [retry]}) == 1
        recover_pending_shutdown_flush(runner, candidates=[])
        return await original(*args, **kwargs)

    with patch.object(_authority, "admit_automation", merge_before_commit):
        await runner._goal_wakeup_fire_one(sid)
    assert goals.load_goal(sid).waiting_retry_count == 1
    assert not _rows()
    with patch("gateway.run_goal_wait.monotonic", return_value=float("inf")):
        await runner._goal_wakeup_fire_one(sid)
    assert len(_rows()) == 1 and not goals.load_goal(sid).waiting_since


@pytest.mark.asyncio
@pytest.mark.parametrize("consume", [False, True])
async def test_recovery_wins_before_direct_admission(parked, consume):
    from gateway.run_pending_recovery import recover_pending_shutdown_flush
    from gateway.shutdown_flush import flush_pending_to_file
    from gateway import session_route_wake

    runner, _, _, source, sid, key, manager, rows, _ = parked
    manager.stop_waiting()
    older = runner._synthetic_prompt_event(
        source, manager.next_continuation_prompt(), reply_expected=False,
        goal_continuation=True, goal_session_id=sid, goal_state=manager.state)
    assert flush_pending_to_file({key: older}) == 1
    admit = session_route_wake.admit_route_wake_receipt

    async def recover_first(*args, **kwargs):
        if args[4] == "goal-continuation":
            recover_pending_shutdown_flush(runner, candidates=[])
            assert goals.load_goal(sid).waiting_since
            if consume:
                await runner._goal_wakeup_fire_one(sid)
        return await admit(*args, **kwargs)

    with patch.object(session_route_wake, "admit_route_wake_receipt", recover_first):
        await _run_hook(runner, source, key)
    await runner._goal_wakeup_fire_one(sid)
    assert len(rows()) == 1 and not goals.load_goal(sid).waiting_since


@pytest.mark.asyncio
async def test_exhausted_retry_cannot_pause_replacement(parked):
    from tests.gateway.test_goal_wait_durable_admission import captured_event

    runner, _, _, source, sid, _, manager, _, _ = parked
    manager.stop_waiting()
    event = captured_event(runner, source, sid, manager)
    event.metadata["gateway_internal_retry_count"] = 1
    successor = goals.GoalManager(sid).set("replacement")
    await runner._run_post_turn_hooks(
        agent_result={"final_response": "", "failed": True}, source=source, is_internal=True, event=event)
    state = goals.load_goal(sid)
    assert state.created_at == successor.created_at and state.status == "active"


@pytest.mark.asyncio
async def test_unmanaged_judge_after_drain_hands_off_without_blocking_slot(parked, monkeypatch):
    runner, adapter, _, source, sid, key, manager, _, _ = parked
    manager.stop_waiting()
    for attr in ("session_authority", "session_authorities"):
        monkeypatch.delattr(runner, attr, raising=False)
    assert key not in adapter._session_tasks
    await _run_hook(runner, source, key)
    assert key not in adapter._pending_messages and goals.load_goal(sid).waiting_since
