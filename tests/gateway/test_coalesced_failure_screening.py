"""Owner screening guidance follows a coalesced batch, not its carrier (#7801).

A batch is delivered on one member's event. When that carrier succeeded and a sibling failed, the
owner still needs the screening note that lets it recover the failure or stay silent.
"""
import asyncio
import queue
from types import SimpleNamespace

import pytest

from tests.gateway import test_completion_delivery as delivery
from tests.gateway.test_completion_delivery import (
    AdmittingHandler, _completion_event, _distinct_async_event, _runner, _stop_after_sleeps,
)

isolated_registry = delivery.isolated_registry  # autouse: durable state stays in tmp


@pytest.mark.parametrize("order", [("ok", "failed"), ("failed", "ok"), ("ok", "ok")])
def test_coalesced_process_batch_screening_note_follows_any_failed_member(order):
    """A successful carrier still hands a failed sibling to the owner with the screening note."""
    from gateway.run_notifications_completion import OWNER_SCREEN_NOTE

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)

    async def _hold(_evt, *, session_busy=False):
        return 0.0

    runner._completion_hold_seconds = _hold
    events = []
    for index, name in enumerate(order):
        event = _completion_event(started_at=float(index + 1), session_id=f"proc_{name}_{index}")
        event["exit_code"] = 1 if name == "failed" else 0
        events.append(event)

    async def _exercise():
        runner._ensure_completion_batch_state()
        tasks = []
        for event in events:
            tasks.append(asyncio.create_task(runner._enqueue_process_completion_notification("x", event)))
            while sum(map(len, runner._completion_notification_batches.values())) < len(tasks):
                await asyncio.sleep(0)
        return await asyncio.gather(*tasks)

    assert asyncio.run(_exercise()) == [True, True]
    adapter.handle_message.assert_awaited_once()
    text = adapter.handle_message.await_args.args[0].text
    assert text.count(OWNER_SCREEN_NOTE) == int("failed" in order)
    assert "_batch_failure" not in str(events)  # producer events are never mutated


@pytest.mark.parametrize("failed_index", [0, 1, None])
def test_coalesced_delegation_group_screening_note_follows_any_failed_member(
    monkeypatch, isolated_registry, failed_index,
):
    from gateway.run_notifications_completion import OWNER_SCREEN_NOTE

    isolated = queue.Queue()
    monkeypatch.setattr(isolated_registry, "completion_queue", isolated)
    events = [_distinct_async_event(f"deleg_screen_{i}") for i in range(2)]
    from agent.subagents import background as async_delegation
    if failed_index is not None:
        events[failed_index].update(status="error", summary=None, error="synthetic failure")
    for event in events:
        async_delegation._persist_dispatch({
            "delegation_id": event["delegation_id"], "session_key": event["session_key"],
            "origin_ui_session_id": "", "parent_session_id": None, "dispatched_at": event["dispatched_at"]})
        async_delegation._persist_completion(event, {
            key: event[key] for key in ("status", "summary", "error") if key in event})
        isolated.put(dict(event))

    adapter = SimpleNamespace(handle_message=AdmittingHandler())
    runner = _runner(adapter)
    _stop_after_sleeps(monkeypatch, runner, count=2)
    asyncio.run(runner._async_delegation_watcher(interval=0))

    adapter.handle_message.assert_awaited_once()
    text = adapter.handle_message.await_args.args[0].text
    assert "2 background subagent delegations" in text
    assert text.count(OWNER_SCREEN_NOTE) == int(failed_index is not None)


@pytest.mark.parametrize("statuses,screened", [
    (("waiting_to_resume", "completed"), False),
    (("waiting_to_resume", "error"), True),
])
def test_delegated_child_waiting_on_automatic_resume_is_not_screened_as_failed(statuses, screened):
    """A mixed unit's promised child reads waiting_to_resume (tools/async_delegation.completion_event):
    Hermes resumes it itself, so it alone never tells the owner to screen a failure."""
    from gateway.run_notifications_completion import OWNER_SCREEN_NOTE
    from tests.gateway.test_owner_screened_background_failures import _wake
    evt = {**_distinct_async_event("deleg_waiting"), "is_batch": True,
           "results": [{"task_index": i, "status": s} for i, s in enumerate(statuses)]}
    runner = _runner(SimpleNamespace(handle_message=AdmittingHandler()))
    assert runner._completion_screened_as_failure(evt) is screened
    harness = SimpleNamespace(runner=runner, event=SimpleNamespace(
        source=SimpleNamespace(platform=SimpleNamespace(value="telegram"))))
    assert _wake(harness, "[SYSTEM: delegated batch done]", evt).text.count(OWNER_SCREEN_NOTE) == int(screened)
