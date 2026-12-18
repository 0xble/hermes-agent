"""fast_mode tool: per-route timer limits, the max clamp, and honest refusals.

The tool shares /fast's lifecycle, so these drive the real gateway runner methods
(``_set_session_service_tier_override``, ``_resolve_session_service_tier``) on a frozen clock.
"""

import json
from copy import deepcopy

import pytest

import gateway.run as gateway_run
from gateway.fast_mode_control import fast_limit_seconds, request_fast_mode
from tests.gateway.test_fast_command import _make_runner, _make_source

PROXY = "http://127.0.0.1:8317/v1"

CONFIG = {
    "agent": {"fast_expiry_seconds": 1800, "fast_max_seconds": 7200},
    "providers": {
        "claude-proxy": {
            "base_url": PROXY, "api_mode": "anthropic_messages",
            "fast_expiry_seconds": 600, "fast_max_seconds": 3600,
            "models": {"claude-opus-5-5": {"fast_max_seconds": 1800}},
        },
        "openai-proxy": {"base_url": PROXY, "api_mode": "codex_responses"},
    },
}


def _route(model, requested=None, api_mode="anthropic_messages", base_url=PROXY):
    return {"model": model, "provider": "custom", "requested_provider": requested,
            "base_url": base_url, "api_mode": api_mode}


def test_limits_resolve_model_then_provider_then_agent():
    named = _route("claude-opus-5-5", "custom:claude-proxy")
    assert fast_limit_seconds(CONFIG, "fast_max_seconds", named) == 1800
    assert fast_limit_seconds(CONFIG, "fast_max_seconds", {**named, "model": "claude-sonnet-5"}) == 3600
    assert fast_limit_seconds(CONFIG, "fast_expiry_seconds", named) == 600
    openai = _route("gpt-6-astra", "custom:openai-proxy", api_mode="codex_responses")
    assert fast_limit_seconds(CONFIG, "fast_max_seconds", openai) == 7200
    assert fast_limit_seconds(CONFIG, "fast_expiry_seconds", openai) == 1800
    assert fast_limit_seconds({}, "fast_max_seconds", openai) == 7200
    assert fast_limit_seconds({}, "ultrafast_expiry_seconds") == 300


def test_bare_custom_route_matches_by_url_and_transport_only_when_unambiguous():
    bare = _route("claude-opus-5-5", None)
    assert fast_limit_seconds(CONFIG, "fast_max_seconds", bare) == 1800
    twins = {"providers": {"a": {"base_url": PROXY, "fast_max_seconds": 60},
                           "b": {"base_url": PROXY, "fast_max_seconds": 90}},
             "agent": {"fast_max_seconds": 120}}
    assert fast_limit_seconds(twins, "fast_max_seconds", _route("m", None, api_mode="chat_completions")) == 120


def test_url_match_tells_non_anthropic_transports_apart():
    shared = {"providers": {"chat": {"base_url": PROXY, "api_mode": "openai", "fast_max_seconds": 60},
                            "codex": {"base_url": PROXY, "api_mode": "codex_responses", "fast_max_seconds": 90}},
              "agent": {"fast_max_seconds": 120}}
    assert fast_limit_seconds(shared, "fast_max_seconds", _route("m", None, api_mode="chat_completions")) == 60
    assert fast_limit_seconds(shared, "fast_max_seconds", _route("m", None, api_mode="responses")) == 90


def test_auto_detected_first_party_route_does_not_borrow_custom_limits():
    endpoint = "https://chatgpt.com/backend-api/codex"
    config = {"providers": {"auto": {"base_url": endpoint, "api_mode": "codex_responses", "fast_max_seconds": 30}},
              "agent": {"fast_max_seconds": 120}}
    route = {"provider": "openai-codex", "requested_provider": "auto", "base_url": endpoint,
             "api_mode": "codex_responses", "model": "gpt-6-astra"}
    assert fast_limit_seconds(config, "fast_max_seconds", route) == 120


def test_invalid_route_limit_warns_and_disables(caplog):
    config = {"providers": {"p": {"base_url": PROXY, "fast_max_seconds": "soon"}}}
    assert fast_limit_seconds(config, "fast_max_seconds", _route("m", "custom:p")) == 0
    assert "providers.p.fast_max_seconds" in caplog.text


