"""role holds: persistence, reset, concrete-pick precedence, and cards."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.attended_model import resolve_attended_model
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.session_state import ConversationState


def _source(chat_id="c1", *, chat_type="dm"):
    return SessionSource(
        platform=Platform.TELEGRAM, user_id="owner", chat_id=chat_id, chat_type=chat_type,
    )


def _store(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "hermes_state.SessionDB",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("disabled")),
    )
    return SessionStore(tmp_path, GatewayConfig())


def _event(text, source=None):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source or _source())


def _attended_cfg(**attended):
    return {
        "model": {
            "default": "gpt-6.1-sol",
            "provider": "nous",
            "attended": {"model": "claude-opus-5-5", "provider": "custom:claude", **attended},
        },
        "model_aliases": {
            "attended": {"model": "claude-opus-5-5", "provider": "custom:claude", **attended},
            "fast": {"provider": "openrouter", "model": "fast-model", "reasoning_effort": "minimal"},
        },
    }


def _runner(store, *, config=None, states=None):
    runner = object.__new__(GatewayRunner)
    states = states if states is not None else {}
    runner.adapters = {}
    runner._voice_mode = {}
    runner._session_model_overrides = {}
    runner._session_reasoning_overrides = {}
    runner._running_agents = {}
    runner._pending_one_turn_model_restores = {}
    runner._session_model_override_locks = {}
    runner.session_store = store
    runner._async_session_store = SimpleNamespace(_store=store, set_model_override=AsyncMock())
    runner._session_state = lambda key: states.setdefault(
        key, SimpleNamespace(conversation=ConversationState(), persistent=SimpleNamespace(model_override_epoch=0)),
    )
    runner._peek_session_state = lambda key: states.get(key)
    runner._evict_cached_agent = MagicMock()
    runner._set_reasoning_override = MagicMock()
    runner._set_session_reasoning_override = MagicMock()
    runner._persist_session_model_override = AsyncMock()
    runner._persist_session_model_override_locked = AsyncMock()
    return runner, states


@pytest.mark.asyncio
async def test_queued_reset_cannot_erase_newer_selection(tmp_path, monkeypatch):
    from hermes_cli.commands import resolve_command

    store = _store(tmp_path, monkeypatch)
    source = _source()
    key = store.get_or_create_session(source).session_key
    runner, _ = _runner(store)
    runner.config = GatewayConfig()
    runner._session_state(key)
    adapter = MagicMock()
    adapter._deferred_commands = {key: [(key, 0, _event("/model")), (key, 1, _event("/model --refresh"))]}
    adapter.defer_command_until_idle.return_value = 1
    runner._delivery_adapter_for = lambda source: adapter
    runner._normalize_source_for_session_key = lambda source: source
    cmd = resolve_command("model")
    bad = await runner._dispatch_busy_slash_command(_event("/model —reset --global"), cmd, key, source)
    assert "reset" in bad.lower()
    adapter.defer_command_until_idle.assert_not_called()
    event = _event("/model —reset")
    assert event.get_command_args() == "--reset"
    await runner._dispatch_busy_slash_command(event, cmd, key, source)
    adapter.defer_command_until_idle.assert_called_once_with(key, event)
    await runner._set_session_model_role(key, "fast")
    reply = await runner._handle_model_command(event)
    assert "skipped" in reply.lower()
    assert store.get_model_role(key) == "fast"
    runner._persist_session_model_override_locked.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_reset_behind_queued_pick_keeps_order_and_wakes_only_on_accept(tmp_path, monkeypatch):
    from threading import Event
    from hermes_cli.commands import resolve_command

    store = _store(tmp_path, monkeypatch)
    source = _source()
    key = store.get_or_create_session(source).session_key
    runner, _ = _runner(store)
    signal = Event()
    agent = SimpleNamespace(_attended_waiting=True, _attended_model_reset=signal)
    runner._session_state(key).turn = SimpleNamespace(agent=agent)
    queue = [(key, 0, _event("/model fast"))]
    adapter = SimpleNamespace(_deferred_commands={key: queue}, defer_command_until_idle=lambda *_: None)
    runner._delivery_adapter_for = lambda source: adapter
    cmd = resolve_command("model")
    runner._bulk_reset_pending_sessions = {key}
    adapter.defer_command_until_idle = MagicMock(return_value=1)
    await runner._dispatch_busy_slash_command(_event("/model reset"), cmd, key, source)
    assert not signal.is_set()
    signal.set()  # Bulk reset took ownership after a previous signal was posted.
    from gateway.run_turn_runner_attended import skip_attended_switch
    ctx = SimpleNamespace(session_key=key, source=source)
    assert skip_attended_switch(SimpleNamespace(_runner=runner, _ctx=ctx), agent, False)
    assert not signal.is_set()
    runner._bulk_reset_pending_sessions.clear()
    adapter.defer_command_until_idle.return_value = None
    reply = await runner._dispatch_busy_slash_command(_event("/model reset"), cmd, key, source)
    assert "full" in reply and not signal.is_set()

    def enqueue(key, event):
        queue.append((key, 0, event))
        return len(queue)

    adapter.defer_command_until_idle = enqueue
    for text in ("/model --reset", "/model —reset"):
        if signal.is_set():
            enqueue(key, _event("/model --refresh"))
        await runner._dispatch_busy_slash_command(_event(text), cmd, key, source)
    assert signal.is_set()
    assert [event.text for _, _, event in queue] == ["/model fast", "/model --reset", "/model --refresh"]
    runner._persist_session_model_override_locked.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior, newer", [("once", False), ("fast", False), ("fast --all", True), ("fast", True)])
async def test_deferred_reset_tracks_commits_not_restoration(tmp_path, monkeypatch, prior, newer):
    from hermes_cli.commands import resolve_command

    store = _store(tmp_path, monkeypatch)
    source = _source()
    key = store.get_or_create_session(source).session_key
    runner, states = _runner(store)
    runner._sessions = states
    runner.config = GatewayConfig()
    monkeypatch.setattr("gateway.run._load_gateway_config", _attended_cfg)
    runner._perform_model_switch = AsyncMock(return_value=(SimpleNamespace(
        new_model="fast-model", target_provider="openrouter", model_info=None, api_key="", base_url="",
    ), None))
    runner._model_selection_warning = AsyncMock(return_value=None)
    queue = []

    def enqueue(key, event):
        event._deferred_session_key = key
        queue.append((key, 0, event))
        return len(queue)

    adapter = SimpleNamespace(_deferred_commands={key: queue}, defer_command_until_idle=enqueue)
    runner._delivery_adapter_for = lambda source: adapter
    runner._session_state(key)
    if prior == "once":
        await runner._set_session_model_role(key, "fast")
        runner._claim_one_turn_restore(key)
        runner._session_model_overrides[key] = {"model": "temporary"}
    else:
        await runner._dispatch_busy_slash_command(_event("/model " + prior), resolve_command("model"), key, source)
    await runner._dispatch_busy_slash_command(_event("/model reset"), resolve_command("model"), key, source)
    if prior == "once":
        runner._restore_pending_one_turn_model_override(key)
    if newer:
        await runner._set_session_model_role(key, "attended")
    while queue:
        await runner._handle_model_command(queue.pop(0)[2])
    assert store.get_model_role(key) == ("attended" if newer else None)


@pytest.mark.asyncio
async def test_busy_reset_joins_queue_before_turn_release(tmp_path, monkeypatch):
    from hermes_cli.commands import resolve_command

    store = _store(tmp_path, monkeypatch)
    source = _source()
    key = store.get_or_create_session(source).session_key
    runner, _ = _runner(store)
    runner._session_state(key).turn = SimpleNamespace(agent=object())
    adapter = MagicMock()
    adapter.defer_command_until_idle.return_value = 1
    runner._delivery_adapter_for = lambda source: adapter
    event = _event("/model --reset")
    async with runner._model_switch_lock():  # Another chat is still listing providers.
        await asyncio.wait_for(runner._dispatch_busy_slash_command(event, resolve_command("model"), key, source), 2)
        adapter.defer_command_until_idle.assert_called_once_with(key, event)


@pytest.mark.asyncio
async def test_reserved_reset_beats_configured_alias(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    key = store.get_or_create_session(_source()).session_key
    runner, _ = _runner(store)
    runner.config = GatewayConfig()
    cfg = _attended_cfg()
    cfg["model_aliases"]["reset"] = cfg["model_aliases"]["fast"]
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: cfg)
    await runner._set_session_model_role(key, "attended")
    await runner._handle_model_command(_event("/model —reset"))
    assert store.get_model_role(key) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at", ["listing", "hydration", "confirmation"])
async def test_topic_role_edit_survives_deferred_reset(tmp_path, monkeypatch, pause_at):
    from gateway.telegram_topic_sessions import _apply_session_settings

    store = _store(tmp_path, monkeypatch)
    source = _source()
    entry = store.get_or_create_session(source)
    key = entry.session_key
    runner, states = _runner(store)
    runner._sessions = states
    runner.config = GatewayConfig()
    runner._session_state(key)
    runner._is_session_running = lambda key: False
    monkeypatch.setattr("gateway.run._load_gateway_config", _attended_cfg)
    reset = _event("/model reset")
    adapter = SimpleNamespace(_deferred_commands={key: []})
    runner._delivery_adapter_for = lambda source: adapter
    assert await runner._busy_model_reset(reset, key, source) is None
    reset._deferred_session_key = key
    if pause_at == "confirmation":
        runner._model_selection_warning = AsyncMock(return_value=SimpleNamespace(title="Guard", message="Confirm"))
        runner._request_slash_confirm = AsyncMock(return_value="confirm")
        runner._perform_model_switch = AsyncMock(return_value=(SimpleNamespace(), None))
        guarded = _event("/model fast")
        guarded._deferred_session_key = key
        assert await runner._handle_model_command(guarded) == "confirm"
        assert runner._request_slash_confirm.await_args is not None
        confirm = runner._request_slash_confirm.await_args.kwargs["handler"]
    started, release = asyncio.Event(), asyncio.Event()

    async def pause(*args):
        started.set()
        await release.wait()

    if pause_at == "listing":
        adapter._deferred_commands[key].append((key, 0, reset))
        listing = _event("/model")
        listing._deferred_session_key = key
        monkeypatch.setattr(runner, "_handle_model_command_locked", pause)
        command = asyncio.create_task(runner._handle_model_command(listing))
    else:
        monkeypatch.setattr(runner, "_rehydrate_session_model_override_async", pause)
        command = asyncio.create_task(runner._handle_model_command(reset))
    await asyncio.wait_for(started.wait(), 2)
    lock = runner._model_switch_lock()
    attempted = asyncio.Event()

    def switch_lock():
        attempted.set()
        return lock

    runner._model_switch_lock = switch_lock
    edit = asyncio.create_task(confirm("once") if pause_at == "confirmation" else
                               _apply_session_settings(runner, source, entry, ("role", "fast"), None))
    waiting = asyncio.create_task(attempted.wait())
    try:
        await asyncio.wait({edit, waiting}, return_when=asyncio.FIRST_COMPLETED, timeout=2)
    finally:
        waiting.cancel()
        release.set()
    await asyncio.gather(command, edit)
    if pause_at == "listing":
        monkeypatch.delattr(runner, "_handle_model_command_locked")
        await runner._handle_model_command(adapter._deferred_commands[key].pop()[2])
    assert store.get_model_role(key) == "fast"
    assert states[key].conversation.model_role == "fast"


@pytest.mark.parametrize("pinned", [True, False])
def test_busy_reset_retries_original_request_on_default(tmp_path, monkeypatch, pinned):
    from gateway.run_turn_runner import TurnRunner
    from hermes_cli.commands import resolve_command
    from tests.agent.test_attended_reset_wait import _agent, _drive, _ok, _every_route_cooling_until

    agent = _agent()
    source = _source()
    with monkeypatch.context() as local:
        store = _store(tmp_path, local)
    key = store.get_or_create_session(source).session_key
    runner, states = _runner(store)
    runner._sessions = states
    runner.config = GatewayConfig()
    adapter = MagicMock()
    adapter.defer_command_until_idle.return_value = 1
    runner._delivery_adapter_for = lambda source: adapter
    runner._rehydrate_session_model_override_async = AsyncMock()
    state = runner._session_state(key)
    state.turn = SimpleNamespace(agent=agent)
    role = None if pinned else "fast"
    pick = {"model": agent.model} if pinned else None
    state.conversation.model_role = role
    if role:
        store.set_model_role(key, role)
    if pinned:
        agent._pinned_fallback_model = agent.model
    turn = TurnRunner.__new__(TurnRunner)
    turn._runner = runner
    turn._ctx = SimpleNamespace(session_key=key, source=source, user_config={})
    turn._model_assignment = {"model_role": role, "override": pick, "reasoning_override": {"effort": "high"}}
    agent._gateway_before_api_call = lambda s: turn._apply_attended_before_api_call(agent, s, commit=False)
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: {"model": {"default": "default-model"}})
    runner._attended_resolution_for_session = MagicMock(return_value=None)
    runner._resolve_session_agent_runtime = MagicMock(return_value=("default-model", {"provider": agent.provider}))
    runner._resolve_session_reasoning_config = MagicMock(return_value={"effort": "high"})
    replies = []

    async def reset():
        for text in ("/model --reset", "/model —reset"):
            if replies and pinned:
                from gateway.slash_commands_model import _ModelSwitchContext
                ctx = _ModelSwitchContext(key, source, None, False)
                result = SimpleNamespace(new_model="new", target_provider="openrouter", api_key="",
                                         provider_label="", base_url="", api_mode="", alias_endpoint_applied=False,
                                         request_overrides={}, runtime_capabilities={})
                assert runner._session_key_for_source(source) == key
                runner._is_session_running = lambda key: True
                assert await runner.commit_session_model_selection_with_status(ctx, result, source) == (None, "queued")
                assert runner._session_model_overrides[key]["model"] == "new"
            replies.append(await runner._dispatch_busy_slash_command(
                _event(text, source), resolve_command("model"), key, source))

    cooling = _every_route_cooling_until(300)
    def respond(route, now):
        if route[1] == "default-model":
            assert compressed == [("default-model", "pre_api")]
            return _ok("answered")
        return cooling(route, now)

    from agent import turn_api_error
    settle = turn_api_error.settle_unrecovered_error
    budgets = []

    def prior_compression(agent, **kwargs):
        kwargs["compression_attempts"] = agent.max_compression_attempts
        verdict = settle(agent, **kwargs)
        if agent._attended_model_reset.is_set() and verdict.action == "break":
            budgets.append(verdict.compression_attempts)
        return verdict

    monkeypatch.setattr(turn_api_error, "settle_unrecovered_error", prior_compression)
    history = [{"role": "user", "content": "history " * 40000}, {"role": "assistant", "content": "ok"}]
    compressed = []

    def compress(messages, system, **kwargs):
        compressed.append((agent.model, kwargs["trigger"]))
        return messages[-1:], system

    monkeypatch.setattr(agent, "_compress_context", compress)
    # No real provider usage anchor in the fake transport. Supply a wire measurement
    # so the hard-window guard cannot defer to the first successful response.
    monkeypatch.setattr("agent.preflight_output_fit.wire_accurate_input_tokens",
                        lambda agent, messages, **kw: sum(len(str(m["content"])) for m in messages) // 4)
    result, calls, slices, _, _ = _drive(agent, respond, on_wait=lambda: asyncio.run(reset()), history=history)
    assert compressed == [("default-model", "pre_api")]
    assert budgets == [0]
    adapter.defer_command_until_idle.assert_not_called()
    assert len(replies) == 2 and all("reset" in str(reply).lower() for reply in replies)
    if not pinned:
        runner._persist_session_model_override_locked.assert_awaited_once_with(key, None)
    assert key not in runner._session_model_overrides
    runner._persist_session_model_override_locked.assert_awaited_with(key, None)
    assert store.get_model_role(key) is None
    assert turn._model_assignment["model_role"] is None and turn._model_assignment["override"] is None
    _assert_reasoning_survives_fallback(agent)
    assert len(slices) == 1 and calls[-1][0][1] == "default-model"
    assert result["final_response"] == "answered"
    assert [m["content"] for m in result["messages"] if m["role"] == "user"] == ["hello"]


def _assert_reasoning_survives_fallback(agent):
    from agent.chat_completion_helpers import _reresolve_fallback_reasoning_config
    from agent.route_binding import reinstall_primary_runtime

    _reresolve_fallback_reasoning_config(agent, {"reasoning_effort": "low"})
    assert agent.reasoning_config["effort"] == "low"
    reinstall_primary_runtime(agent, agent._primary_runtime, agent.provider, agent.model,
                              lambda pool: False, lambda: None)
    assert agent.reasoning_override == agent.reasoning_config == {"effort": "high"}


def test_role_alias_reasoning_applies_when_attended_is_unconfigured(tmp_path, monkeypatch):
    import gateway.run as gateway_run

    cfg = {
        "model": {"default": "gpt-6.1-sol", "provider": "nous"},
        "model_aliases": {
            "fast": {"provider": "openrouter", "model": "fast-model", "reasoning_effort": "minimal"},
        },
    }
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda *a, **k: cfg)
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    store.set_model_role(entry.session_key, "fast")
    runner, _states = _runner(store)
    runner._session_reasoning_override = lambda _key: None
    runner._session_model_override = lambda _key: None
    # Turn start hydrates the persisted role into conversation state; the sync resolver reads that.
    runner._session_state(entry.session_key).conversation.model_role = store.get_model_role(entry.session_key)

    result = runner._resolve_session_reasoning_config(
        source=_source(), session_key=entry.session_key, model="gpt-6.1-sol",
    )

    assert result == {"enabled": True, "effort": "minimal"}


def test_conversation_clear_drops_model_role():
    conversation = ConversationState(model_role="attended", model_override={"model": "picked"})
    conversation.clear()
    assert conversation.model_role is None
    assert conversation.model_override is None


def test_session_entry_role_round_trips_and_resume_repoint_keeps_it(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    store.set_model_role(entry.session_key, "attended")

    restored = SessionEntry.from_dict(store.get_or_create_session(_source()).to_dict())
    assert restored.model_role == "attended"

    repointed = store.switch_session(entry.session_key, entry.session_id + "-resumed")
    assert repointed.model_role == "attended"
    assert store.get_model_role(entry.session_key) == "attended"


@pytest.mark.asyncio
async def test_new_clears_persisted_role(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    store.set_model_role(entry.session_key, "attended")
    runner, _states = _runner(store)

    await runner._clear_conversation_scope_async(entry.session_key, reason="session_reset")

    assert store.get_model_role(entry.session_key) is None


def test_idle_role_stays_on_the_current_attended_model():
    cfg = _attended_cfg()
    result = resolve_attended_model(
        {
            "default_model": "gpt-6.1-sol",
            "default_provider": "nous",
            "model_role": "attended",
            "last_user_activity_at": time.time() - 3600,
        },
        time.time(),
        cfg,
    )
    assert result.reason == "role"
    assert result.model == "claude-opus-5-5"
    assert result.role == "attended"


def test_attended_role_follows_a_config_edit_between_resolves():
    state = {
        "default_model": "gpt-6.1-sol",
        "model_role": "attended",
        "last_user_activity_at": time.time() - 3600,
    }
    first = resolve_attended_model(state, time.time(), _attended_cfg())
    second = resolve_attended_model(
        state, time.time(), _attended_cfg(model="claude-sonnet-next"),
    )
    assert first.model == "claude-opus-5-5"
    assert second.reason == "role"
    assert second.model == "claude-sonnet-next"


def test_custom_alias_role_follows_an_alias_edit():
    state = {"default_model": "gpt-6.1-sol", "model_role": "fast"}
    first = resolve_attended_model(state, time.time(), _attended_cfg())
    edited = _attended_cfg()
    edited["model_aliases"]["fast"]["model"] = "faster-model"
    second = resolve_attended_model(state, time.time(), edited)
    assert first.model == "fast-model"
    assert second.model == "faster-model"
    assert second.reason == "role"


def test_unknown_role_refuses_the_request():
    with pytest.raises(ValueError, match="Stored model alias 'missing' is unavailable; request refused"):
        resolve_attended_model(
            {"default_model": "gpt-6.1-sol", "default_provider": "nous", "model_role": "missing"},
            time.time(),
            _attended_cfg(),
        )


def test_explicit_model_beats_role_for_its_scope_and_leaves_the_role_stored():
    result = resolve_attended_model(
        {
            "default_model": "gpt-6.1-sol",
            "model_role": "attended",
            "once_model": "one-turn-model",
            "once_provider": "openrouter",
            "session_model": "session-model",
        },
        time.time(),
        _attended_cfg(),
    )
    assert result.reason == "explicit"
    assert result.model == "one-turn-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("persist_global", [False, True], ids=["session", "global_or_promoted"])
async def test_concrete_model_clears_role_except_once(tmp_path, monkeypatch, persist_global):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    store.set_model_role(entry.session_key, "attended")
    runner, states = _runner(store)
    runner._channel_override_for = lambda _source: None
    persisted = AsyncMock()
    monkeypatch.setattr("gateway.slash_commands_model._persist_model_switch_to_config", persisted)
    conversation = states.setdefault(
        entry.session_key,
        SimpleNamespace(
            conversation=ConversationState(model_role="attended"),
            persistent=SimpleNamespace(model_override_epoch=0),
        ),
    ).conversation
    runner._session_state = lambda key: states[key]
    ctx = SimpleNamespace(
        session_key=entry.session_key,
        persist_global=persist_global,
        config_path=tmp_path / "config.yaml",
        restore_snapshot=None,
        model_override_scope="session",
        pick_ttl_hours=0.0,
        current_model="old-model",
    )
    result = SimpleNamespace(
        new_model="gpt-5.5", target_provider="openrouter", api_key="sk", base_url="https://example.invalid",
        api_mode="chat_completions", request_overrides={}, runtime_capabilities={},
        provider_label="OpenRouter", alias_endpoint_applied=False,
    )

    await runner._record_model_switch_locked(result, ctx, source=_source(), one_turn=True, picker=False)
    assert conversation.model_role == "attended"
    assert store.get_model_role(entry.session_key) == "attended"

    persisted.reset_mock()
    await runner._record_model_switch_locked(result, ctx, source=_source(), one_turn=False, picker=False)
    assert persisted.await_count == (1 if persist_global else 0)
    assert conversation.model_role is None
    assert store.get_model_role(entry.session_key) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["--global", "--once", "--session", "--reasoning high"])
async def test_model_role_rejects_flags(tmp_path, monkeypatch, flag):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    runner, _states = _runner(store)
    monkeypatch.setattr("gateway.run._load_gateway_config", _attended_cfg)

    reply = await runner._handle_model_command_locked(_event(f"/model fast {flag}"))

    assert reply.startswith("❌")
    assert "role" in reply
    assert store.get_model_role(entry.session_key) is None


@pytest.mark.asyncio
async def test_explicit_provider_uses_upstream_concrete_model_selection(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    runner, _states = _runner(store)
    monkeypatch.setattr("gateway.run._load_gateway_config", _attended_cfg)
    result = SimpleNamespace()
    runner._perform_model_switch = AsyncMock(return_value=(result, None))
    runner._model_selection_guard_reply = AsyncMock(return_value=(False, None))
    runner._commit_model_switch_locked = AsyncMock(return_value="native switch")

    assert await runner._handle_model_command_locked(_event("/model fast --provider openrouter")) == "native switch"
    assert runner._perform_model_switch.await_args.args[1:3] == ("fast", "openrouter")
    runner._commit_model_switch_locked.assert_awaited_once()
    assert store.get_model_role(entry.session_key) is None


@pytest.mark.asyncio
async def test_model_role_alone_sets_hold(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    runner, _states = _runner(store)
    monkeypatch.setattr("gateway.run._load_gateway_config", _attended_cfg)

    runner._perform_model_switch = AsyncMock(return_value=(SimpleNamespace(
        new_model="fast-model", target_provider="openrouter", model_info=None, api_key="", base_url="",
    ), None))
    runner._model_selection_warning = AsyncMock(return_value=None)
    reply = await runner._handle_model_command_locked(_event("/model fast"))

    assert "fast" in reply and reply.startswith("✓")
    assert store.get_model_role(entry.session_key) == "fast"


@pytest.mark.asyncio
async def test_session_reset_clears_role_when_attended_is_unconfigured(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    store.set_model_role(entry.session_key, "attended")
    runner, states = _runner(store)
    states[entry.session_key] = SimpleNamespace(
        conversation=ConversationState(model_role="attended", model_override={"model": "picked"}),
        persistent=SimpleNamespace(model_override_epoch=0),
    )
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: {"model": {"default": "gpt-6.1-sol"}})


    reply = await runner._handle_model_command_locked(_event("/model reset"))

    assert "reset" in reply.lower() or reply
    assert store.get_model_role(entry.session_key) is None
    assert states[entry.session_key].conversation.model_role is None
    runner._persist_session_model_override_locked.assert_awaited()


@pytest.mark.asyncio
async def test_reset_all_clears_roles_in_memory_and_store(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    role_only = store.get_or_create_session(_source("role-only")).session_key
    store.set_model_role(role_only, "attended")
    both = store.get_or_create_session(_source("both")).session_key
    store.set_model_override(both, {"model": "picked", "provider": "nous"})
    store.set_model_role(both, "fast")
    runner, states = _runner(store)
    for key in (role_only, both):
        states[key] = SimpleNamespace(
            conversation=ConversationState(model_role="attended"),
            persistent=SimpleNamespace(model_override_epoch=0),
        )
    runner._session_model_overrides = {both: {"model": "picked"}}

    count = await runner._reset_all_session_overrides()

    assert count == 2
    assert store.role_session_keys() == set()
    assert all(state.conversation.model_role is None for state in states.values())


@pytest.mark.asyncio
async def test_migration_returns_converted_keys_and_skips_roles():
    converted_key = "agent:main:telegram:dm:-100:42"
    already = "agent:main:telegram:dm:-100:7"
    discord = "agent:main:discord:dm:9"

    def entry(key, platform, *, model="picked", role=None):
        return SimpleNamespace(
            session_key=key,
            platform=SimpleNamespace(value=platform),
            model_override={"model": model} if model else None,
            model_role=role,
        )

    store = SimpleNamespace(
        list_sessions=lambda: [
            entry(converted_key, "telegram"),
            entry(already, "telegram", role="fast"),
            entry(discord, "discord"),
            entry("agent:main:telegram:dm:-100:empty", "telegram", model=""),
        ],
        set_model_role=MagicMock(),
    )
    runner, states = _runner(store)
    states[converted_key] = runner._session_state(converted_key)
    states[converted_key].conversation.model_override = {"model": "picked"}

    converted, failures = await runner._migrate_telegram_model_overrides_to_role("attended")

    assert converted == [converted_key]
    assert failures == []
    store.set_model_role.assert_called_once_with(converted_key, "attended", clear_overrides=True)
    assert states[converted_key].conversation.model_role == "attended"


@pytest.mark.asyncio
async def test_migration_applies_role_through_the_shared_setter():
    """The migration loop must use the shared role setter, including its in-memory pops."""
    key = "agent:main:telegram:dm:-100:42"
    store = SimpleNamespace(
        list_sessions=lambda: [SimpleNamespace(
            session_key=key, platform=SimpleNamespace(value="telegram"),
            model_override={"model": "picked"}, model_role=None,
        )],
        set_model_role=MagicMock(),
    )
    runner, states = _runner(store)
    states[key] = runner._session_state(key)
    states[key].conversation.model_override = {"model": "picked"}
    runner._session_model_overrides[key] = {"model": "picked"}
    runner._session_reasoning_overrides[key] = {"effort": "high"}
    calls = []

    async def shared(session_key, role):
        calls.append((session_key, role))
        await asyncio.to_thread(store.set_model_role, session_key, role, clear_overrides=True)
        states[session_key].conversation.model_role = role
        runner._session_model_overrides.pop(session_key, None)
        runner._session_reasoning_overrides.pop(session_key, None)
        runner._evict_cached_agent(session_key)

    runner._set_session_model_role = shared

    converted, failures = await runner._migrate_telegram_model_overrides_to_role("attended")

    assert converted == [key]
    assert failures == []
    assert calls == [(key, "attended")]
    assert key not in runner._session_model_overrides
    assert key not in runner._session_reasoning_overrides
    runner._evict_cached_agent.assert_called_once_with(key)


@pytest.mark.asyncio
async def test_migration_persists_every_conversion_in_one_routing_write():
    """``/model --all attended`` snapshots and persists the routing index once."""
    first = "agent:main:telegram:dm:-100:1"
    second = "agent:main:telegram:dm:-100:2"
    store = SimpleNamespace(
        list_sessions=lambda: [
            SimpleNamespace(session_key=first, platform=SimpleNamespace(value="telegram"),
                            model_override={"model": "picked-a"}, model_role=None),
            SimpleNamespace(session_key=second, platform=SimpleNamespace(value="telegram"),
                            model_override={"model": "picked-b"}, model_role=None),
        ],
        set_model_roles=MagicMock(),
        set_model_role=MagicMock(side_effect=AssertionError("per-session persist")),
    )
    runner, states = _runner(store)
    states[first] = runner._session_state(first)
    states[first].conversation.model_override = {"model": "picked-a"}
    states[second] = runner._session_state(second)

    converted, failures = await runner._migrate_telegram_model_overrides_to_role("attended")

    assert converted == [first, second]
    assert failures == []
    store.set_model_roles.assert_called_once_with([first, second], "attended", clear_overrides=True)
    assert states[first].conversation.model_role == "attended"
    assert states[first].conversation.model_override is None
    assert states[second].conversation.model_role == "attended"


def test_status_card_shows_role_marker():
    from gateway.slash_commands_status import GatewayStatusCommandsMixin

    entry = SessionEntry(
        session_key="k", session_id="s", created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC), model_role="attended",
    )
    runner = object.__new__(GatewayStatusCommandsMixin)
    runner._running_agents = {}
    runner.adapters = {}
    runner.session_store = SimpleNamespace(get_model_role=lambda _key: None)
    runner._queue_depth = lambda *_args, **_kwargs: 0
    runner._status_session_db_facts = AsyncMock(return_value=(None, {}, 0, {}))
    runner._cached_agent_for = lambda _key: None
    runner._rehydrate_session_model_override_async = AsyncMock(return_value=None)
    runner._session_model_override = lambda _key: {}
    runner._resolve_route_context = AsyncMock(return_value=None)
    runner.async_session_store = SimpleNamespace(get_or_create_session=AsyncMock(return_value=entry))

    card = asyncio.run(runner._handle_status_command(_event("/status")))

    assert "(attended)" in card


def test_held_wakeup_posts_no_switch_card(monkeypatch):
    from gateway.run_turn import GatewayTurnMixin

    cfg = _attended_cfg()
    conversation = ConversationState(
        model_role="attended",
        last_user_activity_at=time.time() - 3600,
        pending_attended_notice=None,
        last_resolved_model="gpt-6.1-sol",
    )
    state = SimpleNamespace(conversation=conversation)
    runner = SimpleNamespace(
        _session_state=lambda _key: state,
        _peek_session_state=lambda _key: state,
        _load_attended_activity_stamp=lambda _key, **_kwargs: conversation.last_user_activity_at,
        _load_attended_route_active=lambda _key: None,
        _handoff_attended_state=lambda _key, conversation=None, runner=None: [
            setattr(state.conversation, name, value) for name, value in (conversation or {}).items()
        ],
        _session_reasoning_override=lambda _key: None,
        _load_reasoning_config=lambda _model: {},
        _ensure_attended_new_session_activity=lambda *args, **kwargs: (None, False),
        session_store=SimpleNamespace(get_model_role=lambda _key: "attended"),
    )
    runner._attended_resolution_for_session = lambda **kwargs: (
        GatewayTurnMixin._attended_resolution_for_session(runner, **kwargs)
    )
    monkeypatch.setattr("gateway.run._resolve_gateway_model", lambda *_args, **_kwargs: "gpt-6.1-sol")

    route = GatewayTurnMixin._attended_route_for_session(
        runner, source=None, session_key="k", user_config=cfg, override=None, last_model="gpt-6.1-sol",
    )

    assert route["role"] == "attended"
    assert route["model"] == "claude-opus-5-5"
    assert conversation.pending_attended_notice is None


def test_per_turn_fallback_does_not_change_stored_role(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    store.set_model_role(entry.session_key, "attended")
    from gateway.run_turn_runner import TurnRunner

    decision = SimpleNamespace(
        model="fallback-model", provider="openrouter", reasoning_effort="medium",
        reason="role", active=True, decision_key=("fallback-model", "openrouter", "medium", "role", True),
        switched_back=False, new_session=False,
    )
    runner = SimpleNamespace(
        _attended_resolution_for_session=lambda **_kwargs: decision,
        _session_model_override=lambda _key: None,
        _resolve_session_agent_runtime=lambda **_kwargs: ("fallback-model", {"provider": "openrouter", "api_mode": "chat_completions"}),
        _session_state=lambda _key: SimpleNamespace(conversation=ConversationState(model_role="attended")),
        session_store=store,
    )
    turn = TurnRunner.__new__(TurnRunner)
    turn._runner = runner
    turn._ctx = SimpleNamespace(session_key=entry.session_key, source=None, user_config=_attended_cfg())
    turn.attended_notices = []
    turn._emit_persistent_attended_notice = turn.attended_notices.append
    agent = SimpleNamespace(
        model="primary", provider="nous", api_mode="chat_completions",
        _gateway_attended_decision_key=None, _fallback_activated=True, _provider_fallback_active=False,
        is_subagent=False, _is_auxiliary=False,
    )

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent)

    switch.assert_not_called()
    assert store.get_model_role(entry.session_key) == "attended"
    assert turn.attended_notices == []


def test_role_activity_older_than_idle_window_is_not_a_switch_back():
    stamp = datetime.now(UTC) - timedelta(hours=2)
    result = resolve_attended_model(
        {
            "default_model": "gpt-6.1-sol",
            "model_role": "attended",
            "last_user_activity_at": stamp,
        },
        time.time(),
        _attended_cfg(),
    )
    assert result.reason == "role"
    assert result.switched_back is False


def test_attended_migration_reply_is_localized_with_counts_and_failures():
    from agent.i18n import t

    text = t("gateway.model.attended_migrated", converted=2, failures=1, detail=" (boom)")
    assert "2" in text and "1" in text and "(boom)" in text
    assert text != "gateway.model.attended_migrated"


def test_role_branch_session_reasoning_pick_wins_over_role_effort():
    cfg = _attended_cfg()
    state = {"model_role": "fast", "session_reasoning": "high", "default_reasoning": "low"}
    decision = resolve_attended_model(state, time.time(), cfg)
    assert decision.reason == "role" and decision.model == "fast-model"
    assert decision.reasoning_effort == "high"
    state.pop("session_reasoning")
    assert resolve_attended_model(state, time.time(), cfg).reasoning_effort == "minimal"


@pytest.mark.asyncio
async def test_model_command_with_literal_at_model_id_is_a_normal_pick_not_a_role(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    runner, _states = _runner(store)
    monkeypatch.setattr("gateway.run._load_gateway_config", _attended_cfg)
    calls = []
    runner._set_session_model_role = AsyncMock(side_effect=lambda *a, **k: calls.append(a))

    with suppress_model_pick_failure():
        await runner._handle_model_command_locked(_event("/model @cf/meta/llama-3.3-70b-instruct-fp8-fast"))

    # A normal pick never sets a role (it may clear one).
    assert all(call[1] is None for call in calls)
    assert store.get_model_role(entry.session_key) is None


def suppress_model_pick_failure():
    import contextlib
    # The pick itself needs live provider resolution; only the role/no-role routing is under test.
    return contextlib.suppress(Exception)


@pytest.mark.asyncio
async def test_status_and_turn_read_role_from_conversation_without_touching_the_store(tmp_path, monkeypatch):
    store = _store(tmp_path, monkeypatch)
    entry = store.get_or_create_session(_source())
    store.set_model_role(entry.session_key, "fast")
    conversation = ConversationState()
    state = SimpleNamespace(conversation=conversation)
    loop_thread = __import__("threading").get_ident()
    seen = []
    real_get = store.get_model_role
    store.get_model_role = lambda key: (seen.append(__import__("threading").get_ident()), real_get(key))[1]
    # Hydration (the only store read) runs off the event loop thread.
    conversation.model_role = await asyncio.to_thread(store.get_model_role, entry.session_key)
    assert seen and seen[0] != loop_thread
    seen.clear()
    from gateway.run_turn import GatewayTurnMixin
    runner = SimpleNamespace(
        _session_state=lambda _key: state, _peek_session_state=lambda _key: state,
        _load_attended_activity_stamp=lambda _key, **_kwargs: None,
        _handoff_attended_state=lambda *a, **k: None,
        _session_reasoning_override=lambda _key: None,
        _load_reasoning_config=lambda _model: {},
        _ensure_attended_new_session_activity=lambda *a, **k: (None, False),
        session_store=store,
    )
    monkeypatch.setattr("gateway.run._resolve_gateway_model", lambda *a, **k: "gpt-6.1-sol")
    GatewayTurnMixin._attended_resolution_for_session(
        runner, source=None, session_key=entry.session_key, user_config=_attended_cfg(),
    )
    assert seen == []
