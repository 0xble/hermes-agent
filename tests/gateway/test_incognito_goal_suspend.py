"""A goal is suspended while its topic is private and resumes untouched after /incognito off.

While private the judge would send the private reply to the auxiliary goal_judge provider, and
state.db withholds every goal write, so judging, reviving and waking a goal are all skipped.
"""
import asyncio
import json
import logging
import secrets
from unittest.mock import AsyncMock

import pytest

from gateway.incognito import event_scope
from hermes_cli.goals import GoalManager
from tests.gateway import test_incognito_turn_e2e as e2e

harness = e2e.harness
private_route = e2e.private_route


@pytest.fixture
def goal_topic(private_route, monkeypatch):
    runner, _store, entry, _config, event, db = private_route
    e2e.started(runner, db)
    provider = e2e._ProviderBoundary()
    monkeypatch.setattr("agent.process_bootstrap.OpenAI", provider)
    judged = []

    def judge(call_llm, system_prompt, user_prompt, timeout):
        judged.append(user_prompt)
        return '{"verdict": "continue", "reason": "more work remains"}'

    monkeypatch.setattr("hermes_cli.goals.manager._call_goal_judge_llm", judge)
    GoalManager(session_id=entry.session_id).set("Finish the report")

    async def turn(text, message_id):
        state = runner._session_state(entry.session_key)
        state.persistent.run_generation += 1
        incoming = event(text)
        incoming.message_id = message_id
        with event_scope(runner, incoming):
            reply = await runner._handle_message_with_agent(
                incoming, incoming.source, entry.session_key, state.persistent.run_generation)
            await runner._run_post_turn_hooks(agent_result=reply, source=incoming.source, is_internal=False,
                                              event=incoming)
        return reply

    return runner, entry, event, provider, judged, turn


def goal_row(sid):
    return json.loads(GoalManager(session_id=sid).state.to_json())


@pytest.mark.asyncio
async def test_private_turns_skip_the_judge_and_leave_the_goal_untouched(goal_topic, caplog):
    runner, entry, event, provider, judged, turn = goal_topic
    sid = entry.session_id
    before = goal_row(sid)
    assert "private-model" in await e2e.incognito(runner, event, "/incognito on")
    canary = "canary-" + secrets.token_hex(12)
    caplog.set_level(logging.INFO)
    provider.replies = [f"OK {canary}"]
    assert await turn(f"{canary}: reply with just OK", "private-1") == f"OK {canary}"
    assert judged == [], "the goal judge saw a private reply"
    assert not [r for r in caplog.records if r.name == "hermes_cli.goals" and r.levelno >= logging.WARNING]
    assert goal_row(sid) == before

    assert "OFF" in await e2e.incognito(runner, event, "/incognito off")
    provider.replies = ["Public progress"]
    assert await turn("Public follow-up", "public-1") == "Public progress"
    assert len(judged) == 1 and "Public progress" in judged[0] and canary not in judged[0]
    assert goal_row(sid)["last_reason"] == "more work remains"


@pytest.mark.asyncio
async def test_blocked_goal_is_revived_only_by_a_public_user_turn(goal_topic, caplog):
    runner, entry, event, provider, _judged, turn = goal_topic
    sid = entry.session_id

    def block(state):
        state.status, state.last_verdict = "paused", "blocked"
        state.paused_reason = "judge blocked: needs the user's numbers"

    GoalManager(session_id=sid)._mutate_current(block)
    assert "private-model" in await e2e.incognito(runner, event, "/incognito on")
    provider.replies = ["Private answer"]
    caplog.set_level(logging.INFO)
    await turn("Here are private numbers", "private-2")
    assert goal_row(sid)["status"] == "paused"
    # Not attempted, rather than attempted and withheld by state.db.
    assert not [r for r in caplog.records if r.name == "hermes_cli.goals" and r.levelno >= logging.WARNING]

    assert "OFF" in await e2e.incognito(runner, event, "/incognito off")
    provider.replies = ["Public answer"] * 2
    await turn("Here are the numbers", "public-2")
    assert goal_row(sid)["status"] == "active"


@pytest.mark.asyncio
async def test_parked_goal_is_not_woken_into_a_private_topic(goal_topic, monkeypatch):
    runner, entry, event, _provider, _judged, _turn = goal_topic
    adapter = next(iter(runner.adapters.values()))
    adapter._message_handler = AsyncMock()
    checked = []
    monkeypatch.setattr(GoalManager, "lifted_barrier_prompt", lambda self: checked.append(self.session_id))
    assert "private-model" in await e2e.incognito(runner, event, "/incognito on")
    await runner._goal_wakeup_fire_one(entry.session_id)
    assert checked == []
    assert "OFF" in await e2e.incognito(runner, event, "/incognito off")
    await runner._goal_wakeup_fire_one(entry.session_id)
    assert checked == [entry.session_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["barrier", "route", "admission"])
