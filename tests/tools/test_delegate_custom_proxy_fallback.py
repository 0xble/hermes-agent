"""A delegated child on one named custom proxy provider and its fallback to another on the same endpoint.

Both providers are ``custom:<name>`` entries pointing at one loopback endpoint, the shape of a local
API proxy that serves several model families. The child is built by the production delegate
constructor and the fallback step resolves the second provider through the real resolver. A child
that owns its chain must bind the second provider. A model-pinned child must stay on its model, and
that policy refusal must not be reported or cached as an unconfigured provider.
"""

import logging
from typing import Any
from unittest.mock import patch

import pytest

from agent.chat_completion_helpers import try_activate_fallback
from agent.error_classifier import FailoverReason
from tests.tools.test_delegate import _make_mock_parent
from agent.subagents.spawn import _build_child_agent

URL = "http://127.0.0.1:9/v1"  # never contacted: binding a route makes no request
PRIMARY = "gpt-6.2-astra"
FALLBACK = "claude-opus-5-5"
LOGGER = "agent.chat_completion_helpers"


@pytest.fixture(autouse=True)
def _proxy_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text(
        "providers:\n"
        f"  openai-proxy:\n    api: {URL}\n    api_key: fixture\n    api_mode: chat_completions\n"
        f"  claude-proxy:\n    api: {URL}\n    api_key: fixture\n    api_mode: chat_completions\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))


def _child(routing_cfg, parent_chain=None):
    parent = _make_mock_parent()
    parent._fallback_chain = parent_chain
    with patch("agent.subagents.config._load_config", return_value={}):
        child: Any = _build_child_agent(
            task_index=0, goal="say hello", context=None, toolsets=[], model=PRIMARY,
            max_iterations=2, parent_agent=parent, task_count=1,
            override_provider="custom:openai-proxy", override_base_url=URL,
            override_api_key="fixture", override_api_mode="chat_completions",
            routing_cfg=routing_cfg,
        )
    return child


def _fail_over(child, reason=FailoverReason.server_error):
    try:
        return try_activate_fallback(child, reason)
    finally:
        child.close()


def test_child_with_owned_chain_falls_back_to_second_custom_provider(caplog):
    chain = [{"provider": "custom:claude-proxy", "model": FALLBACK}]
    child = _child({"model": PRIMARY, "fallback_providers": chain})
    caplog.set_level(logging.INFO, logger=LOGGER)

    assert _fail_over(child) is True

    assert (child.provider, child.model) == ("custom:claude-proxy", FALLBACK)
    assert "provider not configured" not in caplog.text
    assert f"Fallback activated: {PRIMARY} \u2192 {FALLBACK} (custom:claude-proxy)" in caplog.text


def test_pinned_child_skips_cross_model_route_as_policy(caplog):
    """The reviewer shape: a model-pinned child that inherits a parent chain under the billing opt-in."""
    child = _child({"model": PRIMARY, "allow_billing_fallback": True},
                   [{"provider": "custom:claude-proxy", "model": FALLBACK}])
    assert child._pinned_fallback_model == PRIMARY
    caplog.set_level(logging.INFO, logger=LOGGER)

    assert _fail_over(child) is False

    assert (child.provider, child.model) == ("custom:openai-proxy", PRIMARY)
    assert "provider not configured" not in caplog.text
    assert f"Fallback to custom:claude-proxy/{FALLBACK} skipped: session pinned to {PRIMARY}" in caplog.text
    assert not getattr(child, "_unavailable_fallback_keys", set())


def test_pinned_child_still_falls_back_to_second_provider_on_billing(caplog):
    child = _child({"model": PRIMARY, "allow_billing_fallback": True},
                   [{"provider": "custom:claude-proxy", "model": FALLBACK}])
    caplog.set_level(logging.INFO, logger=LOGGER)

    assert _fail_over(child, FailoverReason.billing) is True

    assert (child.provider, child.model) == ("custom:claude-proxy", FALLBACK)
    assert "provider not configured" not in caplog.text
