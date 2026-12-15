"""Delegated browser work goes only to vision-capable models, and the post-card vision refusal says what to do."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

BROWSER = ["terminal", "browser"]


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("collision", ["endpoint", "legacy"])
def test_browser_vision_is_bound_to_the_resolved_route(collision, fallback):
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = _cfg(m=True)
    if collision == "endpoint":
        cfg["model"] = {"default": "chat", "provider": "custom", "supports_vision": True,
                        "base_url": "https://proxy.invalid/A"}
        route = {"provider": "custom", "model": "chat", "base_url": "https://proxy.invalid/B"}
    else:
        cfg["custom_providers"] = [{"name": "deepseek", "base_url": "https://legacy.invalid",
                                    "models": {"chat": {"supports_vision": True}}}]
        cfg["model_overrides"] = {"deepseek": {"chat": {"supports_vision": False}}}
        route = {"provider": "deepseek", "model": "chat"}
    if fallback:
        assert _gate(None, fallbacks=[route], cfg=cfg)[2] is None
    else:
        with patch("hermes_cli.config.load_config_readonly", return_value=cfg), pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None, **route)


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("child_url, sees", [("https://proxy.invalid/A", False), ("https://proxy.invalid/B", True)])
def test_main_vision_flag_follows_the_alias_resolved_endpoint(child_url, sees, fallback):
    cfg = {"model": {"default": "fast", "provider": "custom", "base_url": "https://proxy.invalid/A",
                     "supports_vision": True},
           "model_aliases": {"fast": {"model": "chat", "provider": "custom", "base_url": "https://proxy.invalid/B"}}}
    _assert_route_sees(cfg, {"provider": "custom", "model": "chat", "base_url": child_url}, sees, fallback)


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("child_url, sees", [("https://proxy.invalid/A", False), ("https://proxy.invalid/B", True)])
def test_provider_entry_capabilities_apply_only_at_its_own_endpoint(child_url, sees, fallback):
    cfg = {"model": {"default": "chat", "provider": "custom", "base_url": "https://proxy.invalid/A"},
           "providers": {"custom": {"base_url": "https://proxy.invalid/B", "models": {"chat": {"supports_vision": True}}}}}
    _assert_route_sees(cfg, {"provider": "custom", "model": "chat", "base_url": child_url}, sees, fallback)


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("child_url, sees", [("https://proxy.invalid/A", False), ("https://proxy.invalid/B", True)])
def test_provider_switching_alias_without_a_url_runs_at_the_new_providers_endpoint(child_url, sees, fallback):
    cfg = {"model": {"default": "fast", "provider": "a", "base_url": "https://proxy.invalid/A", "supports_vision": True},
           "model_aliases": {"fast": {"model": "chat", "provider": "b"}},
           "providers": {"b": {"base_url": "https://proxy.invalid/B"}}}
    _assert_route_sees(cfg, {"provider": "b", "model": "chat", "base_url": child_url}, sees, fallback)


def _assert_route_sees(cfg, route, sees, fallback):
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        if fallback:
            primary = {"provider": "p", "model": "m"}
            cfg.setdefault("providers", {})["p"] = {"models": {"m": {"supports_vision": True}}}
            kept = gate_browser_on_vision(list(BROWSER), [], None, [route], **primary)[2]
            assert kept == ([route] if sees else None)
        elif sees:
            assert gate_browser_on_vision(list(BROWSER), [], ["browser"], None, **route)[1] == []
        else:
            with pytest.raises(ValueError, match="vision-capable"):
                gate_browser_on_vision(list(BROWSER), [], ["browser"], None, **route)


def test_same_endpoint_can_use_the_main_vision_flag():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"default": "chat", "provider": "custom", "supports_vision": True,
                     "base_url": "https://proxy.invalid/A"}}
    route = {"provider": "custom", "model": "chat", "base_url": "https://PROXY.invalid/A/"}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        assert gate_browser_on_vision(list(BROWSER), [], ["browser"], [route], **route) == (BROWSER, [], [route])


def _cfg(main_vision=None, provider="p", **models):
    """Config with real per-model capability overrides (no lookup mocking): models maps name -> supports_vision
    on ``provider`` (the main route's provider too)."""
    model = {"model": "main-model", "provider": provider}
    if main_vision is not None:
        model["supports_vision"] = main_vision
    return {"model": model, "providers": {provider: {"models": {m: {"supports_vision": v} for m, v in models.items()}}}}


def _gate(requested, toolsets=None, disabled=None, fallbacks=None, model="m", cfg=None):
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg or _cfg(m=True)):
        return gate_browser_on_vision(list(toolsets or BROWSER), list(disabled or []), requested, fallbacks,
                                      provider="p", model=model)


