"""Only the user's own /model lifts the quota billing-lane fence; internal swaps keep it."""

from unittest.mock import patch

import pytest


class _Result:
    success = True
    error_message = ""
    warning_message = ""
    new_model = "gpt-6.2-sol"
    target_provider = "custom:openai-proxy"
    base_url = "http://sol.invalid/v1"
    api_key = "k"
    api_mode = "chat_completions"


class _Agent:
    model = "claude-sonnet-5-5"
    provider = "custom:claude-proxy"
    base_url = ""
    api_key = ""

    def __init__(self):
        self.calls = []

    def switch_model(self, **kwargs):
        self.calls.append(kwargs)


@pytest.mark.parametrize("count_switch, lifts_fence", [(True, True), (False, False)])
def test_internal_swaps_keep_the_fence(count_switch, lifts_fence):
    from tui_gateway import server
    agent = _Agent()
    with (
        patch("hermes_cli.model_switch.resolve_persist_behavior", return_value=False),
        patch("hermes_cli.model_switch.switch_model", return_value=_Result()),
        patch("tui_gateway.server._emit"),
        patch("tui_gateway.server._restart_slash_worker"),
        patch("tui_gateway.server._session_info", return_value={}),
        patch("tui_gateway.server._persist_live_session_runtime"),
        patch("hermes_cli.observability.shared_metrics_events.record_model_switch"),
    ):
        server._apply_model_switch("sid", {"agent": agent, "session_key": "k"}, "gpt-6.2-sol",
                                   count_switch=count_switch)
    assert agent.calls[0]["user_override"] is lifts_fence


@pytest.mark.parametrize("config_model", ["claude-sonnet-5-5", "gpt-6.2-sol"])
def test_user_model_reset_lifts_the_fence(monkeypatch, config_model):
    """``/model reset`` is the user's own pick: it lifts the fence whether or not the live model differs."""
    from tui_gateway import server
    agent = _Agent()
    agent._quota_fence = object()
    monkeypatch.setattr(server, "_config_model_target", lambda: (config_model, ""))
    with (
        patch("hermes_cli.model_switch.resolve_persist_behavior", return_value=False),
        patch("hermes_cli.model_switch.switch_model", return_value=_Result()),
        patch("tui_gateway.server._emit"),
        patch("tui_gateway.server._restart_slash_worker"),
        patch("tui_gateway.server._session_info", return_value={}),
        patch("tui_gateway.server._persist_live_session_runtime"),
        patch("hermes_cli.observability.shared_metrics_events.record_model_switch"),
    ):
        server._apply_model_switch("sid", {"agent": agent, "session_key": "k"}, "reset")
    assert agent._quota_fence is None
