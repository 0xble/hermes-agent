"""A stalled hosted-connector leg must not hold up local tool_search results."""
import json
import threading
import time

import pytest

import tools.deferral as ts
from tools.connectors import search_gate

MANAGE = {"type": "function", "function": {"name": "manage_connections", "description": "x", "parameters": {"type": "object", "properties": {}}}}


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch):
    search_gate.reset()
    monkeypatch.setattr(
        search_gate,
        "read_connected_count",
        lambda call=None: search_gate.note_connector_rows([{"connected": True}], invalidate=False),
    )
    yield
    search_gate.reset()


def test_stalled_hosted_leg_returns_local_results_fast(monkeypatch):
    release = threading.Event()

    def stalled(queries, connector_search=None, call=None):
        release.wait(10)
        return [ts.ConnectorGroup() for _ in queries], None

    monkeypatch.setattr(ts, "search_connectors", stalled)
    monkeypatch.setattr(ts, "HOSTED_LEG_DEADLINE_SECONDS", 0.2)
    started = time.monotonic()
    try:
        out = json.loads(ts.dispatch_tool_search({"queries": ["anything"]}, current_tool_defs=[MANAGE]))
    finally:
        release.set()
    assert time.monotonic() - started < 2
    assert out["connectors"]["status"] == "unavailable"


def test_fast_hosted_leg_unchanged(monkeypatch):
    monkeypatch.setattr(ts, "search_connectors", lambda q, connector_search=None, call=None: ([ts.ConnectorGroup() for _ in q], None))
    out = json.loads(ts.dispatch_tool_search({"queries": ["anything"]}, current_tool_defs=[MANAGE]))
    assert "connectors" not in out


def test_hosted_leg_runs_in_callers_context(monkeypatch):
    import contextvars

    marker = contextvars.ContextVar("marker", default="unset")
    seen = []

    def probe(queries, connector_search=None, call=None):
        seen.append((marker.get(), threading.current_thread().daemon))
        return [ts.ConnectorGroup() for _ in queries], None

    monkeypatch.setattr(ts, "search_connectors", probe)
    marker.set("profile-a")
    ts.dispatch_tool_search({"queries": ["anything"]}, current_tool_defs=[MANAGE])
    assert seen == [("profile-a", True)]