def test_vision_capable_child_keeps_the_browser():
    assert _gate(None, cfg=_cfg(m=True)) == (BROWSER, [], None)


def test_unknown_capability_cannot_inherit_or_request_the_browser():
    assert _gate(None, cfg=_cfg()) == (["terminal"], ["browser"], None)
    with pytest.raises(ValueError, match="vision-capable"):
        _gate(["browser"], cfg=_cfg())


def test_unknown_fallback_cannot_receive_browser_tools():
    assert _gate(None, fallbacks=[{"provider": "p", "model": "unknown"}], cfg=_cfg(m=True))[2] is None


def test_text_only_child_loses_an_inherited_browser():
    toolsets, disabled, _ = _gate(None, cfg=_cfg(m=False))
    assert toolsets == ["terminal"] and "browser" in disabled


def test_text_only_child_asked_for_the_browser_fails_loudly():
    with pytest.raises(ValueError, match="vision-capable"):
        _gate(["browser"], cfg=_cfg(m=False))


def test_explicit_browser_request_fails_even_when_the_parent_grant_was_stripped():
    with pytest.raises(ValueError, match="vision-capable"):
        _gate(["browser"], toolsets=["terminal"], cfg=_cfg(m=False))


def test_child_without_browser_tools_is_not_gated():
    assert _gate(["file"], toolsets=["file"], cfg=_cfg(m=False)) == (["file"], [], None)
    from tools.delegate_tool_toolsets import _grants_browser_tools
    assert not _grants_browser_tools(["browser"], ["browser"])


def test_all_selector_counts_as_browser_access_for_a_text_only_child():
    for selector in ("all", "*"):
        toolsets, disabled, _ = _gate(None, toolsets=[selector], cfg=_cfg(m=False))
        assert "browser" in disabled


def test_main_model_vision_flag_does_not_cover_a_different_child_model():
    cfg = _cfg(main_vision=True, textonly=False)
    toolsets, disabled, _ = _gate(None, model="textonly", cfg=cfg)
    assert "browser" in disabled
    assert _gate(None, model="main-model", cfg=cfg) == (BROWSER, [], None)


def _two_provider_cfg():
    """Same model name 'chat' on providers a (main, blanket vision flag) and b (explicitly text-only)."""
    return {"model": {"model": "chat", "provider": "a", "supports_vision": True},
            "providers": {"b": {"models": {"chat": {"supports_vision": False}}}}}


def test_main_flag_does_not_cover_the_same_model_name_on_another_provider():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    with patch("hermes_cli.config.load_config_readonly", return_value=_two_provider_cfg()):
        assert gate_browser_on_vision(list(BROWSER), [], None, None, provider="a", model="chat")[1] == []
        _, disabled, _ = gate_browser_on_vision(list(BROWSER), [], None, None, provider="b", model="chat")
        assert "browser" in disabled
        with pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None, provider="b", model="chat")


def test_main_flag_with_no_named_main_provider_does_not_cover_another_providers_text_only_model():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"default": "chat", "supports_vision": True},
           "providers": {"b": {"models": {"chat": {"supports_vision": False}}}}}
    cfg["providers"]["c"] = {"models": {"chat": {"supports_vision": True}}}
    fallbacks = [{"provider": "b", "model": "chat"}]
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        _, disabled, _ = gate_browser_on_vision(list(BROWSER), [], None, None, provider="b", model="chat")
        assert "browser" in disabled
        _, _, kept = gate_browser_on_vision(list(BROWSER), [], None, fallbacks, provider="c", model="chat")
    assert kept is None


def test_inherited_text_only_route_configured_by_alias_loses_the_browser():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"default": "fast", "provider": "p", "supports_vision": False},
           "model_aliases": {"fast": {"model": "real-id", "provider": "p"}}}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        _, disabled, _ = gate_browser_on_vision(list(BROWSER), [], None, None, provider="p", model="real-id")
        assert "browser" in disabled
        with pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None, provider="p", model="real-id")


def test_main_flag_on_the_generic_custom_transport_does_not_cover_a_named_custom_backend():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"model": "chat", "provider": "custom", "supports_vision": True},
           "providers": {"b": {"models": {"chat": {"supports_vision": False}}}}}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        with pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None,
                                   provider="custom", model="chat", requested_provider="custom:b")