async def test_goal_wakeup_defers_if_incognito_begins_during_scan(harness, monkeypatch, boundary):
    from tests.gateway import test_goal_parked_idle_wake as parked
    from gateway.incognito import transition_pending, transition_scope
    from hermes_cli import goals

    runner, store, entry, _config, event, _db = harness
    adapter = parked._Adapter()
    runner.__dict__.update(parked._real_runner(adapter, store, entry).__dict__)
    manager = goals.GoalManager(entry.session_id)
    manager.set("Finish the report")
    manager.wait_for_seconds(1, reason="wait for a result")
    monkeypatch.setattr(goals.GoalManager, "lifted_barrier_prompt", lambda self: "Continue the report")
    before = goal_row(entry.session_id)
    execute = runner._run_in_executor_with_context
    triggered = []

    async def enable():
        assert "ON" in await runner._handle_incognito_command(event("/incognito on"))
        triggered.append(True)

    async def executor(fn, *args):
        result = await execute(fn, *args)
        if boundary == "barrier" and fn.__name__ == "_check":
            await enable()
        return result

    async def route(_runner, _source, *, idle_backoff=False):
        assert idle_backoff
        if boundary == "route":
            await enable()
        return True

    monkeypatch.setattr(runner, "_run_in_executor_with_context", executor)
    monkeypatch.setattr("gateway.wake.automatic_route_available", route)
    if boundary == "admission":
        # A transition that has not published its private flag must fence admission too.
        with transition_scope(entry.session_key):
            assert transition_pending(entry.session_key)
            await runner._goal_wakeup_fire_one(entry.session_id)
    else:
        await runner._goal_wakeup_fire_one(entry.session_id)
        assert triggered == [True]
    assert adapter.handled == [], "goal continuation admitted after the privacy boundary"
    assert goal_row(entry.session_id) == before


@pytest.mark.asyncio
async def test_goal_admission_serializes_with_incognito_switch(harness, monkeypatch):
    from tests.gateway import test_goal_parked_idle_wake as parked
    from hermes_cli import goals

    runner, store, entry, _config, event, _db = harness
    adapter = parked._Adapter()
    runner.__dict__.update(parked._real_runner(adapter, store, entry).__dict__)
    manager = goals.GoalManager(entry.session_id)
    manager.set("Finish the report")
    manager.wait_for_seconds(1, reason="wait for a result")
    monkeypatch.setattr(goals.GoalManager, "lifted_barrier_prompt", lambda self: "Continue the report")
    clearing, release, switching = asyncio.Event(), asyncio.Event(), asyncio.Event()
    dispatched_private = []
    clear = runner._clear_stale_resume_pending

    async def held_clear(*args):
        clearing.set()
        await release.wait()
        return await clear(*args)

    async def accept(incoming):
        # Inline slash-command dispatch takes this lock itself. Admission must not own it.
        async with runner._session_model_override_lock(entry.session_key):
            dispatched_private.append(entry.incognito)
            incoming._gateway_accepted = True

    async def toggle():
        switching.set()
        return await runner._handle_incognito_command(event("/incognito on"))

    monkeypatch.setattr(runner, "_clear_stale_resume_pending", held_clear)
    adapter.handle_message = accept
    wake = asyncio.create_task(runner._goal_wakeup_fire_one(entry.session_id))
    await asyncio.wait_for(clearing.wait(), 2)
    switch = asyncio.create_task(toggle())
    try:
        await asyncio.wait_for(switching.wait(), 2)
        reply = await asyncio.wait_for(asyncio.shield(switch), 2)
        assert "not changed" in reply and not entry.incognito
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(wake, switch), 2)
    assert dispatched_private == [False]
    assert "ON" in await toggle()


def test_admission_fence_outlives_expiry_claim_and_early_release(monkeypatch):
    from gateway.replay_scheduler import BackgroundTurnGate

    clock = [0.0]
    claimed = [False]
    monkeypatch.setattr("gateway.replay_scheduler.time.monotonic", lambda: clock[0])
    gate = BackgroundTurnGate(1, set, claimed_since=lambda *_: claimed[0], reservation_s=30)
    token = gate.try_reserve("topic")
    with gate.admitting(token):
        clock[0] = 60
        claimed[0] = True
        gate.release(token)  # adapter refusal must not expose the caller's remaining cleanup
        assert gate.admission_pending("topic")
        assert gate.load() == 1
        assert gate.try_reserve("other") is None
    assert not gate.admission_pending("topic")
    assert gate.load() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["marker", "admission", "stamp"])
