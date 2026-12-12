"""Retirement never uses callback timing as deletion authority."""
import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, SendResult
from gateway.session import SessionSource
from gateway import telegram_retire as retire
from persistence_assembly import open_persistence, profile_scope


class _MetaCursor:
    """The open state-meta write a retirement transaction reads and writes its keys through."""

    def __init__(self, meta):
        self._meta = meta

    def execute(self, sql, params=()):
        assert sql == "SELECT epoch FROM runtime_epoch WHERE singleton = 1", sql
        value = None
        return SimpleNamespace(fetchone=lambda: None if value is None else (value,))

    def get(self, key):
        return self._meta.get(key)

    def set(self, key, value):
        self._meta[key] = value

    def delete(self, key):
        self._meta.pop(key, None)


def _persistence(meta):
    """A storage interface handle whose async state_meta is ``meta`` and whose routing holds one ``monitor``
    owner on the retiring thread."""
    async def transaction(fn):
        return fn(_MetaCursor(meta))

    owner = SimpleNamespace(owner_key="monitor", topic_name="Monitor", status="active", thread_id="42",
                            canonical_owner_key=None)
    state_meta = SimpleNamespace(
        get=AsyncMock(side_effect=lambda key: meta.get(key)),
        set=AsyncMock(side_effect=lambda key, value: meta.__setitem__(key, value)),
        list_prefix=AsyncMock(side_effect=lambda prefix: tuple(
            SimpleNamespace(key=key, value=value) for key, value in meta.items() if key.startswith(prefix))),
        transaction=transaction)
    routing = SimpleNamespace(
        get_topic_owner=AsyncMock(return_value=owner), get_topic_owner_for_thread=AsyncMock(return_value=owner),
        set_topic_owner_state=AsyncMock(), delete_topic_binding=AsyncMock(),
        unbind_session_peer=AsyncMock(return_value=True), live_topic_title_candidates=AsyncMock(return_value=()))
    return SimpleNamespace(aio=SimpleNamespace(state_meta=state_meta, routing=routing))


@pytest.fixture
def setup_retire(monkeypatch):
    monkeypatch.setattr("hermes_platform.resolver.locate_command", lambda _: SimpleNamespace(command=("telegram",)))
    meta = {}
    persistence = _persistence(meta)
    present = [{"id": 42}]
    bot = SimpleNamespace(delete_forum_topic=AsyncMock(return_value=True), send_message=AsyncMock(),
                          get_me=AsyncMock(return_value=SimpleNamespace(username="HermesBot", id=900)))
    async def cli(_runner, _source, *args):
        assert args[:4] == ("telegram", "--agent", "topic", "list")
        return [] if bot.delete_forum_topic.await_count else present
    monkeypatch.setattr("gateway.telegram_retire_work.cli", cli)
    # This file stubs work discovery but still exercises the real durable state machine.
    monkeypatch.setattr("gateway.telegram_retire_work.inventory", AsyncMock(return_value=[]))
    adapter = SimpleNamespace(send=AsyncMock(return_value=SendResult(True, message_id="10")), _bot=bot,
                              _session_tasks={}, cancel_session_processing=AsyncMock())
    runner = SimpleNamespace(persistence=persistence, session_store=SimpleNamespace(
        peek_session_id=MagicMock(return_value="session-1"), unbind_session=MagicMock(return_value=True)),
        _session_key_for_source=lambda source: "topic-key", _is_session_running=MagicMock(return_value=False),
        _delivery_adapter_for=lambda source: adapter, _running_agents={})
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="100", thread_id="42", chat_type="dm", user_id="100")
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(return_value=True))
    return runner, source, adapter, meta


@pytest.fixture
def runtime(setup_retire):
    runner, source, adapter, _ = setup_retire
    runner.source, runner.adapter, runner.bot = source, adapter, adapter._bot
    runner._async_profile_scope_for_source = lambda _: nullcontext()
    return runner


@pytest.mark.asyncio
async def test_delivery_persist_delete_probe_unbind_order(setup_retire):
    runner, source, adapter, meta = setup_retire
    order = []
    async def close(*args, **kwargs):
        order.append("close")
        assert kwargs["metadata"] == {"thread_id": "42", "telegram_topic_retire_closing": True}
        assert not adapter._bot.delete_forum_topic.called
        return SendResult(True, message_id="10")
    async def delete(**kwargs):
        state = json.loads(meta[retire.state_key(source)])
        assert state["closing_receipt"]["message_id"] == "10"
        assert state["closing_receipt"]["thread_id"] == "42"
        order.append("delete")
        return True
    adapter.send.side_effect = close
    adapter._bot.delete_forum_topic.side_effect = delete
    await retire.request(runner, source)
    await retire.advance(runner, source)
    assert order == ["close", "delete"]
    assert (await retire.load(runner, source))["phase"] == "done"
    runner.persistence.aio.routing.delete_topic_binding.assert_awaited_once_with(chat_id="100", thread_id="42", profile_name="default")
    runner.session_store.unbind_session.assert_called_once_with("topic-key", "session-1")
    runner.persistence.aio.routing.set_topic_owner_state.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [SendResult(False, error="failed"), SendResult(True),
    SendResult(True, message_id="10", deferred=True), SendResult(True, message_id="10", held=True),
    SendResult(False, message_id="10", continuation_message_ids=("9",)),
    SendResult(True, message_id="10", continuation_message_ids=("9",)),
    SendResult(True, message_id="10", raw_response={"partial_overflow": True}),
    SendResult(True, message_id="10", raw_response={"thread_fallback": True}),
    SendResult(True, message_id="10", raw_response={"requested_thread_id": 99}),
    SendResult(True, message_id="10", raw_response={"message_ids": ["9", "10"]})])
async def test_nonconfirmed_send_never_deletes(setup_retire, result):
    runner, source, adapter, _ = setup_retire
    adapter.send.return_value = result
    await retire.request(runner, source)
    await retire.advance(runner, source)
    adapter._bot.delete_forum_topic.assert_not_awaited()
    runner.persistence.aio.routing.delete_topic_binding.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["retry", "cancel"])