@pytest.mark.asyncio
async def test_slash_fast_uses_the_route_timer(monkeypatch, tmp_path):
    runner = _make_runner()
    config = deepcopy(CONFIG)
    config["providers"]["claude-proxy"]["capabilities"] = {"fast_mode": True}
    config["providers"]["another-messages-route"] = {"base_url": PROXY, "api_mode": "anthropic_messages"}
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: config)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: config)
    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_: (
        "claude-opus-5-5", {"provider": "custom", "requested_provider": "custom:claude-proxy",
                            "base_url": PROXY, "api_mode": "anthropic_messages"}), raising=False)

    monkeypatch.setattr("gateway.run_config_loaders.time.time", lambda: 100.0)
    from gateway.platforms.event import MessageEvent
    event = MessageEvent(text="/fast fast", source=_make_source(), message_id="m1")
    await runner._handle_fast_command(event)
    key = runner._session_key_for_source(event.source)
    assert runner._session_service_tier_expiry(key) == (700.0, 600.0)


def _tool_runner(monkeypatch, *, model="gpt-6-astra", ultrafast=False, ignored=False, overlay=True, fast=True):
    runner = _make_runner()
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: CONFIG)
    runtime = {"provider": "custom", "requested_provider": "custom:openai-proxy",
               "base_url": PROXY, "api_mode": "codex_responses"}
    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_: (model, runtime), raising=False)
    monkeypatch.setattr("agent.codex_service_tiers.route_tier_offer",
                        lambda model, tier, **k: ultrafast if tier == "ultrafast" else fast)
    monkeypatch.setattr("hermes_cli.models.fast_mode_route_ignored", lambda *a: ignored)
    monkeypatch.setattr("hermes_cli.models.resolve_fast_mode_overrides",
                        lambda *a, **k: {"speed": "fast"} if k.get("tier") == "priority" else
                        {"service_tier": k.get("tier") or "priority"}
                        if overlay and (fast or k.get("tier")) else None)
    monkeypatch.setattr("gateway.run_config_loaders.time.time", lambda: 1000.0)
    source = _make_source()
    return runner, runner._session_key_for_source(source), source


def test_tool_minutes_replace_timer_and_cap_at_route_max(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch)
    result = request_fast_mode(runner, key, source, "fast", 45)
    assert result["success"] and not result["capped"] and result["tier"] == "fast"
    assert runner._session_service_tier_expiry(key) == (1000.0 + 2700, 2700.0)
    assert runner._resolve_session_service_tier(session_key=key) == "priority"

    result = request_fast_mode(runner, key, source, "fast", 600)
    assert result["capped"] and result["minutes"] == 120 and result["max_minutes"] == 120
    assert "capped" in result["message"] and "120 min max" in result["message"]
    assert runner._session_service_tier_expiry(key) == (1000.0 + 7200, 7200.0)


def test_tool_displays_a_non_integral_minute_cap_without_rounding_up(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: {"agent": {"fast_max_seconds": 90}})
    result = request_fast_mode(runner, key, source, "fast", 10)
    assert result["minutes"] == result["max_minutes"] == 1.5
    assert "(90s)" in result["message"] and "90s max" in result["message"]
    assert runner._session_service_tier_expiry(key) == (1090.0, 90.0)


def test_tool_window_auto_reverts_with_notice(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch)
    clock = {"now": 1000.0}
    monkeypatch.setattr("gateway.run_config_loaders.time.time", lambda: clock["now"])
    request_fast_mode(runner, key, source, "fast", 2)
    clock["now"] = 1000.0 + 120
    tier, notice = runner._resolve_session_service_tier(session_key=key, report_transition=True)
    assert tier is None and notice == "⚡ Fast mode switched off after 2m."


def test_fastest_prefers_ultrafast_where_offered(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch, ultrafast=True)
    assert request_fast_mode(runner, key, source, "fastest", 10)["tier"] == "ultrafast"
    assert runner._resolve_session_service_tier(session_key=key) == "ultrafast"


