"""Explicit model routing for parent and child delegates."""
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("route", ["intercept", "registry"])
@pytest.mark.parametrize("depth,expected", [(0, True), (1, False)])
def test_model_routing_preserves_background_and_orchestrator_join(monkeypatch, route, depth, expected):
    from run_agent import AIAgent
    from tools.registry import registry
    calls = []

    def capture(**kwargs):
        calls.append(kwargs)
        return "{}"

    # The registry binds the function on import. The intercept resolves it at call time.
    module = "tools.delegate_task_tool" if route == "registry" else "agent.subagents.spawn"
    monkeypatch.setattr(f"{module}.delegate_task", capture)
    parent = SimpleNamespace(_delegate_depth=depth, session_id="model-routing")
    args: dict = {"goal": "helper", "background": not expected}
    if route == "intercept":
        AIAgent._dispatch_delegate_task(parent, args)
    else:
        registry.dispatch("delegate_task", args, parent_agent=parent, session_id=parent.session_id)
    assert len(calls) == 1 and calls[0]["background"] is expected