async def test_failed_retirement_releases_admission_and_explains_recovery(runtime, monkeypatch, control):
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    failed = await retire.load(runtime, runtime.source)
    assert failed is not None and failed["phase"] == "failed"
    # Failure stops automatic deletion, but cannot consume later human messages.
    assert await retire.intercept(runtime, MessageEvent(text="keep working here", source=runtime.source)) is None
    notice = runtime.adapter.send.await_args.args[1]
    assert "retry it automatically" in notice and "Ask here to cancel it." in notice and "/retire" not in notice
    count = runtime.adapter.send.await_count
    await retire.advance(runtime, runtime.source)
    assert runtime.adapter.send.await_count == count
    runtime.bot.delete_forum_topic.assert_not_awaited()
    await retire.request(runtime, runtime.source, cancel=control == "cancel")
    state = await retire.load(runtime, runtime.source)
    assert state is not None and state["generation"] != failed["generation"]
    assert state["phase"] == ("pending" if control == "retry" else "cancelled")


@pytest.mark.asyncio
async def test_cancel_during_closing_invalidates_delete(setup_retire):
    runner, source, adapter, _ = setup_retire
    async def close(*args, **kwargs):
        await retire.request(runner, source, cancel=True)
        return SendResult(True, message_id="10")
    adapter.send.side_effect = close
    await retire.request(runner, source)
    await retire.advance(runner, source)
    adapter._bot.delete_forum_topic.assert_not_awaited()
    final = await retire.load(runner, source)
    assert final is not None and final["phase"] == "cancelled"


@pytest.mark.asyncio
async def test_active_turn_waits_and_reinventories_after_turn(setup_retire, monkeypatch):
    runner, source, adapter, _ = setup_retire
    prepare = AsyncMock(return_value=True)
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", prepare)
    runner._is_session_running.return_value = True
    await retire.request(runner, source)
    await retire.advance(runner, source)
    prepare.assert_not_awaited()
    runner._is_session_running.return_value = False
    await retire.advance(runner, source)
    prepare.assert_awaited_once()
    adapter._bot.delete_forum_topic.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_close_keeps_topic_and_durable_unresolved_attempt(setup_retire):
    runner, source, adapter, _ = setup_retire
    adapter.send.side_effect = asyncio.CancelledError
    await retire.request(runner, source)
    with pytest.raises(asyncio.CancelledError):
        await retire.advance(runner, source)
    adapter._bot.delete_forum_topic.assert_not_awaited()
    state = await retire.load(runner, source)
    assert state["closing_attempt"] and not state.get("closing_receipt")
    adapter.send.side_effect = None
    # The interrupted attempt has no receipt, so the next pass re-sends the note and only then deletes.
    await retire.advance(runner, source)
    assert adapter.send.await_count == 2
    adapter._bot.delete_forum_topic.assert_awaited_once()
    assert (await retire.load(runner, source))["phase"] == "done"


@pytest.mark.asyncio
async def test_delete_failure_keeps_binding_and_posts_failure(setup_retire, monkeypatch):
    runner, source, adapter, _ = setup_retire
    adapter._bot.delete_forum_topic.side_effect = RuntimeError("not enough rights")
    adapter._bot.send_message.side_effect = None
    adapter._bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot", id=900))
    async def lookup_or_delete(_runner, _source, *args):
        if "delete" in args:
            raise RuntimeError("not enough rights")
        return [{"id": 42}]
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup_or_delete)
    await retire.request(runner, source)
    await retire.advance(runner, source)
    runner.persistence.aio.routing.delete_topic_binding.assert_not_awaited()
    assert "not enough rights" in adapter.send.call_args.args[1]


@pytest.mark.asyncio
async def test_restart_reconciles_delete_without_repeating_it(setup_retire, monkeypatch):
    runner, source, adapter, _ = setup_retire
    monkeypatch.setattr(retire, "_has_telegram_cli", lambda: True)
    adapter._bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot"))
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup)
    await retire.request(runner, source)
    state = await retire.load(runner, source)
    state.update(phase="deleting", closing_receipt={"message_id": "10", "generation": state["generation"], "chat_id": "100", "thread_id": "42"})
    await retire.save(runner, source, state)
    await retire.advance(runner, source)
    lookup.assert_awaited_once()
    adapter._bot.send_message.assert_not_awaited()
    adapter._bot.delete_forum_topic.assert_not_awaited()
    assert (await retire.load(runner, source))["phase"] == "done"


@pytest.mark.asyncio
async def test_now_interrupts_first_preserves_pending_obligations(setup_retire):
    runner, source, adapter, _ = setup_retire
    agent = runner._running_agents["topic-key"] = MagicMock()
    await retire.request(runner, source, now=True)
    agent.interrupt.assert_called_once()
    adapter.cancel_session_processing.assert_awaited_once_with("topic-key", discard_pending=False)
    adapter._bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_owner_question_replies_do_not_bypass_retirement_and_preparation_is_fenced(setup_retire):
    runner, source, _adapter, _ = setup_retire
    await retire.request(runner, source)
    state = await retire.load(runner, source)
    state["questions"] = [{"id": "goal", "suggestion": "Work"}]
    await retire.save(runner, source, state)
    event = SimpleNamespace(source=source, allow_gateway_control=True, internal=False,
                            get_command=lambda: None, text="1 Work")
    assert await retire.intercept(runner, event) == retire.NOTICE
    event.text = "start a new project"
    assert await retire.intercept(runner, event) == retire.NOTICE
    # Core owns no /retire command, so a plugin's /retire is new work like any other.
    event.get_command = lambda: "retire"
    assert await retire.intercept(runner, event) == retire.NOTICE
    wake = MessageEvent(text="prepare", source=source, internal=True,
                        metadata={"retirement_generation": state["generation"]})
    assert await retire.intercept(runner, wake) is None
    await retire.request(runner, source, cancel=True)
    assert await retire.intercept(runner, wake) == ""


@pytest.mark.asyncio
async def test_complete_split_receipt_authorizes_delete(runtime):
    runtime.adapter.send.return_value = SendResult(
        success=True, message_id="50", raw_response={"message_ids": ["50", "51"], "requested_thread_id": "42"})
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    runtime.bot.delete_forum_topic.assert_awaited_once()


@pytest.mark.asyncio
async def test_pending_preparation_never_sends_closing_or_deletes(runtime, monkeypatch):
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(return_value=False))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    runtime.adapter.send.assert_not_awaited()
    runtime.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_generation_prevents_stale_save(runtime):
    await retire.request(runtime, runtime.source)
    prior = await retire.load(runtime, runtime.source)
    await retire.request(runtime, runtime.source, cancel=True)
    with pytest.raises(retire.RetirementSuperseded):
        await retire.save(runtime, runtime.source, prior)
    assert (await retire.load(runtime, runtime.source))["phase"] == "cancelled"


