"""Delegated browser work goes only to vision-capable models, and the post-card vision refusal says what to do."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools.delegate_tool_toolsets import _grants_browser_tools, gate_browser_on_vision

BROWSER = ["terminal", "browser"]


def _gate(requested, verdict, toolsets=None, disabled=None):
    with patch("agent.image_routing._lookup_supports_vision", return_value=verdict):
        return gate_browser_on_vision(list(toolsets or BROWSER), list(disabled or []), requested,
                                      provider="p", model="m")


def test_vision_capable_child_keeps_the_browser():
    assert _gate(None, True) == (BROWSER, [])


def test_unknown_capability_keeps_the_browser():
    assert _gate(None, None) == (BROWSER, [])


def test_text_only_child_loses_an_inherited_browser():
    toolsets, disabled = _gate(None, False)
    assert toolsets == ["terminal"] and "browser" in disabled


def test_text_only_child_asked_for_the_browser_fails_loudly():
    with pytest.raises(ValueError, match="vision-capable"):
        _gate(["browser"], False)


def test_child_without_browser_tools_is_not_gated():
    assert _gate(["file"], False, toolsets=["file"]) == (["file"], [])
    assert not _grants_browser_tools(["browser"], ["browser"])


def test_build_child_agent_refuses_a_text_only_browser_child():
    from tools import delegate_tool as dt
    parent = SimpleNamespace(model="text-model", provider="custom", requested_provider="custom",
                             base_url="https://x.invalid/v1", api_mode="chat_completions", capabilities={},
                             fallback_model=None, request_overrides={}, reasoning_config=None, acp_args=[],
                             enabled_toolsets=["terminal", "browser"], disabled_toolsets=[], api_key="k")
    with patch("agent.image_routing._lookup_supports_vision", return_value=False), \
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