async def test_cancelled_goal_admission_keeps_fence_until_physical_settlement(harness, monkeypatch, boundary):
    import threading
    from types import SimpleNamespace

    from gateway.session_runtime_workers import tracked_write
    from tests.gateway import test_goal_parked_idle_wake as parked
    from hermes_cli import goals

    runner, store, entry, _config, event, _db = harness
    adapter = parked._Adapter()
    runner.__dict__.update(parked._real_runner(adapter, store, entry).__dict__)
    manager = goals.GoalManager(entry.session_id)
    manager.set("Finish the report")
    manager.wait_for_seconds(1)
    monkeypatch.setattr(goals.GoalManager, "lifted_barrier_prompt", lambda self: "Continue the report")
    loop = asyncio.get_running_loop()
    started, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    written_private = []

    def blocked_write(operation=lambda: True):
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(10), "test did not release the physical writer"
            written_private.append(entry.incognito)
            return operation()
        finally:
            loop.call_soon_threadsafe(finished.set)

    async def executor(fn, *args):
        return await asyncio.to_thread(fn, *args)

    monkeypatch.setattr(runner, "_run_in_executor_with_context", executor)
    if boundary == "marker":
        async def clear(*_args):
            return await executor(blocked_write)
        monkeypatch.setattr(runner, "_clear_stale_resume_pending", clear)
    elif boundary == "admission":
        async def accept(incoming):
            await tracked_write(SimpleNamespace(), blocked_write,
                                then=lambda _result: setattr(incoming, "_gateway_accepted", True))
        monkeypatch.setattr(adapter, "handle_message", accept)
    else:
        stamp = goals.GoalManager.mark_automatic_continuation_dispatched
        def held_stamp(self, **kwargs):
            return blocked_write(lambda: stamp(self, **kwargs))
        monkeypatch.setattr(goals.GoalManager, "mark_automatic_continuation_dispatched", held_stamp)

    wake = asyncio.create_task(runner._goal_wakeup_fire_one(entry.session_id))
    try:
        await asyncio.wait_for(started.wait(), 2)
        wake.cancel()
        # Deliver cancellation before the switch, without relying on a wall-clock delay.
        delivered = asyncio.Event()
        loop.call_soon(delivered.set)
        await asyncio.wait_for(delivered.wait(), 2)
        reply = await runner._handle_incognito_command(event("/incognito on"))
        assert "not changed" in reply and not entry.incognito
        assert runner._background_admission_pending(entry.session_key)
    finally:
        release.set()
        outcome = await asyncio.wait_for(asyncio.gather(wake, return_exceptions=True), 2)
        await asyncio.wait_for(finished.wait(), 2)
    assert isinstance(outcome[0], asyncio.CancelledError)
    assert written_private == [False]
    # A cancelled observer returns before its shielded writer settles (durable admission
    # contract); the fence is released by that settlement, not by the observer.
    from tests.waiting import async_wait_until
    await async_wait_until(lambda: not runner._background_admission_pending(entry.session_key),
                           timeout=2, what="admission fence release after physical settlement")
    assert "ON" in await runner._handle_incognito_command(event("/incognito on"))


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["adapter", "authority", "queued"])
async def test_incognito_waits_for_admitted_wake_execution_owner(harness, monkeypatch, owner):
    from types import SimpleNamespace
    from gateway.session_events import SessionEvents
    from tests.gateway import test_goal_parked_idle_wake as parked

    runner, _store, entry, _config, event, _db = harness
    adapter = parked._Adapter()
    monkeypatch.setattr(runner, "_intake_adapter_for", lambda _source: adapter)
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    if owner == "adapter":
        adapter._active_sessions[entry.session_key] = asyncio.Event()
        monkeypatch.setattr(adapter, "_session_tasks", {entry.session_key: task}, raising=False)
    else:
        runner.session_authority = SimpleNamespace(profile_id="test", sessions={entry.session_id: SimpleNamespace(
            route=entry.session_key, task=task if owner == "authority" else None, superseded=False,
            event_stream=SessionEvents())},
            _pending_rows=lambda _ref: [] if release.is_set() or owner != "queued" else [{"status": "queued"}])
    try:
        reply = await runner._handle_incognito_command(event("/incognito on"))
        assert "not changed" in reply and not entry.incognito
    finally:
        release.set()
        await task
    adapter._active_sessions.clear()
    assert "ON" in await runner._handle_incognito_command(event("/incognito on"))


@pytest.mark.asyncio
async def test_incognito_allows_its_own_idle_adapter_guard(harness, monkeypatch):
    from tests.gateway import test_goal_parked_idle_wake as parked

    runner, _store, entry, _config, event, _db = harness
    adapter = parked._Adapter()
    monkeypatch.setattr(runner, "_intake_adapter_for", lambda _source: adapter)
    adapter._active_sessions[entry.session_key] = asyncio.Event()
    monkeypatch.setattr(adapter, "_session_tasks", {entry.session_key: asyncio.current_task()}, raising=False)
    assert "ON" in await runner._handle_incognito_command(event("/incognito on"))