@pytest.mark.asyncio
async def test_internal_completion_can_settle_and_slash_retire_is_fenced(runtime):
    await retire.request(runtime, runtime.source)
    completion = MessageEvent(text="owned completion", source=runtime.source, internal=True)
    assert await retire.intercept(runtime, completion) is None
    command = MessageEvent(text="/retire@HermesBot cancel", source=runtime.source)
    assert await retire.intercept(runtime, command) == retire.NOTICE


@pytest.mark.asyncio
async def test_ambiguous_delete_probes_before_any_fallback(runtime, monkeypatch):
    runtime.bot.delete_forum_topic.side_effect = TimeoutError("response lost")
    probe = AsyncMock(side_effect=[False, True, True])
    monkeypatch.setattr(retire, "_probe_deleted", probe)
    cli = AsyncMock()
    monkeypatch.setattr("gateway.telegram_retire_work.cli", cli)
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    cli.assert_not_awaited()
    runtime.bot.delete_forum_topic.assert_awaited_once()
    runtime.session_store.unbind_session.assert_called_once_with("topic-key", "session-1")


@pytest.mark.asyncio
async def test_exact_mtproto_probe_uses_bot_dialog_not_user_chat(runtime, monkeypatch):
    from gateway import telegram_retire_work
    monkeypatch.setattr("hermes_platform.resolver.locate_command", lambda _: SimpleNamespace(command=("telegram",)))
    runtime.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot", id=900))
    command = AsyncMock(return_value=[])
    monkeypatch.setattr(telegram_retire_work, "cli", command)
    assert await retire._probe_deleted(runtime.bot, runtime.source, runner=runtime)
    assert command.await_args.args[-3:] == ("@HermesBot", "--id", "42")
    runtime.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_unresolved_delete_can_recover_without_housekeeping_spam(runtime, monkeypatch, cancel):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def scope(_source):
        yield

    runtime._async_profile_scope_for_source = scope
    runtime.bot.delete_forum_topic.side_effect = RuntimeError("not enough rights")
    runtime.bot.send_message.side_effect = None  # exact topic still exists
    runtime.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot"))
    async def lookup_or_delete(_runner, _source, *args):
        if "delete" in args:
            raise RuntimeError("CLI unavailable")
        return [] if runtime.bot.delete_forum_topic.await_count == 2 else [{"id": 42}]
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup_or_delete)
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    failed = await retire.load(runtime, runtime.source)
    assert failed["phase"] == "delete_unresolved"
    assert "Ask here to retry or cancel it." in runtime.adapter.send.await_args.args[1]
    # Only an explicit request recovers it, so the user can reach the agent's retire tool again.
    assert await retire.intercept(runtime, MessageEvent(text="cancel the retirement", source=runtime.source)) is None
    counts = (runtime.bot.send_message.await_count, runtime.adapter.send.await_count)
    await retire.resume_all(runtime)
    await retire.advance(runtime, runtime.source)
    assert (runtime.bot.send_message.await_count, runtime.adapter.send.await_count) == counts

    # A new command first reconciles the previous dispatch, never blindly repeats it.
    await retire.request(runtime, runtime.source, cancel=cancel)
    recovered = await retire.load(runtime, runtime.source)
    assert recovered["generation"] != failed["generation"]
    if cancel:
        assert recovered["phase"] == "cancelled"
        assert await retire.intercept(runtime, MessageEvent(text="new work", source=runtime.source)) is None
        await retire.advance(runtime, runtime.source)
        assert runtime.bot.delete_forum_topic.await_count == 1
    else:
        assert recovered["phase"] == "pending" and not recovered.get("closing_receipt")
        runtime.bot.delete_forum_topic.side_effect = None
        runtime.bot.send_message.side_effect = RuntimeError("message thread not found")
        await retire.advance(runtime, runtime.source)
        assert (await retire.load(runtime, runtime.source))["phase"] == "done"
        assert runtime.bot.delete_forum_topic.await_count == 2
        from gateway.telegram_retire_prepare import closing_note
        assert [c.args[1] for c in runtime.adapter.send.await_args_list].count(closing_note(recovered)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_unresolved_delete_already_gone_only_unbinds(runtime, cancel, monkeypatch):
    monkeypatch.setattr("gateway.telegram_retire_work.cli", AsyncMock(return_value=[]))
    await retire.request(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    state.update(phase="delete_unresolved", closing_receipt={"generation": state["generation"],
                 "message_id": "10", "chat_id": "100", "thread_id": "42"})
    await retire.save(runtime, runtime.source, state)
    result = await retire.request(runtime, runtime.source, cancel=cancel)
    assert result["status"] == "done"
    runtime.bot.delete_forum_topic.assert_not_awaited()
    runtime.adapter.send.assert_not_awaited()
    assert (await retire.load(runtime, runtime.source))["phase"] == "done"


@pytest.mark.asyncio
async def test_unresolved_delete_unknown_probe_never_retries_or_cancels(runtime, monkeypatch):
    await retire.request(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    state["phase"] = "delete_unresolved"
    await retire.save(runtime, runtime.source, state)
    monkeypatch.setattr("gateway.telegram_retire_work.cli", AsyncMock(side_effect=TimeoutError("unknown topic state")))
    for cancel in (False, True):
        with pytest.raises(Exception, match="unknown topic state"):
            await retire.request(runtime, runtime.source, cancel=cancel)
    assert await retire.load(runtime, runtime.source) == state
    runtime.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_housekeeping_reconciles_confirmed_deleted_topic_without_sending(runtime, monkeypatch):
    monkeypatch.setattr("hermes_platform.resolver.locate_command", lambda _: SimpleNamespace(command=("telegram",)))
    runtime.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot", id=900))
    monkeypatch.setattr(retire.asyncio, "sleep", AsyncMock())
    lookup = AsyncMock(side_effect=[[{"id": 42}]] * 7 + [[]])
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup)
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    unresolved = await retire.load(runtime, runtime.source)
    assert unresolved is not None
    assert unresolved["phase"] == "delete_unresolved"
    sends = runtime.adapter.send.await_count
    deletes = runtime.bot.delete_forum_topic.await_count
    runtime.session_store.unbind_session.assert_not_called()

    await retire.resume_all(runtime)

    settled = await retire.load(runtime, runtime.source)
    assert settled is not None
    assert settled["phase"] == "done"
    assert settled["generation"] == unresolved["generation"]
    assert settled["closing_receipt"] == unresolved["closing_receipt"]
    assert runtime.adapter.send.await_count == sends
    assert runtime.bot.delete_forum_topic.await_count == deletes == 1
    runtime.bot.send_message.assert_not_awaited()
    runtime.session_store.unbind_session.assert_called_once_with("topic-key", "session-1")
    runtime.persistence.aio.routing.delete_topic_binding.assert_awaited_once_with(
        chat_id="100", thread_id="42", profile_name="default")
    assert lookup.await_count == 8  # recovery probe, 6 backoff readbacks, then the confirming one
    assert lookup.await_args is not None
    assert lookup.await_args.args[-3:] == ("@HermesBot", "--id", "42")


@pytest.mark.asyncio
async def test_resume_all_runs_lagging_delete_readbacks_concurrently(runtime, monkeypatch):
    """Housekeeping advances independent retirements together, not one readback backoff at a time."""
    sources = [SessionSource(platform=Platform.TELEGRAM, chat_id="100", thread_id=str(thread_id),
                             chat_type="dm", user_id="100") for thread_id in (42, 43)]
    runtime._session_key_for_source = lambda source: f"topic-key-{source.thread_id}"
    await retire.request(runtime, sources[0])
    await retire.request(runtime, sources[1])
    sleep_calls = []
    both_backoffs_started = asyncio.Event()

    async def fake_advance(_runner, source):
        sleep_calls.append(source.thread_id)
        if len(sleep_calls) == 2:
            both_backoffs_started.set()
        await both_backoffs_started.wait()

    monkeypatch.setattr(retire, "advance", fake_advance)
    await asyncio.wait_for(retire.resume_all(runtime), timeout=1)

    assert sorted(sleep_calls) == ["42", "43"]


async def _saved_unresolved_retirement(runtime):
    await retire.request(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state is not None
    state.update(phase="delete_unresolved", closing_receipt={
        "generation": state["generation"], "message_id": "10", "chat_id": "100", "thread_id": "42"})
    await retire.save(runtime, runtime.source, state)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["present", "incomplete", "unknown", "no_cli", "disconnected"])
async def test_passive_reconciliation_keeps_unproven_state_without_sends(runtime, monkeypatch, outcome):
    state = await _saved_unresolved_retirement(runtime)
    command = () if outcome == "no_cli" else ("telegram",)
    monkeypatch.setattr("hermes_platform.resolver.locate_command", lambda _: SimpleNamespace(command=command))
    runtime.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot", id=900))
    lookup = AsyncMock(return_value=[{"id": 42}])
    if outcome == "incomplete":
        lookup.return_value = {"topics": []}
    elif outcome == "unknown":
        lookup.side_effect = TimeoutError("lookup unresolved")
    elif outcome == "disconnected":
        runtime.adapter._bot = None
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup)

    await retire.resume_all(runtime)
    await retire.resume_all(runtime)

    assert await retire.load(runtime, runtime.source) == state
    runtime.adapter.send.assert_not_awaited()
    runtime.bot.send_message.assert_not_awaited()
    runtime.bot.delete_forum_topic.assert_not_awaited()
    runtime.persistence.aio.routing.delete_topic_binding.assert_not_awaited()
    runtime.session_store.unbind_session.assert_not_called()
    if outcome in {"no_cli", "disconnected"}:
        lookup.assert_not_awaited()
    else:
        assert lookup.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [
    ("generation", "other-generation"), ("message_id", None),
    ("chat_id", "101"), ("thread_id", "43"), (None, None),
])
async def test_passive_reconciliation_requires_exact_closing_receipt(runtime, monkeypatch, field, value):
    state = await _saved_unresolved_retirement(runtime)
    if field is None:
        state.pop("closing_receipt")
    else:
        state["closing_receipt"][field] = value
    await retire.save(runtime, runtime.source, state)
    monkeypatch.setattr("hermes_platform.resolver.locate_command", lambda _: SimpleNamespace(command=("telegram",)))
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup)

    await retire.resume_all(runtime)

    assert await retire.load(runtime, runtime.source) == state
    lookup.assert_not_awaited()
    runtime.adapter.send.assert_not_awaited()
    runtime.bot.send_message.assert_not_awaited()
    runtime.bot.delete_forum_topic.assert_not_awaited()
    runtime.persistence.aio.routing.delete_topic_binding.assert_not_awaited()
    runtime.session_store.unbind_session.assert_not_called()


