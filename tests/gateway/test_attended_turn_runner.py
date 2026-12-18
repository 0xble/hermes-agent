from types import SimpleNamespace
from unittest.mock import patch
import sys

import pytest

from gateway.attended_model import AttendedResolution
from gateway.session import Platform, SessionSource
from gateway.turn_context import TurnContext
from gateway.run_turn_runner import TurnRunner
from agent import conversation_loop


def _ctx(config=None):
    return SimpleNamespace(
        user_config=config or {"model": {"attended": {"model": "opus", "provider": "anthropic"}}},
        source=None,
        session_key="session-1",
    )


def _runner(decision, runtime=None):
    runner = SimpleNamespace()
    runner._attended_resolution_for_session = lambda **_kwargs: decision
    runner._session_model_override = lambda _key: None
    runner._resolve_session_agent_runtime = lambda **_kwargs: runtime or (
        "opus", {"provider": "anthropic", "api_mode": "anthropic_messages"}
    )
    runner._resolve_session_reasoning_config = lambda **_kwargs: {"enabled": True, "effort": "medium"}
    state = SimpleNamespace(conversation=SimpleNamespace(last_resolved_model=""))
    runner._session_state = lambda _key: state
    runner._peek_session_state = lambda _key: state
    runner._apply_fallback_chain_to_agent = lambda _agent, _chain: None
    turn = TurnRunner.__new__(TurnRunner)
    turn._runner = runner
    turn._ctx = _ctx()
    # Attended cards bypass the temporary status rail; capture the persistent sink.
    turn.attended_notices = []
    turn._emit_persistent_attended_notice = turn.attended_notices.append
    return turn, runner, state


@pytest.mark.parametrize(
    "fallback_activated,provider_fallback_active",
    [(True, False), (False, True)],
    ids=["model-fallback", "provider-fallback"],
)
@pytest.mark.parametrize("commit", [False, True], ids=["preflight", "committed"])
def test_fallback_is_not_undone_when_desired_route_changes_mid_turn(
    fallback_activated, provider_fallback_active, commit,
):
    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    turn, _runner_obj, _state = _runner(decision)
    agent = SimpleNamespace(
        model="fallback", provider="fallback-provider", api_mode="chat_completions",
        _gateway_attended_decision_key=("default", "nous", "xhigh", "default", False),
        _fallback_activated=fallback_activated, _provider_fallback_active=provider_fallback_active,
        reasoning_config={"enabled": True, "effort": "xhigh"},
    )

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent, commit=commit)

    switch.assert_not_called()
    assert (agent.model, agent.provider, agent.api_mode) == (
        "fallback", "fallback-provider", "chat_completions",
    )
    assert agent.reasoning_config == {"enabled": True, "effort": "xhigh"}
    assert agent._gateway_attended_decision_key == decision.decision_key


def test_committed_api_boundary_persists_attended_route_marker():
    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    turn, runner, _state = _runner(decision)
    marked = []
    runner.session_store = SimpleNamespace(
        mark_attended_route_active=lambda key, active: marked.append((key, active)),
    )
    agent = SimpleNamespace(
        model="opus", provider="anthropic", api_mode="anthropic_messages",
        _gateway_attended_decision_key=decision.decision_key,
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "medium"},
        context_compressor=None,
    )

    turn._apply_attended_before_api_call(agent)

    assert marked == [("session-1", True)]


def test_mid_turn_activation_switches_once_and_posts_one_notice():
    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    turn, _, state = _runner(decision)
    notices = []
    agent = SimpleNamespace(
        model="default", provider="nous", api_mode="codex_responses",
        _gateway_attended_decision_key=("default", "nous", "xhigh", "default", False),
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "xhigh"},
        _emit_diagnostic_status=notices.append,
        context_compressor=None,
    )

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent)
        turn._apply_attended_before_api_call(agent)

    switch.assert_called_once_with(
        agent, "opus", "anthropic", "", "", "anthropic_messages", None,
    )
    assert turn.attended_notices == ["⇄ Switched to Opus while you're active."]
    assert notices == []
    assert state.conversation.last_resolved_model == "opus"


@pytest.mark.parametrize("previous_key", [None, ("default", "nous", "xhigh", "default", False)])
def test_boundary_does_not_announce_an_already_selected_attended_model(previous_key):
    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    turn, _, _ = _runner(decision)
    agent = SimpleNamespace(
        model="opus", provider="anthropic", api_mode="anthropic_messages",
        _gateway_attended_decision_key=previous_key,
        reasoning_config={"enabled": True, "effort": "medium"},
    )

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent, commit=False)
        turn._apply_attended_before_api_call(agent)

    switch.assert_not_called()
    assert turn.attended_notices == []


@pytest.mark.parametrize("route_active", [False, True])
def test_queued_turn_stages_notice_only_after_a_committed_idle_route(route_active):
    from gateway.run_turn import GatewayTurnMixin

    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    _turn, runner, state = _runner(decision)
    state.conversation.pending_attended_notice = None
    # The committed API-route marker survives queued turns and worker handoffs. Model
    # resolution alone can still have a stale model snapshot from before the switch.
    runner._load_attended_route_active = lambda _key: route_active
    runner._handoff_attended_state = lambda _key, conversation: vars(state.conversation).update(conversation)
    config = {"model": {"default": "default", "attended": {"model": "opus", "provider": "anthropic"}}}

    for _ in range(2):
        GatewayTurnMixin._attended_route_for_session(
            runner, source=None, session_key="session-1", user_config=config,
            override=None, last_model="default",
        )

    assert bool(state.conversation.pending_attended_notice) is (not route_active)


