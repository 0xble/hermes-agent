"""tool_search skips the hosted connector search when it cannot help, and searches again as soon
as a connection or the gateway changes."""
import json
import threading
import time

import pytest

from tools import tool_search as ts
from tools.connectors import search_gate

MANAGE = {"type": "function", "function": {"name": "manage_connections", "description": "x",
                                           "parameters": {"type": "object", "properties": {}}}}
GMAIL_HITS = ([["gmail"]], None)


@pytest.fixture(autouse=True)
def _fresh_gate():
    search_gate.reset()
    yield
    search_gate.reset()


class Gateway:
    """The real-leg seams: the connected-app count read and the hosted search."""

    def __init__(self, monkeypatch, connected=0, failure=None):
        self.connected, self.failure = connected, failure
        self.count_reads = self.searches = 0
        monkeypatch.setattr(search_gate, "read_connected_count", self._count)
        monkeypatch.setattr(ts, "connector_entries_by_group", self._search)

    def _count(self, call=None):
        self.count_reads += 1
        return search_gate.note_connector_rows([{"connector": f"app{i}", "connected": True}
                                                for i in range(self.connected)])

    def _search(self, queries, connector_search=None, call=None):
        self.searches += 1
        return [[] for _ in queries], self.failure


def _search():
    return json.loads(ts.dispatch_tool_search({"queries": ["send gmail"]}, current_tool_defs=[MANAGE]))


def test_no_connected_app_skips_the_search_and_reads_the_count_once(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    for _ in range(3):
        assert "connectors" not in _search()
    assert (gw.count_reads, gw.searches) == (1, 0)


def test_connecting_an_app_searches_on_the_next_call(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    _search()
    gw.connected = 1
    search_gate.forget_connected_count()  # what manage_connections does on any hosted action
    _search()
    assert (gw.count_reads, gw.searches) == (2, 1)


def test_manage_connections_action_forgets_the_count(monkeypatch):
    from tools.connectors.managed import run_managed_action

    search_gate.note_connector_rows([])
    assert search_gate.skip_reason() == search_gate.NONE_CONNECTED
    run_managed_action("status", [], {}, client_factory=lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    assert search_gate.skip_reason() is None


def test_status_read_refreshes_the_count():
    from tools.connectors.managed import _status_result

    class Client:
        def list_connectors(self, **_):
            return [{"connector": "gmail", "connected": True}]

    search_gate.note_connector_rows([])
    try:
        _status_result(Client(), [])
    except Exception:
        pass  # the account detail after the list is not under test
    assert search_gate.skip_reason() is None and not search_gate.needs_count()


def test_unknown_count_never_skips(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    monkeypatch.setattr(search_gate, "read_connected_count", lambda call=None: None)
    _search()
    assert gw.searches == 1


def test_unreachable_gateway_opens_the_breaker_then_probes_after_cooldown(monkeypatch):
    gw = Gateway(monkeypatch, connected=2, failure="unreachable")
    assert _search()["connectors"]["reason"] == "unreachable"
    started = time.monotonic()
    out = _search()
    assert time.monotonic() - started < 0.5
    assert out["connectors"]["reason"] == "unreachable"  # the model still learns hosted is down
    assert gw.searches == 1
    monkeypatch.setattr(search_gate, "BREAKER_COOLDOWN_SECONDS", 0.0)
    gw.failure = None
    assert "connectors" not in _search()  # the probe after cooldown succeeds and closes it
    assert gw.searches == 2


def test_a_slow_connected_search_is_cut_at_the_deadline(monkeypatch):
    release = threading.Event()
    gw = Gateway(monkeypatch, connected=1)

    def stalled(queries, connector_search=None, call=None):
        gw.searches += 1
        release.wait(10)
        return [[] for _ in queries], None

    monkeypatch.setattr(ts, "connector_entries_by_group", stalled)
    monkeypatch.setattr(ts, "HOSTED_LEG_DEADLINE_SECONDS", 0.2)
    started = time.monotonic()
    try:
        out = _search()
    finally:
        release.set()
    assert time.monotonic() - started < 1.5
    assert out["connectors"]["status"] == "unavailable"
    # A stalled gateway opens the breaker, so the next call does not wait out the deadline again.
    assert search_gate.skip_reason() == search_gate.BREAKER_OPEN
    _search()
    assert gw.searches == 1


def test_hosted_leg_runs_while_the_local_catalog_builds(monkeypatch):
    order = []
    Gateway(monkeypatch, connected=1)
    started = threading.Event()

    def search(queries, connector_search=None, call=None):
        started.set()
        order.append("hosted")
        return [[] for _ in queries], None

    real_build = ts.build_catalog

    def build(defs):
        assert started.wait(2), "hosted leg had not started when the local catalog was built"
        order.append("catalog")
        return real_build(defs)

    monkeypatch.setattr(ts, "connector_entries_by_group", search)
    monkeypatch.setattr(ts, "build_catalog", build)
    _search()
    assert order == ["hosted", "catalog"]


def test_gate_is_per_profile(monkeypatch, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    search_gate.note_connector_rows([])
    other = tmp_path / "other"
    other.mkdir()
    token = set_hermes_home_override(other)
    try:
        assert search_gate.skip_reason() is None
    finally:
        reset_hermes_home_override(token)
    assert search_gate.skip_reason() == search_gate.NONE_CONNECTED