def test_ultrafast_refused_without_downgrade(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch, ultrafast=False)
    result = request_fast_mode(runner, key, source, "ultrafast", 10)
    assert "Ultrafast isn't available" in result["error"] and result["fast_available"] is True
    assert runner._resolve_session_service_tier(session_key=key) is None
    assert request_fast_mode(runner, key, source, "fastest", 10)["tier"] == "fast"


def test_ultrafast_only_route_needs_no_priority(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch, ultrafast=True, fast=False)
    assert request_fast_mode(runner, key, source, "fastest", 10)["tier"] == "ultrafast"
    assert request_fast_mode(runner, key, source, "ultrafast", 10)["tier"] == "ultrafast"
    assert "no Fast mode" in request_fast_mode(runner, key, source, "fast", 10)["error"]
    assert runner._resolve_session_service_tier(session_key=key) == "ultrafast"


def test_ultrafast_refusal_offers_fast_only_when_fast_exists(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch, ultrafast=False, fast=False)
    result = request_fast_mode(runner, key, source, "ultrafast", 10)
    assert result["fast_available"] is False and "tier=fast" not in result["error"]


def test_ignored_route_reports_no_effect_and_keeps_existing_window(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch)
    request_fast_mode(runner, key, source, "fast", 30)
    before = runner._session_service_tier_expiry(key)
    monkeypatch.setattr("hermes_cli.models.fast_mode_route_ignored", lambda *a: True)
    for tier in ("fast", "normal"):
        assert request_fast_mode(runner, key, source, tier, 10)["error"].startswith("No effect")
    assert runner._session_service_tier_expiry(key) == before
    assert runner._resolve_session_service_tier(session_key=key) == "priority"


def test_checks_use_the_running_agents_route(monkeypatch):
    from types import SimpleNamespace
    runner, key, source = _tool_runner(monkeypatch)
    fell_back = SimpleNamespace(model="claude-opus-5-5", provider="custom", requested_provider="custom:claude-proxy",
                                base_url=PROXY, api_mode="anthropic_messages", api_key="k",
                                request_overrides={}, service_tier=None)
    monkeypatch.setattr(runner, "_live_agent_for_session_control", lambda _key: fell_back, raising=False)
    seen = []
    monkeypatch.setattr("hermes_cli.models.fast_mode_route_ignored", lambda model, *a: seen.append(model) or True)
    assert request_fast_mode(runner, key, source, "fast", 10)["error"].startswith("No effect")
    assert seen == ["claude-opus-5-5"]


def test_tool_and_overlay_follow_the_live_messages_url(monkeypatch):
    from types import SimpleNamespace

    runner = _make_runner()
    source = _make_source()
    key = runner._session_key_for_source(source)
    agent = SimpleNamespace(model="claude-opus-5-5", provider="anthropic", api_mode="anthropic_messages",
                            base_url="https://api.anthropic.com", _anthropic_base_url="https://other.invalid/v1",
                            request_overrides={})
    runner._running_agents[key] = agent
    assert request_fast_mode(runner, key, source, "fast", 10)["error"].startswith("No effect")
    runner._apply_live_service_tier(key, "priority")
    assert "speed" not in agent.request_overrides


def test_fast_refused_when_the_codex_account_lacks_priority(monkeypatch):
    from types import SimpleNamespace
    runner, key, source = _tool_runner(monkeypatch)
    runtime = {"provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex",
               "api_mode": "codex_responses", "api_key": "jwt"}
    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_: ("gpt-6-astra", runtime), raising=False)
    monkeypatch.setattr("agent.codex_service_tiers.route_tier_offer", lambda *a, **k: False)
    for tier in ("fast", "fastest"):
        result = request_fast_mode(runner, key, source, tier, 10)
        assert "no Fast mode" in result["error"]
    refusal = request_fast_mode(runner, key, source, "ultrafast", 10)
    assert refusal["fast_available"] is False and "tier=fast" not in refusal["error"]
    assert runner._resolve_session_service_tier(session_key=key) is None