@pytest.mark.parametrize("route_active", [False, True])
def test_snapshot_route_state_is_used_without_a_loop_store_read(route_active):
    """Loop callers pass the off-loop snapshot's route marker; reading the store here would take
    the session-store lock on the gateway loop (live loop-guard hit, 2026-10-25)."""
    from gateway.run_turn import GatewayTurnMixin

    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    _turn, runner, state = _runner(decision)
    state.conversation.pending_attended_notice = None

    def _loop_read(_key):
        raise AssertionError("route marker read on the loop despite a snapshot value")

    runner._load_attended_route_active = _loop_read
    runner._handoff_attended_state = lambda _key, conversation: vars(state.conversation).update(conversation)
    config = {"model": {"default": "default", "attended": {"model": "opus", "provider": "anthropic"}}}

    GatewayTurnMixin._attended_route_for_session(
        runner, source=None, session_key="session-1", user_config=config,
        override=None, last_model="default", route_active=route_active,
    )

    assert bool(state.conversation.pending_attended_notice) is (not route_active)


def test_mid_turn_idle_expiry_switches_back_once_with_one_notice():
    previous = AttendedResolution(
        "claude-opus-5-5", "anthropic", "medium", "attended", True, idle_model="gpt-6.1-sol",
    )
    decision = AttendedResolution(
        "gpt-6.1-sol", "nous", "xhigh", "default", False, switched_back=True,
    )
    turn, _, state = _runner(
        decision, runtime=("gpt-6.1-sol", {"provider": "nous", "api_mode": "codex_responses"}),
    )
    notices = []
    agent = SimpleNamespace(
        model="claude-opus-5-5", provider="anthropic", api_mode="anthropic_messages",
        _gateway_attended_decision=previous,
        _gateway_attended_decision_key=previous.decision_key,
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "medium"},
        _emit_diagnostic_status=notices.append,
        context_compressor=None,
    )

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent)
        turn._apply_attended_before_api_call(agent)

    switch.assert_called_once_with(
        agent, "gpt-6.1-sol", "nous", "", "", "codex_responses", None,
    )
    assert turn.attended_notices == ["⇄ Back to GPT-6.1 Sol after 15m idle."]
    assert notices == []
    assert state.conversation.last_resolved_model == "gpt-6.1-sol"
    # The reasoning lookup is stubbed to the stale attended effort; the committed decision wins.
    assert agent.reasoning_config == {"enabled": True, "effort": "xhigh"}


def test_oversized_default_context_keeps_attended_route_without_compaction():
    previous = AttendedResolution(
        "claude-opus-5-5", "anthropic", "medium", "attended", True, idle_model="gpt-6.1-sol",
    )
    decision = AttendedResolution(
        "gpt-6.1-sol", "nous", "xhigh", "default", False, switched_back=True,
    )
    turn, _, state = _runner(
        decision, runtime=("gpt-6.1-sol", {"provider": "nous", "api_mode": "codex_responses", "context_length": 272000}),
    )
    state.conversation.last_attended_decision = previous
    notices = []
    compressed = []
    compressor = SimpleNamespace(
        preview_threshold_tokens=lambda *_args: 204000,
    )
    agent = SimpleNamespace(
        model="claude-opus-5-5", provider="anthropic", api_mode="anthropic_messages",
        _gateway_attended_decision=previous,
        _gateway_attended_decision_key=previous.decision_key,
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "medium"},
        _emit_diagnostic_status=notices.append,
        context_compressor=compressor,
        _compress_context=lambda *_args, **_kwargs: compressed.append(True),
    )
    loop_state = SimpleNamespace(request_pressure_tokens=204000, messages=[])

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent, loop_state)

    switch.assert_not_called()
    assert notices == [] and turn.attended_notices == []
    assert compressed == []
    assert state.conversation.last_attended_decision is previous


def test_switch_only_compaction_path_was_removed():
    assert not hasattr(TurnRunner, "_compact_before_attended_switch")


def test_attended_switch_back_notifies_usage_ledger():
    previous = AttendedResolution(
        "claude-opus-5-5", "anthropic", "medium", "attended", True, idle_model="gpt-6.1-sol",
    )
    decision = AttendedResolution(
        "gpt-6.1-sol", "nous", "xhigh", "default", False, switched_back=True,
    )
    turn, runner, _state = _runner(
        decision, runtime=("gpt-6.1-sol", {"provider": "nous", "api_mode": "codex_responses"}),
    )
    agent = SimpleNamespace(
        session_id="session-1", model="claude-opus-5-5", provider="anthropic", api_mode="anthropic_messages",
        _gateway_attended_decision=previous, _gateway_attended_decision_key=previous.decision_key,
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "medium"}, context_compressor=None,
    )
    with patch("agent.agent_runtime_helpers.switch_model"), patch(
        "hermes_cli.observability.request_usage_ledger.note_attended_switch",
    ) as note:
        turn._apply_attended_before_api_call(agent)
    note.assert_called_once_with(runner, turn._ctx, agent, previous, "gpt-6.1-sol")


def test_new_session_first_attended_turn_has_no_switch_in_notice():
    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True, new_session=True)
    turn, runner, _state = _runner(decision)
    runner.session_store = SimpleNamespace(get_attended_route_active=lambda _key: None)
    notices = []
    agent = SimpleNamespace(
        model="default", provider="nous", api_mode="codex_responses",
        _gateway_attended_decision=None,
        _gateway_attended_decision_key=None,
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "xhigh"},
        _emit_diagnostic_status=notices.append,
        context_compressor=None,
    )

    with patch("agent.agent_runtime_helpers.switch_model"):
        turn._apply_attended_before_api_call(agent)

    assert notices == [] and turn.attended_notices == []


