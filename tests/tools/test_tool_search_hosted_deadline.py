"""A stalled hosted-connector leg must not hold up local tool_search results."""
import json
import threading
import time

from tools import tool_search as ts

MANAGE = {"type": "function", "function": {"name": "manage_connections", "description": "x", "parameters": {"type": "object", "properties": {}}}}


def test_stalled_hosted_leg_returns_local_results_fast(monkeypatch):
    release = threading.Event()

    def stalled(queries, connector_search=None, call=None):
        release.wait(10)
        return [[] for _ in queries], None

    monkeypatch.setattr(ts, "connector_entries_by_group", stalled)
    monkeypatch.setattr(ts, "HOSTED_LEG_DEADLINE_SECONDS", 0.2)
    started = time.monotonic()
    try:
        out = json.loads(ts.dispatch_tool_search({"queries": ["anything"]}, current_tool_defs=[MANAGE]))
    finally:
        release.set()
    assert time.monotonic() - started < 2
    assert out["connectors"]["status"] == "unavailable"


def test_fast_hosted_leg_unchanged(monkeypatch):
    monkeypatch.setattr(ts, "connector_entries_by_group", lambda q, connector_search=None, call=None: ([[] for _ in q], None))
    out = json.loads(ts.dispatch_tool_search({"queries": ["anything"]}, current_tool_defs=[MANAGE]))
    assert "connectors" not in out


def test_hosted_leg_runs_in_callers_context(monkeypatch):
    import contextvars

    marker = contextvars.ContextVar("marker", default="unset")
    seen = []

    def probe(queries, connector_search=None, call=None):
        seen.append((marker.get(), threading.current_thread().daemon))
        return [[] for _ in queries], None

    monkeypatch.setattr(ts, "connector_entries_by_group", probe)
    marker.set("profile-a")
    ts.dispatch_tool_search({"queries": ["anything"]}, current_tool_defs=[MANAGE])
    assert seen == [("profile-a", True)]
