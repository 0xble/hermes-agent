"""Retirement decisions stay quiet, recoverable, and visible in the final note."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.telegram_retire import load
from gateway import telegram_retire as retire
from gateway.telegram_retire_prepare import closing_note, queue_preparation
from gateway.telegram_topic_sessions import TopicRequestError
from gateway.wake import WakeNotAccepted
from persistence_assembly import open_persistence, profile_scope


@pytest.fixture
def runtime(tmp_path):
    db = open_persistence(profile_scope(home=tmp_path))
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="101", thread_id="17", chat_type="dm",
                           message_id="original")
    state = {"generation": "gen", "phase": "pending", "session_id": "old", "session_key": "old-key"}
    async def accept(event):
        event._gateway_accepted = True
    adapter = SimpleNamespace(handle_message=AsyncMock(side_effect=accept), send=AsyncMock())
    runner = SimpleNamespace(persistence=db, _session_db=db, _delivery_adapter_for=lambda _: adapter)
    yield SimpleNamespace(db=db, runner=runner, source=source, state=state, adapter=adapter)
    db.close()


@pytest.mark.asyncio
async def test_preparation_is_silent_pinned_deduplicated_and_readmitted_after_restart(runtime):
    r = runtime
    items = [{"id": "cron:watch", "kind": "cron", "title": "Watch Service"}]
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    event = r.adapter.handle_message.await_args.args[0]
    assert event.internal and event.reply_expected is False
    assert event.source.message_id is None
    assert event.metadata == {"gateway_session_id": "old", "gateway_session_key": "old-key",
                              "gateway_session_strict": True, "retirement_generation": "gen"}
    assert "cron:watch" in event.text
    assert "Do not give them owners" in event.text
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    assert r.adapter.handle_message.await_count == 1
    recovered = await load(r.runner, r.source)
    assert recovered["phase"] == "waiting"
    del r.runner._telegram_retire_preparations
    assert not await queue_preparation(r.runner, r.source, recovered, items)
    assert r.adapter.handle_message.await_count == 2
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,field,value", [
    ("item", "id", "other"),
    ("item", "kind", "task"),
    ("item", "title", "Another Service"),
    ("item", "blocked_owner", "Service Operations"),
    ("item", "blocked_reason", "Destination is retiring"),
    ("state", "reason", "Its lasting subject moved"),
    ("state", "target", "Service Operations"),
    ("state", "context", "Continue the service watch"),
    ("state", "owners", {"cron:watch": "Service Operations"}),
    ("busy", "busy", "Active claim still running"),
])
async def test_preparation_rearms_for_changed_decisions_not_inventory_order(runtime, scope, field, value):
    r = runtime
    items = [{"id": "cron:watch", "kind": "cron", "title": "Watch Service"},
             {"id": "task:service", "kind": "task", "title": "Operate Service"}]
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    assert not await queue_preparation(r.runner, r.source, r.state, list(reversed(items)))
    assert r.adapter.handle_message.await_count == 1
    busy = ""
    if scope == "item":
        items[0][field] = value
    elif scope == "state":
        r.state[field] = value
    else:
        busy = value
    assert not await queue_preparation(r.runner, r.source, r.state, items, busy=busy)
    assert r.adapter.handle_message.await_count == 2
    assert not await queue_preparation(r.runner, r.source, r.state, items, busy=busy)
    assert r.adapter.handle_message.await_count == 2
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_preparation_passes_real_strict_session_admission(runtime):
    from gateway.run_turn import GatewayTurnMixin

    class StrictRunner(SimpleNamespace):
        _strict_session_pin_holds = GatewayTurnMixin._strict_session_pin_holds

    r = runtime
    store = SimpleNamespace(lookup_by_session_key=AsyncMock(return_value=SimpleNamespace(session_id="old")))
    runner = StrictRunner(**vars(r.runner), async_session_store=store)
    r.adapter.gateway_runner = runner
    assert not await queue_preparation(runner, r.source, r.state, [])
    store.lookup_by_session_key.assert_awaited_once_with("old-key")
    assert r.adapter.handle_message.await_count == 1


@pytest.mark.asyncio
async def test_refused_preparation_can_retry_without_consuming_the_wake(runtime):
    r = runtime
    r.adapter.handle_message.side_effect = None
    with pytest.raises(WakeNotAccepted):
        await queue_preparation(r.runner, r.source, r.state, [])
    assert r.runner._telegram_retire_preparations == {}
    async def accept(event):
        event._gateway_accepted = True
    r.adapter.handle_message.side_effect = accept
    assert not await queue_preparation(r.runner, r.source, r.state, [])
    assert r.adapter.handle_message.await_count == 2
    r.adapter.send.assert_not_awaited()


def test_closing_note_records_choice_reason_and_continuing_destinations():
    note = closing_note({"target": "Service Operations", "reason": "It owns the continuing service."})
    assert note == ("Merged into Service Operations: It owns the continuing service. "
                    "Its session and transcript are preserved.")
    note = closing_note({"reason": "The purchase is complete.", "handoffs": {
        "cron:a": {"moved": True, "destination": {"title": "Delivery Tracking"}},
        "cron:b": {"moved": True, "destination": {"title": "Delivery Tracking"}},
        "task:t1": {"moved": False, "destination": {"title": "Unconfirmed"}}}})
    assert note == ("Retired: The purchase is complete. Open work continues in Delivery Tracking. "
                    "Its session and transcript are preserved.")


def bind_caller(runtime):
    runtime.runner._session_key_for_source = lambda _: "old-key"
    runtime.runner.session_store = SimpleNamespace(peek_session_id=lambda _: "old")


@pytest.mark.asyncio
async def test_decision_preserves_handoffs_clears_merge_and_cannot_rearm_after_cancellation(runtime):
    r = runtime
    bind_caller(r)
    r.state.update(target="Service Operations", handoffs={"task:a": {"receipt_id": "proof", "moved": True}})
    await retire.save(r.runner, r.source, r.state)
    result = await retire.request(r.runner, r.source, target="", owners={"cron:watch": "Monitoring"},
        reason="The purchase is complete.", generation="gen")
    decided = await load(r.runner, r.source)
    assert decided is not None
    assert decided["target"] == "" and decided["owners"] == {"cron:watch": "Monitoring"}
    assert decided["handoffs"] == r.state["handoffs"] and decided["handoff_generation"] == "gen"
    assert decided["generation"] == result["generation"] != "gen"
    again = await retire.request(r.runner, r.source, generation=decided["generation"])
    assert again["generation"] == decided["generation"]
    await retire.request(r.runner, r.source, cancel=True)
    cancelled = await load(r.runner, r.source)
    with pytest.raises(TopicRequestError, match="superseded"):
        await retire.request(r.runner, r.source, reason="Stale preparation.", generation=decided["generation"])
    assert await load(r.runner, r.source) == cancelled
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_between_preparation_read_and_save_is_fenced(runtime, monkeypatch):
    r = runtime
    bind_caller(r)
    await retire.save(r.runner, r.source, r.state)
    original = retire.load
    read, resume = asyncio.Event(), asyncio.Event()
    pause_first = True
    async def delayed_load(*args):
        nonlocal pause_first
        current = await original(*args)
        if pause_first:
            pause_first = False
            read.set()
            await resume.wait()
        return current
    monkeypatch.setattr(retire, "load", delayed_load)
    preparing = asyncio.create_task(retire.request(r.runner, r.source, reason="Finished.", generation="gen"))
    await read.wait()
    await retire.request(r.runner, r.source, cancel=True)
    cancelled = await original(r.runner, r.source)
    resume.set()
    with pytest.raises(TopicRequestError, match="superseded"):
        await preparing
    assert await original(r.runner, r.source) == cancelled
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("target,context,missing", [
    ("Service Operations", "", "context"), ("Missing Owner", "Useful context.", "destination"),
])
async def test_incomplete_merge_returns_to_quiet_preparation(runtime, monkeypatch, target, context, missing):
    from gateway import telegram_retire_work as work
    r = runtime
    r.state.update(target=target, context=context, reason="Same subject.", handoffs={})
    monkeypatch.setattr(work, "inventory", AsyncMock(return_value=[]))
    resolve = AsyncMock(side_effect=ValueError("Owner is unavailable"))
    monkeypatch.setattr(work, "destination", resolve)
    assert not await work.prepare(r.runner, r.source, r.state)
    event = r.adapter.handle_message.await_args.args[0]
    assert event.internal and event.metadata["retirement_generation"] == "gen"
    if missing == "context":
        resolve.assert_not_awaited()
    else:
        assert "Owner is unavailable" in event.text
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_wake_dropped_by_the_session_cap_is_readmitted_when_stale(runtime, monkeypatch):
    """Burst: admission was acknowledged, then max_concurrent_sessions dropped the turn. Dedupe must expire."""
    r = runtime
    clock = [1000.0]
    monkeypatch.setattr("gateway.telegram_retire_prepare.time.time", lambda: clock[0])
    items = [{"id": "cron:watch", "kind": "cron", "title": "Watch Service"}]
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    clock[0] += 60
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    assert r.adapter.handle_message.await_count == 1
    clock[0] += 300
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    assert r.adapter.handle_message.await_count == 2


@pytest.mark.asyncio
async def test_cap_refused_preparation_leaves_no_dedupe_and_sends_nothing(runtime, monkeypatch, tmp_path):
    """Second opinion test 1. A real _handle_message cap refusal of the preparation wake must not post the
    limit text or keep the fingerprint. The next advance() with a free slot admits exactly once."""
    from tests.gateway.test_duplicate_user_message import _bootstrap
    r = runtime
    gw = _bootstrap(monkeypatch, tmp_path)
    # One runner in production: share retire state and the dedupe maps with the gateway double.
    monkeypatch.setattr(type(gw), "persistence", property(lambda _: r.runner.persistence))
    r.runner._telegram_retire_preparations = gw._telegram_retire_preparations = {}
    r.runner._telegram_retire_prepared_at = gw._telegram_retire_prepared_at = {}
    gw._claim_active_session_slot = lambda _key, _source: (None, "Hermes is at the active session limit (4/4).")
    replies = []

    async def handle(event):
        # The adapter accepts before the turn task runs, as _start_session_processing does.
        event._gateway_accepted = True
        replies.append(await gw._handle_message(event))
    r.adapter.handle_message.side_effect = handle
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(retire, 'time', SimpleNamespace(time=lambda: clock.now))
    scheduled = []
    monkeypatch.setattr(retire, '_schedule_retry', lambda _runner, _source, delay: scheduled.append(delay))
    items = [{"id": "cron:watch", "kind": "cron", "title": "Watch Service"}]
    # The adapter ACK survives; a later execution refusal owns its own retry clock.
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    assert replies == [None]  # no limit text returned for the adapter to send
    r.adapter.send.assert_not_awaited()
    key = (r.state["session_id"], r.state["generation"])
    assert key not in r.runner._telegram_retire_preparations
    saved = await load(r.runner, r.source)
    assert saved is not None and saved["phase"] == "waiting"
    assert saved["transient_retries"] == 1 and saved["preparation_retry_at"] == 1030.0
    assert scheduled == [30.0]
    # Slot free again at the deadline: the same decision is admitted once, then deduplicated.
    async def accept(event):
        event._gateway_accepted = True
    r.adapter.handle_message.side_effect = accept
    clock.now = saved["preparation_retry_at"]
    assert not await queue_preparation(r.runner, r.source, saved, items)
    assert not await queue_preparation(r.runner, r.source, saved, items)
    assert r.adapter.handle_message.await_count == 2
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_cap_refusal_racing_admission_still_clears_the_dedupe(runtime):
    """Second opinion test 2: the turn task is refused after admission returns, not inside it."""
    from gateway.telegram_retire_prepare import forget_refused_preparation
    r = runtime
    admitted = []

    async def accept_later(event):
        event._gateway_accepted = True
        admitted.append(event)
    r.adapter.handle_message.side_effect = accept_later
    items = [{"id": "cron:watch", "kind": "cron", "title": "Watch Service"}]
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    forget_refused_preparation(r.runner, admitted[0])  # the background turn hit the cap
    assert not await queue_preparation(r.runner, r.source, r.state, items)
    assert r.adapter.handle_message.await_count == 2


@pytest.mark.asyncio
async def test_spawned_cap_refusal_backs_off_before_adapter_finalizer_reenters(runtime, monkeypatch, tmp_path):
    from tests.gateway.test_busy_wake_admission import WakeAdapter
    from tests.gateway.test_duplicate_user_message import _bootstrap
    from tests.gateway.test_max_concurrent_sessions import _occupy_session

    r = runtime
    runner = _bootstrap(monkeypatch, tmp_path)
    monkeypatch.setattr(type(runner), "persistence", property(lambda _: r.runner.persistence))
    runner.config.max_concurrent_sessions = 1
    _occupy_session(runner)
    class RetirementAdapter(WakeAdapter):
        _bot = SimpleNamespace(delete_forum_topic=AsyncMock(),
                               get_me=AsyncMock(return_value=SimpleNamespace(username="HermesBot")))

    adapter = RetirementAdapter()
    adapter.gateway_runner = runner
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._wire_adapter_handlers(adapter)
    monkeypatch.setattr(runner, '_delivery_adapter_for', lambda _: adapter)
    monkeypatch.setattr(runner.session_store, 'peek_session_id', lambda _: 'old')
    monkeypatch.setattr(runner.session_store, 'lookup_by_session_key', lambda _: SimpleNamespace(session_id='old'))
    key = runner._session_key_for_source(r.source)
    monkeypatch.setattr(retire, '_has_telegram_cli', lambda: True)
    lookup = AsyncMock(return_value=[{"id": int(r.source.thread_id)}])
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup)
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(retire, 'time', SimpleNamespace(time=lambda: clock.now))
    delays = []
    monkeypatch.setattr(retire, '_schedule_retry', lambda runner, source, delay: delays.append(delay))
    await retire.request(runner, r.source)

    try:
        for attempt in range(retire._TRANSIENT_RETRY_LIMIT + 1):
            await retire.advance(runner, r.source)
            spawned = adapter._session_tasks[key]
            await spawned  # Includes the real adapter finalizer and its call to advance().
            state = await retire.load(runner, r.source)
            assert key not in adapter._session_tasks
            assert state is not None
            if attempt == retire._TRANSIENT_RETRY_LIMIT:
                assert state['phase'] == 'failed'
                break
            assert state['phase'] == 'waiting'
            assert state['transient_retries'] == attempt + 1
            assert not adapter.sent
            clock.now += 29
            await retire.advance(runner, r.source)
            assert key not in adapter._session_tasks
            clock.now += 1
        assert delays == [30] * retire._TRANSIENT_RETRY_LIMIT
        clock.now += 3600  # Exhaustion must not rearm the wake through the general failure retry.
        await retire.advance(runner, r.source)
        await retire.advance(runner, r.source)
        assert key not in adapter._session_tasks
        assert len(adapter.sent) == 1 and 'Topic retirement failed' in adapter.sent[0]
        final = await retire.load(runner, r.source)
        assert final is not None and final['phase'] == 'failed'
        adapter._bot.delete_forum_topic.assert_not_awaited()
    finally:
        await adapter.cancel_session_processing(key)