@pytest.mark.parametrize("notice", [
    "⇄ Switched to Opus while you're active.",
    "⇄ Back to GPT-6.1 Sol, model pick expired.",
])
def test_turn_start_attended_notice_is_delivered_persistently_once(monkeypatch, notice):
    state = SimpleNamespace(
        conversation=SimpleNamespace(
            pending_attended_notice=notice,
            last_attended_decision=None,
        )
    )
    runner = SimpleNamespace(
        _provider_routing={},
        _service_tier=None,
        _resolve_session_agent_runtime=lambda **_kwargs: (
            "opus", {"provider": "anthropic", "api_mode": "anthropic_messages"}
        ),
        _resolve_session_reasoning_config=lambda **_kwargs: None,
        _resolve_session_service_tier=lambda **_kwargs: None,
        _resolve_turn_agent_config=lambda _message, model, runtime, **_kw: {"model": model, "runtime": runtime},
        _session_state=lambda _key: state,
    )
    ctx = TurnContext(
        source=SessionSource(platform=Platform.LOCAL, chat_id="c", user_id="u"),
        message="hi", history=[], session_id="sid", session_key="session-1", user_config={},
    )
    turn = TurnRunner(runner, ctx)
    agent = SimpleNamespace(
        model="opus", tools=[], context_compressor=None,
        session_prompt_tokens=0, session_completion_tokens=0,
    )
    notices = []
    persistent = []
    monkeypatch.setattr(turn, "_emit_persistent_attended_notice", persistent.append)

    monkeypatch.setattr(turn, "_combined_ephemeral_prompt", lambda: "")
    monkeypatch.setattr(turn, "_setup_stream_consumer", lambda _platform: (None, None, None, False))
    monkeypatch.setattr(turn, "_resolve_turn_agent", lambda *args: (agent, False))
    monkeypatch.setattr(turn, "_wire_turn_agent_callbacks", lambda *_args: (
        setattr(agent, "status_callback", lambda _kind, text: notices.append(text)),
        setattr(agent, "_emit_diagnostic_status", lambda text: agent.status_callback("lifecycle", text)),
    ))
    monkeypatch.setattr(turn, "_load_turn_history", lambda *_args: ([], None, []))
    monkeypatch.setattr(turn, "_prepare_turn_message", lambda *_args: ("hi", 0.0))
    monkeypatch.setattr(turn, "_run_conversation_with_approval", lambda *_args: {
        "final_response": "ok", "messages": [], "api_calls": 1,
    })
    monkeypatch.setattr(turn, "_finish_stream_consumer", lambda result, *_args: result)
    monkeypatch.setattr(turn, "_append_auto_media_tags", lambda final_response, *_args: final_response)
    monkeypatch.setattr(turn, "_sync_session_after_run", lambda *_args: (False, "sid", 0))

    with patch.dict(sys.modules, {"gateway.run": SimpleNamespace(
            _current_max_iterations=lambda: 1, _reload_runtime_env_preserving_config_authority=lambda: None)}):
        turn.run_sync()
        turn.run_sync()

    assert persistent == [notice]
    assert notices == []
    assert state.conversation.pending_attended_notice is None


def test_conversation_loop_orders_route_hooks_around_destination_preflight(monkeypatch):
    """Route changes use the real loop seam: assemble/preflight see the active route,
    and a post-preflight boundary switch rebuilds and fits for its destination route."""
    events = []
    ctx = SimpleNamespace(
        user_message="hello", original_user_message="hello", messages=[{"role": "user", "content": "hello"}],
        conversation_history=[], active_system_prompt="system", effective_task_id="task", turn_id="turn",
        should_review_memory=False, plugin_user_context="", ext_prefetch_cache="", current_turn_user_idx=0,
        preflight_compression_blocked=False, plugin_block_message=None,
    )
    budget = SimpleNamespace(remaining=1)
    agent = SimpleNamespace(
        model="default", provider="default-provider", api_mode="default-mode", max_iterations=1,
        max_compression_attempts=3, iteration_budget=budget, _budget_grace_call=False,
        _api_max_retries=0, _try_refresh_env_client_credentials=lambda: None,
    )

    def before(_state):
        events.append(("before", agent.model))
        agent.model, agent.provider, agent.api_mode = "attended", "attended-provider", "attended-mode"

    def after(_state):
        events.append(("after", agent.model))
        agent.model, agent.provider, agent.api_mode = "default", "default-provider", "default-mode"

    agent._gateway_before_api_call = before
    agent._gateway_after_preflight = after

    def phase(fn, _agent, _state, **_extra):
        name = fn.__name__
        if name == "begin_iteration":
            _state.api_call_count = 1
        if name == "assemble_api_request":
            events.append(("assemble", _agent.model))
        elif name == "run_preflight_gate":
            events.append(("preflight", _agent.model))
            _agent._preflight_output_ceiling = 111 if _agent.model == "attended" else 222
        elif name == "apply_retry_restarts":
            return SimpleNamespace(action="break")
        elif name == "announce_api_call":
            return SimpleNamespace(action="fallthrough")
        return SimpleNamespace(action="fallthrough")

    monkeypatch.setattr(conversation_loop, "begin_fast_mode_turn", lambda *_args: None)
    monkeypatch.setattr(conversation_loop, "build_turn_context", lambda *_args, **_kwargs: ctx)
    monkeypatch.setattr("agent.voice_turn_route.begin_voice_turn_route", lambda _agent, _messages, prompt: prompt)
    monkeypatch.setattr(conversation_loop, "play_prelude", lambda *_args: ("continue", None))
    monkeypatch.setattr(conversation_loop, "_run_phase", phase)
    def finalize(agent, *, final_response, api_call_count, interrupted, failed, messages,
                 conversation_history, effective_task_id, turn_id, user_message,
                 original_user_message, _should_review_memory, _turn_exit_reason,
                 _pending_verification_response=None, _pending_verification_response_previewed=False):
        return {"completed": True}
    monkeypatch.setattr(conversation_loop, "finalize_turn", finalize)

    result = conversation_loop._run_conversation_turn(agent, "hello")

    assert result == {"completed": True}
    assert events == [
        ("before", "default"),
        ("assemble", "attended"),
        ("preflight", "attended"),
        ("after", "attended"),
        ("assemble", "default"),
        ("preflight", "default"),
    ]
    assert agent._preflight_output_ceiling == 222