def test_alias_retargeted_main_route_does_not_read_the_stale_provider_override():
    cfg = {"model": {"default": "fast", "provider": "a"},
           "model_aliases": {"fast": {"model": "chat", "provider": "b"}},
           "providers": {"a": {"models": {"chat": {"supports_vision": False}}}}}
    from agent.image_routing import _supports_vision_override
    from tools.delegate_tool_toolsets import _child_vision_cfg
    # B has no override of its own: A's must not decide for B (the lookup falls through to B's catalog).
    assert _supports_vision_override(_child_vision_cfg(cfg, "b", "chat"), "b", "chat") is None


def test_same_model_name_text_only_fallback_on_another_provider_is_dropped():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    fallbacks = [{"provider": "b", "model": "chat"}, {"provider": "a", "model": "chat"}]
    with patch("hermes_cli.config.load_config_readonly", return_value=_two_provider_cfg()):
        _, _, kept = gate_browser_on_vision(list(BROWSER), [], None, fallbacks, provider="a", model="chat")
    assert kept == [{"provider": "a", "model": "chat"}]


def test_text_only_fallback_routes_are_dropped_from_a_browser_child():
    fallbacks = [{"provider": "p", "model": "blind"}, {"provider": "p", "model": "unknown"},
                 {"provider": "p", "model": "sighted"}]
    cfg = _cfg(m=True, blind=False, sighted=True)
    _, _, kept = _gate(None, fallbacks=fallbacks, cfg=cfg)
    assert [f["model"] for f in kept] == ["sighted"]
    _, _, all_blind = _gate(None, fallbacks=[fallbacks[0]], cfg=cfg)
    assert all_blind is None


def test_progress_events_advertise_the_post_gate_toolsets():
    from tools import delegate_tool as dt
    relay = SimpleNamespace(toolsets=["terminal", "browser"])
    parent = SimpleNamespace(model="text-model", provider="custom", requested_provider="custom",
                             base_url="https://x.invalid/v1", api_mode="chat_completions", capabilities={},
                             fallback_model=None, request_overrides={}, reasoning_config=None, acp_args=[],
                             enabled_toolsets=["terminal", "browser"], disabled_toolsets=[], api_key="k")
    with patch("hermes_cli.config.load_config_readonly", return_value=_cfg(provider="custom", **{"text-model": False})), \
         patch.object(dt, "_build_child_progress_callback", return_value=relay), \
         patch("run_agent.AIAgent", side_effect=RuntimeError("stop after gate")), \
         pytest.raises(RuntimeError, match="stop after gate"):
        dt._build_child_agent(task_index=0, goal="g", context=None, toolsets=None, model=None,
                              max_iterations=2, task_count=1, parent_agent=parent)
    assert "browser" not in relay.toolsets


def test_build_child_agent_refuses_a_text_only_browser_child():
    from tools import delegate_tool as dt
    parent = SimpleNamespace(model="text-model", provider="custom", requested_provider="custom",
                             base_url="https://x.invalid/v1", api_mode="chat_completions", capabilities={},
                             fallback_model=None, request_overrides={}, reasoning_config=None, acp_args=[],
                             enabled_toolsets=["terminal", "browser"], disabled_toolsets=[], api_key="k")
    with patch("hermes_cli.config.load_config_readonly", return_value=_cfg(provider="custom", **{"text-model": False})), \
         pytest.raises(ValueError, match="vision-capable"):
        dt._build_child_agent(task_index=0, goal="g", context=None, toolsets=["browser"], model=None,
                              max_iterations=2, task_count=1, parent_agent=parent)


def test_post_card_vision_refusal_names_the_next_step():
    from agent import redact
    from tools.browser_tool_vision import blocked_protected_date_pixels
    redact.register_vault_card_component("cvc", "9876", tab="t1", origin="https://m.test")
    try:
        with patch("tools.browser_tool._last_session_key", side_effect=lambda t: t):
            out = json.loads(blocked_protected_date_pixels("t1"))
    finally:
        redact.clear_vault_redaction_values()
    assert out["success"] is False and out["error_type"] == "pixels_refused_after_card_entry"
    assert "do not retry" in out["error"] and "browser_snapshot" in out["next"]
    assert "subagent" in out["error"] and "browser_handoff" in out["error"]