@pytest.mark.asyncio
async def test_passive_reconciliation_does_not_unbind_superseded_generation(runtime, monkeypatch):
    state = await _saved_unresolved_retirement(runtime)
    replacement = {**state, "phase": "cancelled", "generation": "new-generation"}
    monkeypatch.setattr("hermes_platform.resolver.locate_command", lambda _: SimpleNamespace(command=("telegram",)))
    runtime.bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot", id=900))

    async def supersede(*args):
        await retire.save(runtime, runtime.source, replacement, force=True)
        return []

    monkeypatch.setattr("gateway.telegram_retire_work.cli", AsyncMock(side_effect=supersede))

    await retire.resume_all(runtime)

    assert await retire.load(runtime, runtime.source) == replacement
    runtime.adapter.send.assert_not_awaited()
    runtime.bot.send_message.assert_not_awaited()
    runtime.bot.delete_forum_topic.assert_not_awaited()
    runtime.persistence.aio.routing.delete_topic_binding.assert_not_awaited()
    runtime.session_store.unbind_session.assert_not_called()


_FLOOD = ('relay failed: {"error":{"code":"telegram","message":"telegram: exit status 6: {\\"error\\":{\\"code\\":'
          '\\"rate_limited\\",\\"message\\":\\"rpc error code 420: FLOOD_WAIT (13)\\",\\"exit_code\\":6,'
          '\\"retryable\\":true,\\"retry_after_seconds\\":13}}\\n","exit_code":1}}')


def test_transient_delay_reads_flood_wait_and_ignores_permanent_errors():
    assert retire._transient_delay(RuntimeError(_FLOOD)) == 18
    assert retire._transient_delay(TimeoutError()) == 30
    assert retire._transient_delay(RuntimeError("tasks: EMAXCONNSESSION: connection limit")) == 30
    assert retire._transient_delay(RuntimeError("Missing exact-topic confirmed closing receipt")) is None