def test_codex_app_server_never_confirms_ultrafast(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch, ultrafast=True)
    runtime = {"provider": "openai-codex", "base_url": "https://chatgpt.com/backend-api/codex",
               "api_mode": "codex_app_server"}
    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", lambda **_: ("gpt-6-astra", runtime), raising=False)
    monkeypatch.setattr("agent.codex_service_tiers.route_tier_offer", lambda *a, **k: True)
    assert request_fast_mode(runner, key, source, "fastest", 10)["tier"] == "fast"
    assert "Ultrafast isn't available" in request_fast_mode(runner, key, source, "ultrafast", 10)["error"]


def test_unreadable_codex_catalog_switches_nothing(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch)
    monkeypatch.setattr("agent.codex_service_tiers.route_tier_offer", lambda *a, **k: None)
    assert "Couldn't read" in request_fast_mode(runner, key, source, "fast", 10)["error"]
    assert runner._resolve_session_service_tier(session_key=key) is None


def test_anthropic_refusal_stops_offering_fast(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch)
    from types import SimpleNamespace
    agent = SimpleNamespace(model="gpt-6-astra", _fast_mode_unavailable_models={"gpt-6-astra"})
    monkeypatch.setattr(runner, "_live_agent_for_session_control", lambda _key: agent, raising=False)
    for tier in ("fast", "fastest"):
        result = request_fast_mode(runner, key, source, tier, 10)
        assert "no Fast mode" in result["error"]
    assert runner._resolve_session_service_tier(session_key=key) is None


def test_refused_fast_ends_the_session_window(monkeypatch):
    """A turn whose agent found Fast refused (e.g. the proxy's Codex credit guard) ends the window,
    so the session stops reporting Fast and a rebuilt agent does not ask that route again."""
    from types import SimpleNamespace
    from gateway.fast_mode_control import end_refused_window

    runner, key, source = _tool_runner(monkeypatch)
    request_fast_mode(runner, key, source, "fast", 30)
    agent = SimpleNamespace(model="gpt-6-astra", _fast_mode_unavailable_models=set())
    assert end_refused_window(runner, key, agent) is False
    assert runner._resolve_session_service_tier(session_key=key) == "priority"

    agent._fast_mode_unavailable_models.add("gpt-6-astra")
    assert end_refused_window(runner, key, agent) is True
    assert runner._resolve_session_service_tier(session_key=key) is None
    assert runner._session_service_tier_expiry(key) == (0.0, 0.0)
    assert end_refused_window(runner, key, agent) is False  # nothing left to end


def test_named_custom_provider_decides_opt_in(monkeypatch):
    runner, key, source = _tool_runner(monkeypatch)
    seen = []
    monkeypatch.setattr("hermes_cli.models.fast_mode_route_ignored",
                        lambda model, provider, base: seen.append(provider) or False)
    assert request_fast_mode(runner, key, source, "fast", 10)["success"] is True
    assert seen == ["custom:openai-proxy"]


def test_confirmation_clock_is_portable(monkeypatch):
    import re
    import time
    from gateway.fast_mode_control import _clock
    monkeypatch.setattr(time, "localtime", lambda _s=None: time.struct_time((2026, 12, 3, 0, 5, 0, 3, 337, 0)))
    assert _clock(0) == "12:05 AM"
    monkeypatch.setattr(time, "localtime", lambda _s=None: time.struct_time((2026, 12, 3, 15, 7, 0, 3, 337, 0)))
    assert re.fullmatch(r"3:07 PM", _clock(0))


def test_live_turn_gets_the_ultrafast_overlay(monkeypatch):
    from types import SimpleNamespace
    runner, key, _source = _tool_runner(monkeypatch, ultrafast=True)
    agent = SimpleNamespace(model="gpt-6-astra", provider="openai-codex", base_url="https://chatgpt.com/backend-api/codex",
                            request_overrides={}, service_tier=None)
    monkeypatch.setattr(runner, "_live_agent_for_session_control", lambda _key: agent, raising=False)
    runner._apply_live_service_tier(key, "ultrafast")
    assert agent.request_overrides == {"service_tier": "ultrafast"}