import asyncio
import logging

import pytest


@pytest.mark.parametrize("suppressed", [False, True])
def test_attended_notice_is_a_permanent_message_not_a_cleanup_bubble(monkeypatch, suppressed):
    """With cleanup_progress on, temp status bubbles are deleted after the final reply; the
    attended switch cards must survive, so they ride the platform-notice path, untracked."""
    from gateway import run

    sent = []

    class Adapter:
        config = SimpleNamespace(extra={})

        async def send(self, chat_id, content, **kwargs):
            sent.append((chat_id, content))
            return SimpleNamespace(success=True, message_id=str(len(sent)))

    adapter = Adapter()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat", user_id="u", thread_id="7")
    gateway = object.__new__(run.GatewayRunner)
    gateway.config = None
    gateway._delivery_adapter_for = lambda _source: adapter
    gateway._thread_metadata_for_source = lambda s: {"thread_id": s.thread_id}
    ctx = TurnContext(
        source=source, _run_still_current=lambda: True, _cleanup_progress=True,
        _status_adapter_pinned=adapter, _status_chat_id="chat",
        user_config={"display": {"suppress_warning_notifications": suppressed}},
    )
    turn = TurnRunner(gateway, ctx)
    monkeypatch.setattr(run, "safe_schedule_threadsafe", lambda coro, *a, **k: asyncio.run(coro))

    turn._emit_persistent_attended_notice("⇄ Back to GPT-6.1 Sol after 15m idle.")

    assert sent == ([] if suppressed else [("chat", "⇄ Back to GPT-6.1 Sol after 15m idle.")])
    assert ctx._cleanup_msg_ids == []


def test_idle_switch_back_decision_log_carries_destination_effort(caplog):
    from gateway.run_turn import GatewayTurnMixin

    runner = GatewayTurnMixin.__new__(GatewayTurnMixin)

    with caplog.at_level(logging.INFO, logger="gateway.run"):
        runner._log_attended_decision("session-1", None, action="switch", reason="idle", effort="xhigh")

    assert "action=switch reason=idle effort=xhigh" in caplog.text


@pytest.mark.parametrize("config,label", [
    ({"enabled": True, "effort": "xhigh"}, "xhigh"),
    ({"enabled": False}, "none"),
    (None, "none"),
])
def test_effort_log_label(config, label):
    from agent.reasoning_effort import effort_log_label

    assert effort_log_label(config) == label


_SILENT = {"model": {"default": "default", "attended": {"model": "opus", "provider": "anthropic", "notices": False}}}


def test_notices_false_switches_mid_turn_without_a_card():
    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    turn, _, state = _runner(decision)
    turn._ctx = _ctx(_SILENT)
    agent = SimpleNamespace(
        model="default", provider="nous", api_mode="codex_responses",
        _gateway_attended_decision_key=("default", "nous", "xhigh", "default", False),
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "xhigh"},
        _emit_diagnostic_status=lambda _m: None,
        context_compressor=None,
    )

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent)

    switch.assert_called_once()
    assert turn.attended_notices == []
    assert state.conversation.last_resolved_model == "opus"


def test_notices_false_switches_back_without_a_card():
    previous = AttendedResolution(
        "claude-opus-5-5", "anthropic", "medium", "attended", True, idle_model="gpt-6.1-sol",
    )
    decision = AttendedResolution("gpt-6.1-sol", "nous", "xhigh", "default", False, switched_back=True)
    turn, _, _ = _runner(decision, runtime=("gpt-6.1-sol", {"provider": "nous", "api_mode": "codex_responses"}))
    turn._ctx = _ctx(_SILENT)
    agent = SimpleNamespace(
        model="claude-opus-5-5", provider="anthropic", api_mode="anthropic_messages",
        _gateway_attended_decision=previous, _gateway_attended_decision_key=previous.decision_key,
        _fallback_activated=False, _provider_fallback_active=False,
        reasoning_config={"enabled": True, "effort": "medium"},
        _emit_diagnostic_status=lambda _m: None,
        context_compressor=None,
    )

    with patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent)

    switch.assert_called_once()
    assert turn.attended_notices == []


def test_notices_false_stages_no_queued_turn_card():
    from gateway.run_turn import GatewayTurnMixin

    decision = AttendedResolution("opus", "anthropic", "medium", "attended", True)
    _, runner, state = _runner(decision)
    state.conversation.pending_attended_notice = None
    runner._load_attended_route_active = lambda _key: False
    runner._handoff_attended_state = lambda _key, conversation: vars(state.conversation).update(conversation)

    route = GatewayTurnMixin._attended_route_for_session(
        runner, source=None, session_key="session-1", user_config=_SILENT,
        override=None, last_model="default",
    )

    assert route is not None
    assert state.conversation.pending_attended_notice is None


def test_notices_must_be_a_boolean():
    from gateway.attended_model import parse_attended_config

    assert parse_attended_config(_SILENT).notices is False
    assert parse_attended_config({"model": {"attended": {"model": "opus"}}}).notices is True
    assert parse_attended_config({"model": {"attended": {"model": "opus", "notices": "no"}}}).notices is True