@pytest.mark.asyncio
async def test_flood_wait_during_preparation_retries_instead_of_failing(runtime, monkeypatch):
    prepare = AsyncMock(side_effect=[RuntimeError(_FLOOD), True])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", prepare)
    retries = []
    monkeypatch.setattr(retire, "_schedule_retry", lambda runner, source, delay: retries.append(delay))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["phase"] == "pending" and state["transient_retries"] == 1
    assert retries == [18]
    runtime.adapter.send.assert_not_awaited()  # no failure notice, no closing note yet
    await retire.advance(runtime, runtime.source)
    assert (await retire.load(runtime, runtime.source))["phase"] == "done"
    runtime.bot.delete_forum_topic.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("promoted", [False, True])
async def test_preparation_refusal_commit_is_fenced(runtime, tmp_path, monkeypatch, promoted):
    from tests.fakes.runtime_owner import begin_runtime_epoch

    with open_persistence(profile_scope(home=tmp_path)) as db, open_persistence(profile_scope(home=tmp_path)) as other:
        old_epoch = begin_runtime_epoch(db, instance_id="predecessor")
        entered, release = asyncio.Event(), asyncio.Event()

        async def paused_transaction(fn):
            entered.set()
            await release.wait()
            return await db.aio.state_meta.transaction(fn)

        runtime.persistence = db
        runtime.session_authority = SimpleNamespace(epoch=old_epoch, db=db)
        await retire.request(runtime, runtime.source)
        waiting = await retire.load(runtime, runtime.source)
        assert waiting is not None
        waiting["phase"] = "waiting"
        await retire.save(runtime, runtime.source, waiting)
        runtime.persistence = SimpleNamespace(aio=SimpleNamespace(state_meta=SimpleNamespace(
            get=db.aio.state_meta.get, transaction=paused_transaction)))
        successor = SimpleNamespace(persistence=other)
        event = MessageEvent(text="", source=runtime.source, metadata={
            "retirement_generation": waiting["generation"], "gateway_session_id": waiting["session_id"]})
        schedule = MagicMock()
        monkeypatch.setattr(retire, "_schedule_retry", schedule)
        refusal = asyncio.create_task(retire.record_preparation_refusal(runtime, event, "capacity"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            epoch = begin_runtime_epoch(other, instance_id="successor") if promoted else old_epoch
            successor.session_authority = SimpleNamespace(epoch=epoch, db=other)
            # The promoted runner may still see the same generation; epoch alone must fence A.
            if not promoted:
                await retire.request(successor, runtime.source, cancel=True)
            expected = await retire.load(successor, runtime.source)
        finally:
            release.set()
            await refusal
        assert await retire.load(successor, runtime.source) == expected
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_preparation_exhaustion_posts_once_across_runners(runtime, tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as db, open_persistence(profile_scope(home=tmp_path)) as other:
        entered, release = asyncio.Event(), asyncio.Event()

        async def paused_transaction(fn):
            entered.set()
            await release.wait()
            return await db.aio.state_meta.transaction(fn)

        runtime.persistence = db
        await retire.request(runtime, runtime.source)
        state = await retire.load(runtime, runtime.source)
        assert state is not None
        state.update(phase="waiting", transient_retries=retire._TRANSIENT_RETRY_LIMIT)
        await retire.save(runtime, runtime.source, state)

        runtime.persistence = SimpleNamespace(aio=SimpleNamespace(state_meta=SimpleNamespace(
            get=db.aio.state_meta.get, transaction=paused_transaction)))
        successor = SimpleNamespace(persistence=other,
                                    _delivery_adapter_for=runtime._delivery_adapter_for,
                                    _is_session_running=runtime._is_session_running,
                                    _async_profile_scope_for_source=runtime._async_profile_scope_for_source,
                                    session_store=runtime.session_store)
        event = MessageEvent(text="", source=runtime.source, metadata={
            "retirement_generation": state["generation"], "gateway_session_id": state["session_id"]})
        stale = asyncio.create_task(retire.record_preparation_refusal(runtime, event, "capacity"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            await retire.record_preparation_refusal(successor, event, "capacity")
        finally:
            release.set()
            await stale
        await retire.resume_all(successor)
        failed = await retire.load(successor, runtime.source)
        assert failed is not None and failed["preparation_retry_exhausted"]
        runtime.adapter.send.assert_awaited_once()
        assert "Topic retirement failed: capacity" in runtime.adapter.send.await_args.args[1]


@pytest.mark.asyncio
async def test_recovered_failure_does_not_post_a_second_notice(runtime, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()
    prepare = AsyncMock()

    async def fail(*_):
        if prepare.await_count == 1:
            entered.set()
            await finish.wait()
        raise RuntimeError("handoff failed")

    prepare.side_effect = fail
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", prepare)
    await retire.request(runtime, runtime.source)
    other = SimpleNamespace(**vars(runtime))
    previous = asyncio.create_task(retire.advance(runtime, runtime.source))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        await retire.advance(other, runtime.source)
    finally:
        finish.set()
        await previous
    runtime.adapter.send.assert_awaited_once()
    for runner in (runtime, other):
        await retire.advance(runner, runtime.source)
    runtime.adapter.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_cap_refused_preparation_retries_without_posting_a_failure(runtime, monkeypatch):
    from gateway.telegram_retire_prepare import queue_preparation

    async def prepare(runner, source, state):
        return await queue_preparation(runner, source, state, [])

    # The adapter does not accept a wake when its turn cannot claim capacity.
    runtime.adapter.handle_message = AsyncMock()
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", prepare)
    schedule_retry = MagicMock()
    monkeypatch.setattr(retire, "_schedule_retry", schedule_retry)

    await retire.request(runtime, runtime.source)
    original = await retire.load(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)

    state = await retire.load(runtime, runtime.source)
    assert state is not None and original is not None
    assert state["phase"] == "waiting"
    assert state["generation"] == original["generation"]
    assert state["transient_retries"] == 1
    schedule_retry.assert_called_once_with(runtime, runtime.source, 30)
    runtime.adapter.send.assert_not_awaited()
    runtime.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_transient_errors_stop_retrying_after_the_limit(runtime, monkeypatch):
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError(_FLOOD)))
    monkeypatch.setattr(retire, "_schedule_retry", lambda runner, source, delay: None)
    await retire.request(runtime, runtime.source)
    for _ in range(retire._TRANSIENT_RETRY_LIMIT + 1):
        await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["phase"] == "failed" and state["transient_retries"] == retire._TRANSIENT_RETRY_LIMIT
    assert "Topic retirement failed" in runtime.adapter.send.await_args.args[1]


@pytest.mark.asyncio
async def test_failed_retirement_retries_itself_with_saved_decisions(runtime, monkeypatch):
    """A since-cleared fault must not strand a requested retirement until someone asks again."""
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    prepare = AsyncMock(side_effect=[RuntimeError("handoff failed"), RuntimeError("handoff failed"), True])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", prepare)
    await retire.request(runtime, runtime.source, target="Owner Topic", reason="merged", context="summary")
    await retire.advance(runtime, runtime.source)
    first = await retire.load(runtime, runtime.source)
    assert first["phase"] == "failed" and runtime.adapter.send.await_count == 1
    await retire.advance(runtime, runtime.source)  # inside the backoff: nothing happens
    assert (await retire.load(runtime, runtime.source))["generation"] == first["generation"]
    clock[0] += retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runtime, runtime.source)  # queues the retry with the saved decisions
    retried = await retire.load(runtime, runtime.source)
    assert retried["phase"] == "pending" and retried["generation"] != first["generation"]
    assert (retried["target"], retried["reason"], retried["context"]) == ("Owner Topic", "merged", "summary")
    assert retried["auto_retries"] == 1
    await retire.advance(runtime, runtime.source)  # fails again, quietly
    assert (await retire.load(runtime, runtime.source))["phase"] == "failed"
    assert runtime.adapter.send.await_count == 1
    clock[0] += 2 * retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    assert (await retire.load(runtime, runtime.source))["phase"] == "done"
    runtime.bot.delete_forum_topic.assert_awaited_once()


@pytest.mark.asyncio
async def test_automatic_retries_stop_at_the_limit_and_say_so(runtime, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("still broken")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    for _ in range(retire._AUTO_RETRY_LIMIT + 2):
        clock[0] += retire._AUTO_RETRY_MAX_SECONDS
        await retire.advance(runtime, runtime.source)  # queue the retry
        await retire.advance(runtime, runtime.source)  # run it
    state = await retire.load(runtime, runtime.source)
    assert state["phase"] == "failed" and state["auto_retries"] == retire._AUTO_RETRY_LIMIT
    notices = [call.args[1] for call in runtime.adapter.send.await_args_list]
    assert len(notices) == 2 and "5 automatic retries also failed" in notices[-1]
    runtime.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_retirement_is_never_retried(runtime, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    await retire.request(runtime, runtime.source, cancel=True)
    clock[0] += retire._AUTO_RETRY_MAX_SECONDS
    await retire.advance(runtime, runtime.source)
    assert (await retire.load(runtime, runtime.source))["phase"] == "cancelled"


@pytest.mark.asyncio
async def test_failures_recorded_before_auto_retry_are_never_retried(runtime, monkeypatch):
    """A legacy failure told the user to ask; silence since then is not consent to delete."""
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    legacy = await retire.load(runtime, runtime.source)
    legacy.pop("failed_at")
    await retire.save(runtime, runtime.source, legacy)
    await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["phase"] == "failed" and state["generation"] == legacy["generation"]


@pytest.mark.asyncio
async def test_working_in_a_failed_topic_keeps_it(runtime, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    failed = await retire.load(runtime, runtime.source)
    clock[0] += 5
    assert await retire.intercept(runtime, MessageEvent(text="still using this", source=runtime.source)) is None
    clock[0] += retire._AUTO_RETRY_MAX_SECONDS
    await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["phase"] == "failed" and state["generation"] == failed["generation"]


@pytest.mark.asyncio
async def test_cancel_during_an_automatic_retry_wins(runtime, setup_retire, monkeypatch):
    _, _, _, meta = setup_retire
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    meta_key = retire.state_key(runtime.source)
    calls = {"n": 0}

    def peek(_key):
        calls["n"] += 1
        if calls["n"] == 2:  # inside request(), after the retry read the failed generation
            raw = meta[meta_key]
            cancelled = {**json.loads(raw), "phase": "cancelled", "generation": "user-cancel"}
            meta[meta_key] = json.dumps(cancelled)
        return "session-1"
    runtime.session_store.peek_session_id = MagicMock(side_effect=peek)
    clock[0] += retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["phase"] == "cancelled" and state["generation"] == "user-cancel"
    runtime.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_unresolved_closing_note_is_retried_automatically_with_a_fresh_generation(runtime, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    failed = await retire.load(runtime, runtime.source)
    failed["closing_attempt"] = 999.0
    await retire.save(runtime, runtime.source, failed)
    clock[0] += retire._AUTO_RETRY_MAX_SECONDS
    await retire.advance(runtime, runtime.source)
    assert (await retire.load(runtime, runtime.source))["generation"] != failed["generation"]


@pytest.mark.asyncio
async def test_user_message_during_an_automatic_retry_wins(runtime, setup_retire, monkeypatch):
    _, _, _, meta = setup_retire
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    failed = await retire.load(runtime, runtime.source)
    meta_key = retire.state_key(runtime.source)
    calls = {"n": 0}

    def peek(_key):
        calls["n"] += 1
        if calls["n"] == 2:  # inside request(): the user's message is recorded meanwhile
            raw = meta[meta_key]
            meta[meta_key] = json.dumps({**json.loads(raw), "user_active_at": clock[0]})
        return "session-1"
    runtime.session_store.peek_session_id = MagicMock(side_effect=peek)
    clock[0] += retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["phase"] == "failed" and state["generation"] == failed["generation"]


@pytest.mark.asyncio
async def test_a_retry_refused_before_it_starts_still_spends_an_attempt(runtime, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    monkeypatch.setattr(retire, "request", AsyncMock(side_effect=RuntimeError("no unambiguous destination")))
    clock[0] += retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["auto_retries"] == 1 and state["failed_at"] == clock[0]
    await retire.advance(runtime, runtime.source)  # inside the new backoff: no second attempt
    assert retire.request.await_count == 1


@pytest.mark.asyncio
async def test_a_refused_retry_keeps_activity_recorded_meanwhile(runtime, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    monkeypatch.setattr("gateway.telegram_retire_work.prepare", AsyncMock(side_effect=RuntimeError("handoff failed")))
    await retire.request(runtime, runtime.source)
    await retire.advance(runtime, runtime.source)
    meta_key = retire.state_key(runtime.source)

    async def refused(*_args, **_kwargs):
        raw = await runtime.persistence.aio.state_meta.get(meta_key)
        await runtime.persistence.aio.state_meta.set(meta_key, json.dumps({**json.loads(raw), "user_active_at": clock[0]}))
        raise RuntimeError("no unambiguous destination")
    monkeypatch.setattr(retire, "request", refused)
    clock[0] += retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runtime, runtime.source)
    state = await retire.load(runtime, runtime.source)
    assert state["user_active_at"] and state["auto_retries"] == 1



@pytest.mark.asyncio
async def test_a_retiring_topic_cannot_create_new_topics(runtime):
    from gateway.telegram_topic_sessions import TopicRequestError, TopicSpec, create_topic_session
    runtime.adapter._create_dm_topic = AsyncMock()
    await retire.request(runtime, runtime.source)
    with pytest.raises(TopicRequestError, match="retiring"):
        await create_topic_session(runtime, runtime.source, TopicSpec(name="Successor"))
    runtime.adapter._create_dm_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_readback_lag_is_retried_not_failed(setup_retire, monkeypatch):
    """375507/426261: Telegram kept answering briefly after a real delete and the retire failed."""
    runner, source, adapter, _ = setup_retire
    sleeps = []
    monkeypatch.setattr(retire.asyncio, "sleep", AsyncMock(side_effect=lambda s: sleeps.append(s)))
    monkeypatch.setattr(retire, "_has_telegram_cli", lambda: True)
    adapter._bot.get_me = AsyncMock(return_value=SimpleNamespace(username="HermesBot"))
    topic = [{"id": 42}]
    lookup = AsyncMock(side_effect=[topic, topic, topic, []])  # recovery, two lagging readbacks, absence
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup)
    await retire.request(runner, source)
    await retire.advance(runner, source)
    assert (await retire.load(runner, source))["phase"] == "done"
    assert sleeps == list(retire._DELETE_VERIFY_DELAYS[:2])
    assert lookup.await_count == 4
    adapter._bot.send_message.assert_not_awaited()
    adapter._bot.delete_forum_topic.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_readback_prerequisite_refuses_before_delete(setup_retire, monkeypatch):
    runner, source, adapter, _ = setup_retire
    monkeypatch.setattr(retire, "_has_telegram_cli", lambda: False)
    await retire.request(runner, source)
    await retire.advance(runner, source)
    await retire.advance(runner, source)
    state = await retire.load(runner, source)
    assert state is not None
    assert state["phase"] == "failed"
    assert "Telegram CLI" in state["error"]
    adapter._bot.delete_forum_topic.assert_not_awaited()
    adapter._bot.send_message.assert_not_awaited()
    runner.session_store.unbind_session.assert_not_called()
    adapter.send.assert_awaited_once()
    assert "Telegram CLI" in adapter.send.await_args.args[1]


@pytest.mark.asyncio
async def test_legacy_delete_reconciles_when_cli_returns(runtime, monkeypatch):
    state = await _saved_unresolved_retirement(runtime)
    lookup = AsyncMock(return_value=[])
    monkeypatch.setattr("gateway.telegram_retire_work.cli", lookup)
    with monkeypatch.context() as missing_cli:
        missing_cli.setattr(retire, "_has_telegram_cli", lambda: False)
        await retire.resume_all(runtime)
        with pytest.raises(retire.TopicRequestError, match="Telegram CLI"):
            await retire.request(runtime, runtime.source, cancel=True)
        assert await retire.load(runtime, runtime.source) == state
        lookup.assert_not_awaited()
    await retire.resume_all(runtime)
    final = await retire.load(runtime, runtime.source)
    assert final is not None and final["phase"] == "done"
    lookup.assert_awaited_once()
    runtime.bot.send_message.assert_not_awaited()
    runtime.bot.delete_forum_topic.assert_not_awaited()
    runtime.adapter.send.assert_not_awaited()





@pytest.mark.asyncio
async def test_unconfirmed_delete_stays_recoverable_without_failure_post(setup_retire, monkeypatch):
    runner, source, adapter, _ = setup_retire
    monkeypatch.setattr(retire.asyncio, "sleep", AsyncMock())
    gone = [False]
    monkeypatch.setattr(retire, "_probe_deleted", AsyncMock(side_effect=lambda *a, **k: gone[0]))
    await retire.request(runner, source)
    await retire.advance(runner, source)
    state = await retire.load(runner, source)
    assert state["phase"] == "delete_unresolved"
    assert adapter.send.await_count == 1  # the closing note only, never a failure notice
    gone[0] = True
    await retire.advance(runner, source)
    assert (await retire.load(runner, source))["phase"] == "done"
    adapter._bot.delete_forum_topic.assert_awaited_once()


@pytest.mark.asyncio
async def test_unresolved_closing_attempt_is_resent_and_recovers(setup_retire, monkeypatch):
    """379149: an interrupted send left closing_attempt and a manual cancel was required."""
    runner, source, adapter, _ = setup_retire
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    runner._async_profile_scope_for_source = lambda _: nullcontext()
    await retire.request(runner, source)
    state = await retire.load(runner, source)
    state.update(phase="failed", failed_at=clock[0], closing_attempt=clock[0])
    await retire.save(runner, source, state)
    clock[0] += retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runner, source)  # automatic retry starts a fresh generation
    await retire.advance(runner, source)
    final = await retire.load(runner, source)
    assert final is not None and final["phase"] == "done"
    adapter.send.assert_awaited_once()
    now = retire.time.time()
    assert retire._retryable({"failed_at": now, "closing_attempt": now})
    assert not retire._retryable({"failed_at": now, "closing_attempt": now, "error": "Closing reply was not fully acknowledged"})
    assert not retire._retryable({"failed_at": now, "closing_attempt": now, "closing_delivery_unconfirmed": True})
    assert not retire._retryable({"failed_at": now, "closing_receipt": {"message_id": "1"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("expired_while_queued", [False, True])
async def test_closing_fence_survives_automatic_recovery(setup_retire, monkeypatch, expired_while_queued):
    runner, source, adapter, _ = setup_retire
    clock = [100_000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    await retire.request(runner, source)
    state = await retire.load(runner, source)
    assert state is not None
    buffer = 2 * retire._AUTO_RETRY_BASE_SECONDS if expired_while_queued else -1
    state["closing_attempt"] = clock[0] - retire._AUTO_RETRY_FRESHNESS_SECONDS + buffer
    if expired_while_queued:
        state.update(phase="failed", failed_at=clock[0] - retire._AUTO_RETRY_BASE_SECONDS)
    await retire.save(runner, source, state)
    await retire.advance(runner, source)
    clock[0] += 4 * retire._AUTO_RETRY_BASE_SECONDS
    await retire.advance(runner, source)
    await retire.advance(runner, source)
    after = await retire.load(runner, source)
    assert after is not None
    assert after["phase"] == "failed"
    assert after["closing_attempt"] == state["closing_attempt"]
    adapter._bot.delete_forum_topic.assert_not_awaited()
    assert not any(call.args[1].startswith("Retired:") for call in adapter.send.await_args_list)


@pytest.mark.asyncio
async def test_old_failed_closing_attempt_is_not_auto_retried(setup_retire, monkeypatch):
    """374814: failed 2026-10-31 with a closing attempt. Deploying the resend must not delete it."""
    runner, source, adapter, _ = setup_retire
    now = 10_000_000.0
    monkeypatch.setattr(retire.time, "time", lambda: now)
    await retire.request(runner, source)
    state = await retire.load(runner, source)
    assert state is not None
    old = now - 26 * 24 * 3600
    state.update(phase="failed", failed_at=old + 11, closing_attempt=old, auto_retries=1,
                 error="Closing delivery is unresolved. Cancel retirement before retrying.")
    await retire.save(runner, source, state)
    await retire.advance(runner, source)
    after = await retire.load(runner, source)
    assert after is not None and after["generation"] == state["generation"] and after["phase"] == "failed"
    adapter.send.assert_not_awaited()
    adapter._bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    SendResult(True, message_id="10", raw_response={"thread_fallback": True}),
    SendResult(True, message_id="10", raw_response={"undelivered_chunks": [1]}),
    SendResult(True, message_id="10", deferred=True), SendResult(True, message_id="10", held=True),
    SendResult(True)])
async def test_returned_unconfirmed_closing_send_is_never_resent_or_deleted(setup_retire, monkeypatch, result):
    """Second opinion test 6: a returned send may already be visible (in the root, after a fallback)."""
    runner, source, adapter, _ = setup_retire
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    runner._async_profile_scope_for_source = lambda _: nullcontext()
    adapter.send.return_value = result
    await retire.request(runner, source)
    await retire.advance(runner, source)
    state = await retire.load(runner, source)
    assert state is not None and state["phase"] == "failed" and state["closing_delivery_unconfirmed"]
    sends = adapter.send.await_count  # the closing note and one failure notice in the topic
    for _ in range(retire._AUTO_RETRY_LIMIT + 1):
        clock[0] += retire._AUTO_RETRY_MAX_SECONDS
        await retire.advance(runner, source)
    assert adapter.send.await_count == sends
    adapter._bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_closing_send_is_thread_strict():
    from plugins.platforms.telegram.telegram_dm_topic_send import text_topic_must_refuse
    meta = {"thread_id": "42", "telegram_topic_retire_closing": True}
    assert text_topic_must_refuse("100", meta, retried=False, thread_id="42")
    assert text_topic_must_refuse("100", meta, retried=True, thread_id="42")
    assert text_topic_must_refuse("-1001", meta, retried=True, thread_id="42")
    assert not text_topic_must_refuse("100", {"thread_id": "42"}, retried=True, thread_id="42")


@pytest.mark.asyncio
async def test_interrupted_closing_resend_deletes_only_after_a_fresh_exact_receipt(setup_retire):
    """Second opinion test 5: after a cancel, resend once; the stale attempt never authorizes a delete."""
    runner, source, adapter, _ = setup_retire
    adapter.send.side_effect = asyncio.CancelledError
    await retire.request(runner, source)
    with pytest.raises(asyncio.CancelledError):
        await retire.advance(runner, source)
    adapter.send.side_effect = None
    adapter.send.return_value = SendResult(True, message_id="10", raw_response={"requested_thread_id": 99})
    await retire.advance(runner, source)  # wrong topic: not a receipt for this one
    adapter._bot.delete_forum_topic.assert_not_awaited()
    state = await retire.load(runner, source)
    assert state is not None and state["closing_delivery_unconfirmed"] and not state.get("closing_receipt")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_send", "before_delete"])
async def test_cancel_during_resend_never_deletes(setup_retire, monkeypatch, boundary):
    """Second opinion test 8: a generation change between attempt save and send, or receipt and delete."""
    runner, source, adapter, _ = setup_retire
    await retire.request(runner, source)
    state = await retire.load(runner, source)
    assert state is not None
    state["closing_attempt"] = retire.time.time()  # interrupted earlier
    await retire.save(runner, source, state)
    real_save = retire.save

    async def save(r, s, current, **kw):
        await real_save(r, s, current, **kw)
        if (boundary == "before_send" and current.get("closing_attempt") and not current.get("closing_receipt")
                or boundary == "before_delete" and current.get("phase") == "deleting"):
            monkeypatch.setattr(retire, "save", real_save)
            if boundary == "before_send":
                await retire.request(runner, source, cancel=True)
            else:  # a deleting phase refuses cancel; any superseding write must still fence the delete
                await real_save(r, s, {**current, "generation": "other", "phase": "cancelled"}, force=True)
    monkeypatch.setattr(retire, "save", save)
    await retire.advance(runner, source)
    if boundary == "before_send":
        adapter.send.assert_not_awaited()
    adapter._bot.delete_forum_topic.assert_not_awaited()
    final = await retire.load(runner, source)
    assert final is not None and final["phase"] == "cancelled"


@pytest.mark.asyncio
async def test_user_activity_after_failed_closing_blocks_the_resend(setup_retire, monkeypatch):
    """Second opinion test 9."""
    runner, source, adapter, _ = setup_retire
    clock = [1000.0]
    monkeypatch.setattr(retire.time, "time", lambda: clock[0])
    runner._async_profile_scope_for_source = lambda _: nullcontext()
    await retire.request(runner, source)
    state = await retire.load(runner, source)
    assert state is not None
    state.update(phase="failed", failed_at=clock[0], closing_attempt=clock[0])
    await retire.save(runner, source, state)
    clock[0] += 5
    assert await retire.intercept(runner, MessageEvent(text="still here", source=source)) is None
    after = await retire.load(runner, source)
    assert after is not None and after["user_active_at"]
    clock[0] += retire._AUTO_RETRY_MAX_SECONDS
    await retire.advance(runner, source)
    final = await retire.load(runner, source)
    assert final is not None and final["generation"] == state["generation"]
    adapter.send.assert_not_awaited()
    adapter._bot.delete_forum_topic.assert_not_awaited()