def test_auto_detected_provider_still_gets_the_fast_overlay(monkeypatch):
    """``requested_provider: auto`` names no route; the resolved adapter decides Fast."""
    from types import SimpleNamespace
    runner = _make_runner()
    agent = SimpleNamespace(model="gpt-6-astra", provider="openai-codex", requested_provider="auto",
                            base_url="https://chatgpt.com/backend-api/codex", request_overrides={}, service_tier=None)
    monkeypatch.setattr(runner, "_live_agent_for_session_control", lambda _key: agent, raising=False)
    runner._apply_live_service_tier(runner._session_key_for_source(_make_source()), "priority")
    assert agent.request_overrides == {"service_tier": "priority"}


@pytest.mark.parametrize("minutes", [None, 0, -5, "soon", float("inf"), 1e308])
def test_minutes_required_unless_normal(monkeypatch, minutes):
    runner, key, source = _tool_runner(monkeypatch)
    assert "minutes is required" in request_fast_mode(runner, key, source, "fast", minutes)["error"]
    assert runner._resolve_session_service_tier(session_key=key) is None
    assert request_fast_mode(runner, key, source, "normal", None)["tier"] == "normal"


def test_tool_handler_refuses_outside_a_gateway_session(monkeypatch):
    from tools.fast_mode_tool import fast_mode_tool
    monkeypatch.setattr("tools.fast_mode_tool._live_runner", lambda: None)
    assert "messaging gateway chat" in json.loads(fast_mode_tool({"tier": "fast", "minutes": 5}))["error"]


@pytest.mark.parametrize("platform", ["api_server", "webhook", "local", "acp", "cron", "subagent"])
def test_tool_handler_refuses_non_messaging_sessions(monkeypatch, platform):
    from types import SimpleNamespace
    from gateway.session_context import scoped_session_key
    from tools.fast_mode_tool import fast_mode_tool
    runner = SimpleNamespace(_get_cached_session_source=lambda _key: SimpleNamespace(
        platform=SimpleNamespace(value=platform)))
    monkeypatch.setattr("tools.fast_mode_tool._live_runner", lambda: runner)
    called = []
    monkeypatch.setattr("gateway.fast_mode_control.request_fast_mode", lambda *a: called.append(a) or {})
    with scoped_session_key(f"agent:main:{platform}:dm:1"):
        assert "messaging gateway chat" in json.loads(fast_mode_tool({"tier": "fast", "minutes": 5}))["error"]
    assert not called


@pytest.mark.parametrize("engaged", [False, True])
def test_tool_handler_ignores_an_unbound_process_env_key(monkeypatch, engaged):
    from tools.fast_mode_tool import fast_mode_tool
    import gateway.session_context as sc
    monkeypatch.setattr(sc, "_session_context_engaged", engaged)
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:main:telegram:dm:other")
    lookups = []
    from types import SimpleNamespace
    runner = SimpleNamespace(_get_cached_session_source=lambda key: lookups.append(key))
    monkeypatch.setattr("tools.fast_mode_tool._live_runner", lambda: runner)
    assert "messaging gateway chat" in json.loads(fast_mode_tool({"tier": "fast", "minutes": 5}))["error"]
    assert lookups == []


def test_delegated_children_never_see_the_tool():
    from agent.subagents.toolsets import DELEGATE_BLOCKED_TOOLS, _blocked_toolsets_for_role
    assert "fast_mode" in DELEGATE_BLOCKED_TOOLS
    assert "fast_mode" in _blocked_toolsets_for_role("leaf")
    assert "fast_mode" in _blocked_toolsets_for_role("orchestrator")


def test_tool_is_only_in_chat_platform_bundles():
    from tools.toolsets import resolve_toolset
    assert "fast_mode" in resolve_toolset("hermes-telegram")
    assert "fast_mode" in resolve_toolset("hermes-slack")
    for name in ("hermes-cli", "hermes-cron", "hermes-api-server"):
        assert "fast_mode" not in resolve_toolset(name)


def test_plugin_platform_bundles_include_the_tool(monkeypatch):
    from gateway.platform_registry import platform_registry
    from tools.toolsets import _plugin_platform_bundle
    monkeypatch.setattr(platform_registry, "is_registered", lambda name: name == "examplechat")
    assert "fast_mode" in _plugin_platform_bundle("hermes-examplechat")