def test_auto_requested_provider_uses_the_resolved_provider_for_the_main_flag():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"model": "chat", "supports_vision": False}}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg), \
         patch("agent.image_routing._runtime_main", side_effect=lambda k: "p" if k == "provider" else ""):
        with pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None,
                                   provider="p", model="chat", requested_provider="auto")


def test_named_custom_backend_reads_its_own_model_overrides():
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"model": "other", "provider": "custom"},
           "model_overrides": {"custom:b": {"chat": {"supports_vision": False}}}}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        with pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None,
                                   provider="custom", model="chat", requested_provider="custom:b")


def test_generic_custom_fallback_is_checked_under_its_own_identity_not_the_live_parents():
    from agent.image_routing import _runtime_main  # noqa: F401
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"model": "other", "provider": "p"},
           "providers": {"p": {"models": {"ok": {"supports_vision": True}}},
                         "b": {"models": {"chat": {"supports_vision": True}}},
                         "custom": {"models": {"chat": {"supports_vision": False}}}}}
    runtime = {"provider": "custom", "model": "chat", "requested_provider": "custom:b"}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg), \
         patch("agent.image_routing._runtime_main", side_effect=lambda k: runtime.get(k, "")):
        _, _, kept = gate_browser_on_vision(list(BROWSER), [], None, [{"provider": "custom", "model": "chat"}],
                                            provider="p", model="ok")
    assert kept is None


@pytest.mark.parametrize("main_provider", ["custom", "deepseek"])
def test_named_backend_does_not_borrow_transport_or_builtin_vision(main_provider):
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"default": "chat", "provider": main_provider, "supports_vision": True},
           "providers": {"custom": {"models": {"chat": {"supports_vision": True}}}},
           "model_overrides": {"custom:deepseek": {"chat": {"supports_vision": False}}}}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg):
        with pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None,
                                   provider="custom", model="chat", requested_provider="custom:deepseek")


@pytest.mark.parametrize("configured", ["auto", ""])
@pytest.mark.parametrize("resolved, requested", [("p", "auto"), ("custom", "custom:b")])
def test_auto_main_uses_live_backend_for_vision(configured, resolved, requested):
    from tools.delegate_tool_toolsets import gate_browser_on_vision
    cfg = {"model": {"default": "chat", "supports_vision": False}}
    if configured:
        cfg["model"]["provider"] = configured
    runtime = {"provider": resolved, "requested_provider": requested, "model": "chat"}
    with patch("hermes_cli.config.load_config_readonly", return_value=cfg), \
         patch("agent.image_routing._runtime_main", side_effect=lambda key: runtime.get(key, "")):
        with pytest.raises(ValueError, match="vision-capable"):
            gate_browser_on_vision(list(BROWSER), [], ["browser"], None,
                                   provider=resolved, model="chat", requested_provider=requested)


@pytest.mark.parametrize("main_sees, entry_sees", [(True, False), (False, True)])
def test_fallback_without_a_url_is_judged_at_its_provider_entrys_endpoint(main_sees, entry_sees):
    cfg = {"model": {"default": "chat", "provider": "acme-relay", "base_url": "https://proxy.invalid/A",
                     "supports_vision": main_sees},
           "providers": {"acme-relay": {"base_url": "https://proxy.invalid/B",
                                        "models": {"chat": {"supports_vision": entry_sees}}}}}
    _assert_route_sees(cfg, {"provider": "acme-relay", "model": "chat"}, entry_sees, fallback=True)


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("child_url, sees", [("https://proxy.invalid/A", False), ("https://proxy.invalid/B", True)])
def test_catalog_alias_of_a_stripped_entry_cannot_grant_vision(child_url, sees, fallback):
    cfg = {"model": {"default": "deepseek-flash", "provider": "acme-relay", "base_url": "https://proxy.invalid/A"},
           "providers": {"acme-relay": {"base_url": "https://proxy.invalid/B", "catalog_provider": "deepseek"}}}
    _assert_route_sees(cfg, {"provider": "acme-relay", "model": "deepseek-flash", "base_url": child_url}, sees, fallback)



@pytest.mark.parametrize("main_sees", [False, True])
@pytest.mark.parametrize("provider, main_url", [("openrouter", "https://openrouter.ai/api/v1"),
                                                ("custom", "https://proxy.invalid/A")])
