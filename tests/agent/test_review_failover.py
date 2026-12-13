"""Exercise the reviewer constructors and real fallback binding, without provider traffic."""
import json
from contextlib import closing

import pytest

from agent.background_review import build_cache_parity_fork
from agent.error_classifier import FailoverReason
from agent.review_engine import _load_review_credentials_cfg
from run_agent import AIAgent
from tools.delegate_tool import _build_child_agent, _route_overrides
from tools.delegate_tool_routes import route_for_config


@pytest.mark.parametrize("task", ["review", "background_review"])
@pytest.mark.parametrize("enabled", [True, False])
def test_review_owns_failover(tmp_path, monkeypatch, task, enabled):
    def offline(*args, **kwargs):
        raise AssertionError("no network during review routing")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("socket.socket.connect", offline)
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda **kw: [])
    monkeypatch.setattr("agent.model_metadata._probe_local_context_length", lambda *a, **kw: 128000)
    spare = dict(provider="custom:claude-proxy", model="claude-opus-5-5", reasoning_effort="medium")
    cfg = dict(provider="custom:openai-proxy", model="gpt-6.3-astra", reasoning_effort="high",
               fallback_chain=[spare] if enabled else [])
    providers = {
        "openai-proxy": dict(api="http://127.0.0.1:9/v1", api_key="primary-fixture", api_mode="codex_responses"),
        "claude-proxy": dict(api="http://127.0.0.1:9", api_key="spare-fixture", api_mode="anthropic_messages"),
    }
    (tmp_path / "config.yaml").write_text(json.dumps({"providers": providers, "auxiliary": {task: cfg}}))
    with closing(AIAgent(provider="custom", model="parent", base_url="https://parent.invalid/v1",
                         api_key="parent-fixture", fallback_model=dict(spare, model="unrelated"),
                         quiet_mode=True, skip_memory=True, skip_context_files=True)) as parent:
        if task == "review":
            review = _load_review_credentials_cfg()
            assert review is not None
            route = route_for_config(review, parent)
            child = _build_child_agent(0, "review", None, [], route.creds["model"], 2, 1, parent,
                                       **_route_overrides(route))
        else:
            child, _, _ = build_cache_parity_fork(parent, cfg, max_iterations=2)
        with closing(child):
            assert child.model == cfg["model"]
            assert child.api_mode == "codex_responses"
            assert child.api_key == "primary-fixture"
            assert child.reasoning_config["effort"] == "high"
            assert child._try_activate_fallback(FailoverReason.overloaded) is enabled
            if enabled:
                assert child.model == spare["model"]
                assert child.api_mode == "anthropic_messages"
                assert child.api_key == "spare-fixture"
                assert child.reasoning_config["effort"] == "medium"
            else:
                assert child.model == cfg["model"]
            assert parent.model == "parent"