def _chain_config():
    return {
        "model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
        "providers": {
            "openai-proxy": {"base_url": "https://proxy.invalid/v1", "api_key": "fake-key", "api_mode": "chat_completions"},
            "claude-proxy": {"base_url": "https://claude.invalid/v1", "api_key": "fake-key", "api_mode": "anthropic_messages"},
        },
        "fallback_providers": [
            {"model": "muse-wonder-full-1.0", "provider": "custom:openai-proxy"},
            {"model": "grok-4.7", "provider": "xai-oauth"},
        ],
    }


def _routes(chain):
    return [(entry["model"], entry["provider"]) for entry in chain]


_PREFIXED = [
    ("gpt-6.2-sol", "custom:openai-proxy"),
    ("muse-wonder-full-1.0", "custom:openai-proxy"),
    ("grok-4.7", "xai-oauth"),
]


def test_attended_route_is_prefixed_to_the_configured_primary_and_fallbacks():
    from gateway.attended_model import attended_fallback_chain
    decision = AttendedResolution("claude-opus-5-5", "custom:claude-proxy", "high", "attended", True)
    config = _chain_config()

    assert _routes(attended_fallback_chain(config["fallback_providers"], decision, config)) == _PREFIXED


def test_default_route_keeps_the_configured_chain():
    from gateway.attended_model import attended_fallback_chain
    decision = AttendedResolution("gpt-6.2-sol", "custom:openai-proxy", "xhigh", "default", False)
    config = _chain_config()

    assert attended_fallback_chain(config["fallback_providers"], decision, config) == config["fallback_providers"]


_ATTENDED = AttendedResolution("claude-opus-5-5", "custom:claude-proxy", "high", "attended", True)


def _chain_agent(**fields):
    return SimpleNamespace(**{
        "model": "claude-opus-5-5", "provider": "custom:claude-proxy", "api_mode": "anthropic_messages",
        "base_url": "https://claude.invalid/v1", "reasoning_config": {}, "_fallback_chain": [], "_fallback_index": 0, "_fallback_activated": False,
        "_rate_limited_until": 0, "_unavailable_fallback_keys": set(), **fields,
    })


def _chain_turn(decision, config, runtime):
    from gateway.run_config_loaders import GatewayConfigLoadersMixin
    turn, runner, _state = _runner(decision, runtime=runtime)
    turn._ctx.user_config = config
    runner._apply_fallback_chain_to_agent = GatewayConfigLoadersMixin._apply_fallback_chain_to_agent

    def _no_disk_read():
        raise AssertionError("the boundary uses its own config snapshot")
    runner._refresh_fallback_model = _no_disk_read
    return turn, runner


def _boundary(turn, agent, config):
    with patch("gateway.run._load_gateway_config", return_value=config), \
            patch("agent.agent_runtime_helpers.switch_model") as switch:
        turn._apply_attended_before_api_call(agent, commit=True)
    return switch


def test_attended_boundary_applies_the_prefixed_chain_from_its_snapshot():
    config = _chain_config()
    turn, _ = _chain_turn(_ATTENDED, config, ("claude-opus-5-5", {
        "provider": "custom:claude-proxy", "api_mode": "anthropic_messages"}))
    agent = _chain_agent(_gateway_attended_decision_key=_ATTENDED.decision_key)

    _boundary(turn, agent, config)

    assert _routes(agent._fallback_chain) == _PREFIXED


def _reuse_turn(agent, config):
    """Drive the real cached-agent reuse path at turn start."""
    from collections import OrderedDict
    import threading
    from gateway.run import GatewayRunner
    from gateway.turn_context import TurnContext
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._agent_cache, runner._agent_cache_lock = OrderedDict(), threading.Lock()
    runner._running_agents, runner._session_db = {}, None
    runner._refresh_fallback_model = lambda: [dict(entry) for entry in config["fallback_providers"]]
    key = "agent:main:reuse"
    turn = TurnRunner.__new__(TurnRunner)
    turn._runner = runner
    turn._ctx = TurnContext(session_key=key, session_id="sid", source=SimpleNamespace(),
                            user_config=config, enabled_toolsets=[], _interrupt_depth=0)
    signature = runner._agent_config_signature("m", {}, [], "", cache_keys=runner._extract_cache_busting_config(config))
    runner._agent_cache[key] = (agent, signature, None, "sid")
    reused_agent, reused = turn._resolve_turn_agent({"model": "m", "runtime": {}}, "telegram", "", 5, {}, {})
    assert reused and reused_agent is agent


def test_turn_start_reuse_keeps_the_attended_chain_and_its_unavailable_memo():
    """Reuse must preserve the prefix even after the primary has seeded its real pool."""
    from hermes_cli import auth, runtime_provider as rp

    config = _chain_config()
    with patch("hermes_cli.config.load_config", return_value=config), rp.frozen_runtime_config(config):
        assert rp.resolve_runtime_provider(requested=config["model"]["provider"])["api_key"] == "fake-key"
    seed, = auth.read_credential_pool(None)["custom:openai-proxy"]
    assert seed["source"] == "config:openai-proxy" and "access_token" not in seed
    turn, _ = _chain_turn(_ATTENDED, config, ("claude-opus-5-5", {
        "provider": "custom:claude-proxy", "api_mode": "anthropic_messages"}))
    agent = _chain_agent(_gateway_attended_decision_key=_ATTENDED.decision_key)
    _boundary(turn, agent, config)
    agent._unavailable_fallback_keys.add(("xai-oauth", "grok-4.7"))

    _reuse_turn(agent, config)
    _boundary(turn, agent, config)

    assert _routes(agent._fallback_chain) == _PREFIXED
    assert agent._unavailable_fallback_keys == {("xai-oauth", "grok-4.7")}