def test_urlless_fallback_on_a_dedicated_branch_needs_endpoint_independent_vision(provider, main_url, main_sees):
    # A dedicated branch picks its endpoint at call time (pool row, env override, the custom resolver's own entry
    # pick), so neither the main flag nor the providers: entry may vouch for it, in either direction.
    cfg = {"model": {"default": "chat", "provider": provider, "base_url": main_url, "supports_vision": main_sees},
           "providers": {provider: {"base_url": "https://proxy.invalid/B",
                                    "models": {"chat": {"supports_vision": not main_sees}}}}}
    _assert_route_sees(cfg, {"provider": provider, "model": "chat"}, False, fallback=True)


@pytest.mark.parametrize("denial", ["main", "entry"])
@pytest.mark.parametrize("provider, main_url", [("openrouter", "https://openrouter.ai/api/v1"),
                                                ("custom", "https://proxy.invalid/A")])
def test_text_only_declaration_still_denies_a_urlless_fallback_on_a_dedicated_branch(provider, main_url, denial):
    # The endpoint is unknown, so it may be the declared text-only one: positive lower-priority metadata
    # (a model_overrides default the catalog lookup returns) must not re-grant the browser.
    cfg = {"model": {"default": "chat", "provider": provider, "base_url": main_url},
           "providers": {provider: {"base_url": "https://proxy.invalid/B"}},
           "model_overrides": {provider: {"_default": {"supports_vision": True}}}}
    if denial == "main":
        cfg["model"]["supports_vision"] = False
    else:
        cfg["providers"][provider]["models"] = {"chat": {"supports_vision": False}}
    _assert_route_sees(cfg, {"provider": provider, "model": "chat"}, False, fallback=True)


@pytest.mark.parametrize("denial", ["main", "entry", "override"])
@pytest.mark.parametrize("spelled, canonical", [("codex", "openai-codex"), ("openai-codex", "codex")])
def test_text_only_declaration_binds_across_a_dedicated_branch_alias(spelled, canonical, denial):
    # ``codex`` runs on the openai-codex branch, so a denial under either spelling describes the same route.
    cfg = {"model": {"default": "chat", "provider": canonical},
           "providers": {canonical: {}},
           "model_overrides": {spelled: {"gpt-5.4": {"supports_vision": True}},
                               canonical: {"gpt-5.4": {"supports_vision": True}}}}
    if denial == "main":
        cfg["model"].update(default="gpt-5.4", supports_vision=False)
    elif denial == "entry":
        cfg["providers"][canonical]["models"] = {"gpt-5.4": {"supports_vision": False}}
    else:
        cfg["model_overrides"][canonical] = {"GPT-5.4": {"supports_vision": False}}
    _assert_route_sees(cfg, {"provider": spelled, "model": "gpt-5.4"}, False, fallback=True)


def test_codex_picker_variant_respects_the_wire_models_text_only_override():
    cfg = {"model_overrides": {"codex": {"gpt-5.6-sol": {"supports_vision": False}},
                               "openai-codex": {"gpt-5.6-sol": {"supports_vision": True}}}}
    _assert_route_sees(cfg, {"provider": "openai-codex", "model": "gpt-5.6-sol-900k"}, False, fallback=True)


@pytest.mark.parametrize("slug", ["openai/gpt-5.6-sol-900k", "openai:gpt-5.6-sol", "openai-codex/gpt-5.6-sol"])
def test_vendor_prefixed_fallback_respects_the_wire_models_text_only_override(slug):
    cfg = {"model_overrides": {"openai-codex": {"_default": {"supports_vision": True}}}}
    route = {"provider": "openai-codex", "model": slug}
    with patch("agent.models_dev.get_model_capabilities", return_value=SimpleNamespace(supports_vision=True)):
        _assert_route_sees(cfg, route, True, fallback=True)
        cfg["model_overrides"]["codex"] = {"gpt-5.6-sol": {"supports_vision": False}}
        _assert_route_sees(cfg, route, False, fallback=True)


def test_another_dedicated_branch_denial_does_not_deny_an_unrelated_fallback():
    # Only spellings of the same branch collapse: openrouter's text-only declaration says nothing about Codex.
    cfg = {"model": {"default": "gpt-5.4", "provider": "openrouter", "supports_vision": False},
           "providers": {"openrouter": {"models": {"gpt-5.4": {"supports_vision": False}}}},
           "model_overrides": {"codex": {"gpt-5.4": {"supports_vision": True}}}}
    _assert_route_sees(cfg, {"provider": "codex", "model": "gpt-5.4"}, True, fallback=True)
