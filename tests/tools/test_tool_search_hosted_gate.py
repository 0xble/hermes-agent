"""tool_search skips the hosted connector search when it cannot help, and searches again as soon
as a connection or the gateway changes."""
import json
import threading
import time

import pytest

import tools.deferral as ts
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
        monkeypatch.setattr(ts, "search_connectors", self._search)

    def _count(self, call=None):
        self.count_reads += 1
        return search_gate.note_connector_rows(
            [{"connector": f"app{i}", "connected": True} for i in range(self.connected)],
            invalidate=False,
        )

    def _search(self, queries, connector_search=None, call=None):
        self.searches += 1
        return [ts.ConnectorGroup() for _ in queries], self.failure


def _search():
    return json.loads(ts.dispatch_tool_search({"queries": ["send gmail"]}, current_tool_defs=[MANAGE]))


def _cold_search():
    """A search with no known count, then wait for its background count read to land.

    The cold call may race its own hosted search against the count read; whichever wins, a
    zero count keeps hosted results out. Later calls must not depend on that race.
    """
    out = _search()
    deadline = time.monotonic() + 2
    while search_gate.needs_count() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not search_gate.needs_count()
    return out


def test_no_connected_app_skips_the_search_and_reads_the_count_once(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    assert "connectors" not in _cold_search()
    cold_searches = gw.searches
    assert cold_searches <= 1
    for _ in range(2):
        assert "connectors" not in _search()
    assert (gw.count_reads, gw.searches) == (1, cold_searches)


def test_connecting_an_app_searches_on_the_next_call(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    _cold_search()
    cold_searches = gw.searches
    gw.connected = 1
    search_gate.forget_connected_count()  # what manage_connections does on any hosted action
    _search()
    assert (gw.count_reads, gw.searches) == (2, cold_searches + 1)


def test_connection_invalidation_probes_even_while_breaker_is_open(monkeypatch):
    gw = Gateway(monkeypatch, connected=1, failure="unreachable")
    assert _search()["connectors"]["reason"] == "unreachable"
    assert search_gate.skip_reason() == search_gate.BREAKER_OPEN
    gw.failure = None
    search_gate.forget_connected_count()
    assert "connectors" not in _search()
    assert gw.searches == 2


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


def test_stale_inflight_count_cannot_overwrite_new_status(monkeypatch):
    started, release = threading.Event(), threading.Event()

    class Client:
        def __init__(self, **_):
            pass

        def list_connectors(self, **_):
            started.set()
            release.wait(2)
            return []

    from tools.connectors.gateway import client as gateway_client
    from tools.connectors.gateway import config as gateway_config

    monkeypatch.setattr(gateway_client, "ConnectorClient", Client)
    monkeypatch.setattr(gateway_config, "connectors_available", lambda: True)
    monkeypatch.setattr(gateway_config, "guest_identity_pending", lambda: False)
    worker = threading.Thread(target=search_gate.read_connected_count)
    worker.start()
    assert started.wait(1)
    search_gate.note_connector_rows([{"connector": "gmail", "connected": True}])
    release.set()
    worker.join(1)
    assert not worker.is_alive()
    assert search_gate.skip_reason() is None
    assert not search_gate.needs_count()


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
        return [ts.ConnectorGroup() for _ in queries], None

    monkeypatch.setattr(ts, "search_connectors", stalled)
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
        order.append("hosted")
        started.set()
        return [ts.ConnectorGroup() for _ in queries], None

    real_build = ts.build_catalog

    def build(defs):
        assert started.wait(2), "hosted leg had not started when the local catalog was built"
        order.append("catalog")
        return real_build(defs)

    monkeypatch.setattr(ts, "search_connectors", search)
    monkeypatch.setattr(ts, "build_catalog", build)
    _search()
    assert order == ["hosted", "catalog", "catalog"]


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


def _new_process():
    """Drop this process's memory of the gate, as a fresh Hermes process of the profile starts."""
    with search_gate._lock:
        search_gate._states.clear()


def test_a_new_process_starts_warm_from_the_profile_state(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    _cold_search()
    cold_searches = gw.searches
    _new_process()
    assert search_gate.skip_reason() == search_gate.NONE_CONNECTED
    _search()
    assert (gw.count_reads, gw.searches) == (1, cold_searches)


def test_a_new_process_inherits_an_open_breaker(monkeypatch):
    gw = Gateway(monkeypatch, connected=1, failure="unreachable")
    _search()
    _new_process()
    assert search_gate.skip_reason() == search_gate.BREAKER_OPEN
    assert _search()["connectors"]["reason"] == "unreachable"
    assert gw.searches == 1


def test_another_process_connecting_an_app_reaches_this_process(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    _cold_search()
    cold_searches = gw.searches
    assert search_gate.skip_reason() == search_gate.NONE_CONNECTED
    # Another process runs manage_connections: its state file write supersedes this memory.
    with search_gate._lock:
        mine = dict(search_gate._states)
        search_gate._states.clear()
    search_gate.forget_connected_count()
    with search_gate._lock:
        search_gate._states.clear()
        search_gate._states.update(mine)
        for state in mine.values():
            state.disk_mtime = None  # the other process's write is newer than this memory
    gw.connected = 1
    assert search_gate.skip_reason() is None
    _search()
    assert gw.searches == cold_searches + 1


def test_a_stale_zero_count_skips_and_refreshes_in_the_background(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    _cold_search()
    cold_searches = gw.searches
    monkeypatch.setattr(search_gate, "CONNECTED_TTL_SECONDS", 0.0)
    assert search_gate.needs_count()
    started = time.monotonic()
    _search()
    assert time.monotonic() - started < 0.5
    deadline = time.monotonic() + 2
    while gw.count_reads < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (gw.count_reads, gw.searches) == (2, cold_searches)


def test_a_zero_count_older_than_the_stale_limit_searches(monkeypatch):
    gw = Gateway(monkeypatch, connected=0)
    _cold_search()
    cold_searches = gw.searches
    monkeypatch.setattr(search_gate, "STALE_ZERO_MAX_SECONDS", 0.0)
    monkeypatch.setattr(search_gate, "read_connected_count", lambda call=None: None)
    assert search_gate.skip_reason() is None
    _search()
    assert gw.searches == cold_searches + 1


def test_unreadable_state_file_means_unknown(monkeypatch):
    from pathlib import Path
    from hermes_constants import get_hermes_home

    path = search_gate._state_path(Path(get_hermes_home()))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    _new_process()
    assert search_gate.skip_reason() is None
    assert search_gate.needs_count()


@pytest.mark.parametrize("field", ["counted_at", "opened_at"])
@pytest.mark.parametrize("stamp", ["1e309", "9999999999", '"soon"', "true"])
def test_a_future_or_invalid_persisted_timestamp_is_ignored(field, stamp, monkeypatch):
    from pathlib import Path
    from hermes_constants import get_hermes_home

    path = search_gate._state_path(Path(get_hermes_home()))
    path.parent.mkdir(parents=True, exist_ok=True)
    stamps = {"counted_at": str(time.time()), "opened_at": "null"}
    stamps[field] = stamp
    connected = "0" if field == "counted_at" else "null"
    counted_at, opened_at = stamps["counted_at"], stamps["opened_at"]
    path.write_text(
        f'{{"connected": {connected}, "counted_at": {counted_at}, "opened_at": {opened_at}}}',
        encoding="utf-8",
    )
    _new_process()
    # A freshly booted host: an unknown count must not read as a zero taken at monotonic 0.
    monkeypatch.setattr(search_gate.time, "monotonic", lambda: 10.0)
    if field == "counted_at":
        assert search_gate.skip_reason() is None
        assert search_gate.needs_count()
    else:
        assert search_gate.skip_reason() is None
        with search_gate._lock:
            assert next(iter(search_gate._states.values())).opened_at is None