def test_turn_start_reuse_leaves_an_active_attended_fallback_in_place():
    """[P,A,B] with A active: a refresh that would drop P must not shift the cursor past B."""
    config = _chain_config()
    prefixed = [dict(model=m, provider=p) for m, p in _PREFIXED]
    agent = _chain_agent(model="muse-wonder-full-1.0", _fallback_activated=True, _fallback_index=2,
                         _fallback_chain=list(prefixed), _gateway_attended_chain_decision=_ATTENDED)
    config["providers"] = {}  # the configured primary is no longer representable

    _reuse_turn(agent, config)

    assert agent._fallback_chain == prefixed and agent._fallback_index == 2


def test_switch_back_restores_the_configured_chain():
    config = _chain_config()
    idle = AttendedResolution("gpt-6.2-sol", "custom:openai-proxy", "xhigh", "default", False, switched_back=True)
    turn, runner = _chain_turn(idle, config, ("gpt-6.2-sol", {
        "provider": "custom:openai-proxy", "api_mode": "chat_completions"}))
    runner._log_attended_decision = lambda *_a, **_k: None
    agent = _chain_agent(_gateway_attended_decision_key=_ATTENDED.decision_key,
                         _gateway_attended_decision=_ATTENDED, _gateway_attended_chain_decision=_ATTENDED)
    agent._fallback_chain = attended_chain = [{"model": "gpt-6.2-sol", "provider": "custom:openai-proxy"}]

    with patch("gateway.attended_model.attended_request_context_too_large", return_value=False):
        switch = _boundary(turn, agent, config)

    assert switch.called
    assert agent._fallback_chain == config["fallback_providers"] and agent._fallback_chain != attended_chain
    assert agent._gateway_attended_chain_decision is idle


def test_rejected_switch_back_keeps_the_attended_chain():
    config = _chain_config()
    idle = AttendedResolution("gpt-6.2-sol", "custom:openai-proxy", "xhigh", "default", False, switched_back=True)
    turn, runner = _chain_turn(idle, config, ("gpt-6.2-sol", {"provider": "custom:openai-proxy"}))
    runner._log_attended_decision = lambda *_a, **_k: None
    agent = _chain_agent(_gateway_attended_decision_key=_ATTENDED.decision_key,
                         _gateway_attended_decision=_ATTENDED, _gateway_attended_chain_decision=_ATTENDED)
    prefixed = [dict(model=m, provider=p) for m, p in _PREFIXED]
    agent._fallback_chain = list(prefixed)

    with patch("gateway.attended_model.attended_request_context_too_large", return_value=True):
        switch = _boundary(turn, agent, config)

    assert not switch.called
    assert agent._fallback_chain == prefixed and agent._gateway_attended_chain_decision is _ATTENDED


@pytest.mark.parametrize("cooldown", [False, True], ids=["no-cooldown", "cooldown"])
def test_active_fallback_keeps_its_chain_and_cursor_until_recovery(cooldown):
    """A decision change mid-fallback must not shift the next untried candidate."""
    import time
    config = _chain_config()
    turn, _ = _chain_turn(_ATTENDED, config, ("claude-opus-5-5", {"provider": "custom:claude-proxy"}))
    plain = [dict(entry) for entry in config["fallback_providers"]]
    agent = _chain_agent(model="muse-wonder-full-1.0", provider="custom:openai-proxy",
                         _fallback_activated=True, _fallback_index=1, _fallback_chain=list(plain),
                         _rate_limited_until=time.monotonic() + 60 if cooldown else 0)

    _boundary(turn, agent, config)

    assert agent._fallback_chain == plain and agent._fallback_index == 1
    assert not hasattr(agent, "_gateway_attended_chain_decision")


def test_pinned_session_keeps_its_chain():
    config = _chain_config()
    turn, _ = _chain_turn(_ATTENDED, config, ("claude-opus-5-5", {"provider": "custom:claude-proxy"}))
    pinned = [{"model": "claude-opus-5-5", "provider": "anthropic"}]
    agent = _chain_agent(_pinned_fallback_model="claude-opus-5-5", _fallback_chain=list(pinned))

    _boundary(turn, agent, config)

    assert agent._fallback_chain == pinned


def _primary(config):
    from gateway.attended_model import attended_fallback_chain
    chain = attended_fallback_chain([], _ATTENDED, config)
    return chain[0] if chain else None


def test_named_primary_is_resolved_by_its_own_definition():
    """A named provider owns endpoint, key, headers and transport, as for a hand-written entry."""
    config = {
        "model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
        "providers": {"openai-proxy": {"base_url": "https://proxy.invalid/v1", "api_key": "fake-key",
                                       "api_mode": "chat_completions"}},
    }

    assert _primary(config) == {"model": "gpt-6.2-sol", "provider": "custom:openai-proxy"}


_NAMED = {"openai-proxy": {"base_url": "https://proxy.invalid/v1", "key_env": "FAKE_UNSET_KEY"}}


@pytest.mark.parametrize("config", [
    {"model": {"default": "gpt-6.2-sol", "provider": "custom:missing"}},
    {"model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
     "providers": {"openai-proxy": {**_NAMED["openai-proxy"], "enabled": False}}},
    {"model": {"default": "gpt-6.2-sol", "provider": "openrouter", "base_url": "http://192.168.1.20:8080/v1"}},
    {"model": {"default": "gpt-6.2-sol", "provider": "openrouter", "base_url": "https://or.invalid/v1",
               "key_env": "FAKE_UNSET_KEY"}},
    {"model": {"default": "local-model", "provider": "anthropic", "api_key": "fake-key"}},
    {"model": {"default": "local-model", "provider": "custom", "base_url": "https://primary.invalid/v1",
               "api_mode": "anthropic_messages", "api_key": "fake-key"}},
    {"model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy", "base_url": "https://old.invalid/v1"},
     "providers": _NAMED},
    {"model": {"default": "gpt-6.2-sol", "provider": "custom:openrouter"},
     "providers": {"openrouter": {"base_url": "https://private.invalid/v1", "api_key": "fake-key"}}},
    {"model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
     "providers": {"openai-proxy": {"base_url": "https://proxy.invalid/v1?api-version=1", "api_key": "fake-key"}}},
    {"model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
     "providers": {"openai-proxy": {"base_url": "https://proxy.invalid/v1", "api_mode": "codex_responses",
                                    "key_cmd": "printf fake"}}},
    {"model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
     "providers": {"openai-proxy": {"base_url": "https://proxy.invalid/v1", "api_mode": "codex_responses",
                                    "api_key": "fake-key", "extra_headers": {"X-Proxy": "fake"}}}},
    {"model": {"default": "astra"}, "providers": _NAMED,
     "model_aliases": {"astra": {"model": "gpt-6.3-astra", "provider": "custom:openai-proxy", "api_key": "fake-alias"}}},
    {"model": {"default": "gpt-6.2-sol", "provider": "auto"}},
    {"model": {"default": "gpt-6.2-sol"}},
], ids=["undefined-named", "disabled-named", "endpoint-without-own-key", "unset-key-env", "direct-inline-key",
        "direct-endpoint", "named-with-model-base-url", "builtin-branch-collision", "url-query",
        "codex-command-key", "codex-headers", "alias-own-key", "auto", "unset"])
def test_primary_the_fallback_path_cannot_bind_as_configured_is_left_out(config):
    """Only a route the ordinary fallback swap binds exactly as configured joins the chain."""
    from gateway.attended_model import attended_fallback_chain
    config = {**config, "fallback_providers": [{"model": "grok-4.7", "provider": "xai-oauth"}]}

    assert attended_fallback_chain(config["fallback_providers"], _ATTENDED, config) == config["fallback_providers"]


def test_distinct_explicit_endpoints_are_kept():
    """A backup with the primary's provider and model but its own endpoint is a different route."""
    from gateway.attended_model import attended_fallback_chain
    config = {
        "model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
        "providers": {"openai-proxy": {"base_url": "https://proxy.invalid/v1", "api_key": "fake-key",
                                       "api_mode": "chat_completions"}},
    }
    backup = {"model": "gpt-6.2-sol", "provider": "custom:openai-proxy", "base_url": "https://backup.invalid/v1",
              "api_key": "fake-key"}

    assert attended_fallback_chain([backup], _ATTENDED, config) == [
        {"model": "gpt-6.2-sol", "provider": "custom:openai-proxy"}, backup]


@pytest.mark.parametrize("extra", [{"key_cmd": "printf fake"}, {"api_key": "fake-key", "extra_headers": {"X-P": "f"}}],
                         ids=["command-key", "headers"])
def test_inferred_responses_route_with_unreproducible_auth_is_left_out(extra):
    """An OpenCode-family name derives ``codex_responses`` for a GPT model without declaring it."""
    from gateway.attended_model import attended_fallback_chain
    fallback = [{"model": "grok-4.7", "provider": "xai-oauth"}]
    config = {"model": {"default": "gpt-5.5", "provider": "custom:opencode-go-bridge"},
              "providers": {"opencode-go-bridge": {"base_url": "https://bridge.invalid/v1", **extra}},
              "fallback_providers": fallback}

    assert attended_fallback_chain(fallback, _ATTENDED, config) == fallback


def test_attended_decision_the_agent_does_not_serve_keeps_the_configured_chain():
    """An unavailable attended provider keeps the default model, so its chain stays the plain one."""
    config = _chain_config()
    turn, _ = _chain_turn(_ATTENDED, config, ("gpt-6.2-sol", {
        "provider": "custom:openai-proxy", "api_mode": "chat_completions", "base_url": "https://proxy.invalid/v1"}))
    agent = _chain_agent(model="gpt-6.2-sol", provider="custom:openai-proxy", api_mode="chat_completions",
                         base_url="https://proxy.invalid/v1")

    switch = _boundary(turn, agent, config)

    assert not switch.called
    assert agent._fallback_chain == config["fallback_providers"]


def test_decision_deferred_under_a_fallback_keeps_the_chain_of_the_served_route():
    """A default-to-attended change while on a fallback records only the desired key; once the old
    primary is back, the next boundary installs the chain for the route the agent serves."""
    config = _chain_config()
    turn, _ = _chain_turn(_ATTENDED, config, ("claude-opus-5-5", {
        "provider": "custom:claude-proxy", "api_mode": "anthropic_messages"}))
    agent = _chain_agent(model="gpt-6.2-sol", provider="custom:openai-proxy", api_mode="chat_completions",
                         base_url="https://proxy.invalid/v1", _gateway_attended_decision_key=_ATTENDED.decision_key)

    _boundary(turn, agent, config)

    assert agent._fallback_chain == config["fallback_providers"]


@pytest.mark.parametrize("definition,env,expected", [
    ({"base_url": "https://proxy.invalid/v1", "key_env": "FAKE_ATTENDED_KEY", "api_mode": "chat_completions"},
     "fake-key", True),
    ({"base_url": "https://proxy.invalid/v1", "key_env": "FAKE_ATTENDED_KEY"}, None, False),
    ({"base_url": "https://proxy.invalid/v1"}, None, False),
    ({"base_url": "https://proxy.invalid/v1", "api_key": "fake-key", "key_cmd": "printf fake"}, None, False),
], ids=["key-env-set", "key-env-unset", "no-declared-key", "command-key"])
def test_named_primary_needs_its_own_resolved_key(monkeypatch, definition, env, expected):
    """Below a definition's own key the runtime and fallback credential ladders differ."""
    if env is None:
        monkeypatch.delenv("FAKE_ATTENDED_KEY", raising=False)
    else:
        monkeypatch.setenv("FAKE_ATTENDED_KEY", env)
    config = {"model": {"default": "gpt-6.2-sol", "provider": "custom:openai-proxy"},
              "providers": {"openai-proxy": definition}}

    assert (_primary(config) == {"model": "gpt-6.2-sol", "provider": "custom:openai-proxy"}) is expected


def test_bare_primary_does_not_consult_live_config(monkeypatch):
    config = _chain_config()
    config["model"]["provider"] = "my-relay"
    config["providers"]["my-relay"] = config["providers"].pop("openai-proxy")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: pytest.fail("live config read"))
    assert _primary(config) is None


def test_named_primary_requires_reproducible_transport():
    from agent.route_binding import resolve_route_entry_client
    from hermes_cli.runtime_provider import frozen_runtime_config
    config = _chain_config()
    config["model"]["default"] = "gpt-5.4"
    definition = config["providers"]["openai-proxy"]
    del definition["api_mode"]
    assert _primary(config) is None
    definition["transport"] = "chat_completions"
    entry = _primary(config)
    with frozen_runtime_config(config):
        route = resolve_route_entry_client(entry, entry["provider"], entry["model"])
        assert route.api_mode_explicit and route.api_mode == "chat_completions"
        assert str(route.client.base_url).rstrip("/") == definition["base_url"]
        route.client.close()
    config["model"]["openai_runtime"] = "codex_app_server"
    assert _primary(config) is None


def test_attended_primary_excludes_actual_by_auxiliary_name():
    config = _chain_config()
    config["model"]["provider"] = "custom:actual"
    config["providers"]["actual"] = {"base_url": "http://127.0.0.1:8080", "api_mode": "chat_completions",
                                     "api_key": "fake-key"}
    assert _primary(config) is None


def test_attended_primary_excludes_mixed_key_sources(monkeypatch):
    config = _chain_config()
    config["providers"]["openai-proxy"]["key_env"] = "FAKE_ATTENDED_KEY"
    monkeypatch.setenv("FAKE_ATTENDED_KEY", "fake-env-key")
    assert _primary(config) is None


@pytest.mark.parametrize("legacy", [True, False])
def test_unseeded_primary_excludes_conflicting_compatibility_source(monkeypatch, legacy):
    config = _chain_config()
    definition = config["providers"]["openai-proxy"]
    if legacy:
        config["custom_providers"] = [dict(definition, name="openai-proxy", api_key="fake-other")]
    else:
        definition["apiKey"] = definition.pop("api_key")
        definition["key_env"] = "FAKE_ATTENDED_KEY"
        monkeypatch.setenv("FAKE_ATTENDED_KEY", "fake-other")
    with patch("hermes_cli.auth.read_credential_pool", return_value={}):
        assert _primary(config) is None


def test_attended_primary_requires_readable_pool():
    with patch("hermes_cli.auth.read_credential_pool", side_effect=OSError("unavailable")):
        assert _primary(_chain_config()) is None


def test_attended_primary_excludes_divergent_pool(monkeypatch):
    from agent.credential_pool import CredentialPool, PooledCredential
    from agent.route_binding import resolve_route_entry_client
    from hermes_cli import auth, runtime_provider as rp

    config = _chain_config()
    model = config["model"]
    row = PooledCredential("openai-proxy", "sample", "test", "api_key", 0, "manual", "fake-manual",
                           base_url="https://proxy.invalid/v1")
    pool = CredentialPool(row.provider, [row])
    monkeypatch.setattr(rp, "load_pool", lambda key: pool if key == row.provider else None)
    monkeypatch.setattr(auth, "read_credential_pool", lambda *_: {row.provider: [vars(row)]})
    with rp.frozen_runtime_config(config):
        primary = rp.resolve_runtime_provider(requested=model["provider"])
        entry = {"provider": model["provider"], "model": model["default"]}
        route = resolve_route_entry_client(entry, entry["provider"], entry["model"])
        try:
            assert primary["api_key"] == "fake-manual"
            assert route.client.api_key == "fake-key"
        finally:
            route.client.close()
        assert _primary(config) is None


def test_unavailable_attended_endpoint_keeps_same_model_channel_chain():
    config = _chain_config()
    config["fallback_providers"].append({"model": _ATTENDED.model, "provider": _ATTENDED.provider})
    channel = {"provider": "custom", "api_mode": "anthropic_messages", "base_url": "https://channel.invalid/v1"}
    turn, _ = _chain_turn(_ATTENDED, config, (_ATTENDED.model, channel))
    agent = _chain_agent(**channel)
    _boundary(turn, agent, config)
    assert agent._fallback_chain == config["fallback_providers"]


@pytest.mark.parametrize("credential", [{"api_key": "fake-key", "key_cmd": "printf fake"},
                                        {"key_env": "FAKE_ATTENDED_KEY"}])
def test_legacy_primary_is_not_synthesized(monkeypatch, credential):
    monkeypatch.setenv("FAKE_ATTENDED_KEY", "fake-key")
    config = _chain_config()
    del config["providers"]["openai-proxy"]
    config["custom_providers"] = [{"name": "openai-proxy", "base_url": "https://proxy.invalid/v1",
                                   "api_mode": "chat_completions", **credential}]
    assert _primary(config) is None
