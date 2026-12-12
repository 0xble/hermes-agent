"""Real-import E2E for provider pacing (agent/quota_pacing.py, agent/quota_routing.py).

Everything runs against the sandboxed HERMES_HOME with a real ``SessionDB``, the real mapping resolver, the
real pool and cost readers and the real call sites. The CPA document is replaced at ``quota_pacing._fetch``,
except in the 2 tests that serve it from a local socket through the real reader and its cache.
"""

import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from agent import quota_pacing as qp
from agent import quota_routing as qr
from hermes_cli import kanban_mapping as km
from hermes_constants import get_hermes_home
from hermes_state import SessionDB

SOL_P, CLAUDE_P, GLM_P = "custom:openai-proxy", "custom:claude-proxy", "custom:glm"


def _mapping(name, *chain, band=2):
    first, *rest = chain
    return {"name": name, "model": first[1], "provider": first[0], "pace_band": band,
            "fallback_providers": [{"provider": p, "model": m} for p, m in rest]}


CONFIG = {
    "quota_routing": {
        "enabled": True,
        "pools": {"url": "http://cpa.invalid/pools", "cache_seconds": 300, "max_age_seconds": 1200},
        "routes": [
            {"provider": CLAUDE_P, "model": "claude-opus-*", "family": "claude", "lane": "included", "expensive": True},
            {"provider": SOL_P, "model": "gpt-*", "family": "sol", "lane": "included"},
            {"provider": CLAUDE_P, "model": "claude-*", "family": "claude", "lane": "included"},
            {"provider": GLM_P, "model": "glm-*", "family": "glm", "lane": "included"},
            {"provider": "custom:paid", "model": "gpt-*", "family": "sol", "lane": "paid"},
        ],
    },
    "delegation": {"backends": {"model_map": {"options": [
        _mapping("coder", (SOL_P, "gpt-6.2-sol"), (CLAUDE_P, "claude-sonnet-5-5")),
        _mapping("solo", (SOL_P, "gpt-6.2-sol"), (CLAUDE_P, "claude-sonnet-5-5"), band=1),
        _mapping("main", (SOL_P, "gpt-6.2-sol"), (CLAUDE_P, "claude-sonnet-5-5")),
        _mapping("attended", (SOL_P, "gpt-6.2-sol"), (CLAUDE_P, "claude-sonnet-5-5")),
        _mapping("paidmid", (SOL_P, "gpt-6.2-sol"), ("custom:paid", "gpt-6.2-sol"), (CLAUDE_P, "claude-sonnet-5-5"), band=3),
        _mapping("costly", (SOL_P, "gpt-6.2-sol"), (CLAUDE_P, "claude-opus-5-5")),
        _mapping("opusfirst", (CLAUDE_P, "claude-opus-5-5"), (SOL_P, "gpt-6.2-sol")),
        _mapping("newpool", (SOL_P, "gpt-6.2-sol"), (GLM_P, "glm-5")),
        _mapping("automation", (SOL_P, "gpt-6.2-sol"), (CLAUDE_P, "claude-sonnet-5-5")),
    ]}}},
}
SOL = qr.Route("sol", SOL_P, "gpt-6.2-sol", qr.Lane.INCLUDED)
CLAUDE = qr.Route("claude", CLAUDE_P, "claude-sonnet-5-5", qr.Lane.INCLUDED)


def now():
    return datetime.now(UTC)


def pool(name, gap, *, boost=True, stale=False, age=60):
    """A CPA pool whose one window is ``gap`` points behind pace (used 10%, elapsed 10% + gap)."""
    return {"name": name, "pace_boost": boost, "windows": [{
        "elapsed_percent": 10.0 + gap, "used_percent": 10.0, "stale": stale,
        "observed_at": (now() - timedelta(seconds=age)).isoformat()}]}


def costs(**sessions):
    """Write ``pool-cost.json``: ``pool=(median_session_pct, sessions)``."""
    directory = get_hermes_home() / "state" / "quota-routing"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = (now() - timedelta(hours=1)).isoformat()
    (directory / "pool-cost.json").write_text(json.dumps({"computed_at": stamp, "pools": [
        {"pool": name, "median_session_pct": median, "sessions": count, "computed_at": stamp}
        for name, (median, count) in sessions.items()]}))


@pytest.fixture(autouse=True)
def fresh_pool_cache():
    qp._CACHE.clear()
    yield
    qp._CACHE.clear()


@pytest.fixture()
def db():
    store = SessionDB(db_path=get_hermes_home() / "state.db")
    yield store
    store.close()


@pytest.fixture()
def serve(monkeypatch):
    """``serve(*pools)`` sets the CPA document the real reader parses (cost file and staleness included)."""
    def install(*pools):
        monkeypatch.setattr(qp, "_fetch", lambda config: {"pools": list(pools)})
    return install


def chain_work(mapping="coder", key=("board", "t_1", "1"), session_id="s1", surface=qr.Surface.KANBAN,
               explicit_pin=False):
    chain = qr.chain_for_mapping(mapping, CONFIG)
    return qr.Work(surface, key, chain.name, session_id, explicit_pin, chain.routes, chain.band)


def picked(admitted):
    return None if admitted.route is None else admitted.route.family


def reading(name, gap, cost=1.0):
    window = qp.Window(10.0 + gap, 10.0, now() - timedelta(seconds=30))
    return qp.PoolReading(name, True, (window,), cost)


# ── the pick ───────────────────────────────────────────────────────────────────────────────────

def test_behind_pace_pool_in_the_band_takes_the_start(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    admitted = qr.admit(chain_work(), CONFIG, db)
    assert admitted.route == CLAUDE and admitted.execution_id.startswith("hx_")
    assert admitted.reason.startswith("pace:paced")


@pytest.mark.parametrize("mapping", ["main", "attended"])
def test_protected_roles_and_explicit_pins_are_never_paced(db, serve, mapping):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    assert qr.admit(chain_work(mapping), CONFIG, db).route is None
    assert qr.admit(chain_work(explicit_pin=True), CONFIG, db).route is None
    off = {**CONFIG, "quota_routing": {**CONFIG["quota_routing"], "enabled": False}}
    assert qr.admit(chain_work(), off, db).route is None


def test_band_1_keeps_chain_order_and_never_reads_the_pools(db, monkeypatch):
    def unreachable(config):
        raise AssertionError("band 1 must not read the pools")
    monkeypatch.setattr(qp, "_fetch", unreachable)
    admitted = qr.admit(chain_work("solo"), CONFIG, db)
    assert admitted.route == SOL and admitted.reason == "band_1"


def test_stale_or_failed_read_is_gap_0(db, serve, monkeypatch):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 40, stale=True))
    assert picked(qr.admit(chain_work(key=("b", "t_stale", "1"), session_id="s_stale"), CONFIG, db)) == "sol"
    serve(pool("sol", 0), pool("claude", 40, age=3600))  # observed an hour ago: past max_age_seconds
    assert picked(qr.admit(chain_work(key=("b", "t_old", "1"), session_id="s_old"), CONFIG, db)) == "sol"
    monkeypatch.setattr(qp, "_fetch", lambda config: None)  # the read itself failed
    assert picked(qr.admit(chain_work(key=("b", "t_down", "1"), session_id="s_down"), CONFIG, db)) == "sol"


def test_pool_that_does_not_boost_never_moves_ahead(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 40, boost=False))
    assert picked(qr.admit(chain_work(), CONFIG, db)) == "sol"


def test_gap_under_the_threshold_keeps_chain_order(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", qp.GAP_THRESHOLD - 0.5))
    assert picked(qr.admit(chain_work(), CONFIG, db)) == "sol"
    serve(pool("sol", 0), pool("claude", qp.GAP_THRESHOLD + 0.5))
    assert picked(qr.admit(chain_work(key=("b", "t_2", "1"), session_id="s2"), CONFIG, db)) == "claude"


def test_a_paid_entry_never_competes_and_the_fallback_chain_skips_it(db, serve):
    from agent.agent_init_fallback import _pin_init_fallbacks
    costs(claude=(1.0, 40), sol=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    admitted = qr.admit(chain_work("paidmid"), CONFIG, db)
    assert admitted.route == CLAUDE  # the paid middle entry sat out the pick
    chain = qr.chain_for_mapping("paidmid", CONFIG)
    agent = SimpleNamespace(model=CLAUDE.model, provider=CLAUDE.provider, allow_billing_fallback=False)
    qr.install(agent, qr.AgentPin(admitted.route, admitted.execution_id, CONFIG))
    assert _pin_init_fallbacks(agent, chain.fallbacks(admitted.route), False) == [
        {"provider": SOL_P, "model": "gpt-6.2-sol"}]


def test_an_expensive_entry_never_moves_ahead(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 60))
    assert qr.admit(chain_work("costly"), CONFIG, db).route == SOL


def test_an_expensive_first_entry_still_yields_to_a_pool_further_behind(db, serve):
    costs(sol=(1.0, 40), claude=(1.0, 40))
    serve(pool("claude", 0), pool("sol", 30))
    assert qr.admit(chain_work("opusfirst"), CONFIG, db).route == SOL
    serve(pool("claude", 30), pool("sol", 0))
    opus = qr.admit(chain_work("opusfirst", key=("board", "t_o", "1"), session_id="s_o"), CONFIG, db).route
    assert (opus.provider, opus.model) == (CLAUDE_P, "claude-opus-5-5")


# ── durable record ─────────────────────────────────────────────────────────────────────────────

def test_restart_replays_the_record_without_re_picking(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    first = qr.admit(chain_work(), CONFIG, db)
    db.close()
    reopened = SessionDB(db_path=get_hermes_home() / "state.db")
    try:
        serve(pool("sol", 60), pool("claude", 0))  # a fresh pick would now go the other way
        replay = qr.admit(chain_work(), CONFIG, reopened)
    finally:
        reopened.close()
    assert replay.reused and replay.route == first.route == CLAUDE and replay.execution_id == first.execution_id


def test_compressed_continuation_resolves_to_its_admission(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    db.create_session("root", "cli")
    first = qr.admit(chain_work(session_id="root"), CONFIG, db)
    db.end_session("root", "compression")
    db.create_session("tip", "cli", parent_session_id="root")
    replay = qr.admit(chain_work(session_id="tip"), CONFIG, db)
    assert replay.reused and replay.execution_id == first.execution_id and replay.route == first.route


def test_foreign_owner_with_the_same_session_is_refused_onto_the_first_entry(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    qr.admit(chain_work(), CONFIG, db)
    other = qr.admit(chain_work(key=("board", "t_9", "1")), CONFIG, db)
    assert other.route == SOL and other.reason == "foreign_owner"


def test_store_down_starts_on_the_first_entry_unpaced(serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    down = qr.admit(chain_work(), CONFIG, None)
    assert down.route == SOL and down.reason == "store_down"


def test_failed_route_write_leaves_no_active_record(db):
    key = qr.admission_key(qr.Surface.KANBAN, ("board", "t_1", "1"))

    def boom(conn):
        raise RuntimeError("route write failed")

    with pytest.raises(qr.StoreDown):
        qr.record(db, key, qr.Surface.KANBAN, "s1", CLAUDE, "pace:paced", route_write=boom)
    assert qr.lookup(db, key, "s1") is None


def test_two_concurrent_starts_agree_on_route_and_execution_id_with_one_route_write(db):
    barrier = threading.Barrier(2)
    writes, results = [], []
    key = qr.admission_key(qr.Surface.KANBAN, ("board", "t_race", "1"))

    def start(route):
        barrier.wait()
        results.append(qr.record(db, key, qr.Surface.KANBAN, "s_race", route, "pace:paced",
                                 route_write=lambda conn: writes.append(route.family)))

    threads = [threading.Thread(target=start, args=(route,)) for route in (SOL, CLAUDE)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(writes) == 1
    assert results[0] == results[1]
    assert db._read_one("SELECT COUNT(*) FROM quota_admissions WHERE admission_key=?", (key,))[0] == 1


def test_two_concurrent_admissions_reading_opposite_gaps_agree(db):
    barrier = threading.Barrier(2)
    results = []

    def start(sol_gap, claude_gap):
        readings = {"sol": reading("sol", sol_gap), "claude": reading("claude", claude_gap)}
        barrier.wait()
        results.append(qr.admit(chain_work(), CONFIG, db, lambda: readings))

    threads = [threading.Thread(target=start, args=gaps) for gaps in ((0, 40), (40, 0))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results[0].route == results[1].route
    assert results[0].execution_id == results[1].execution_id
    assert db._read_one("SELECT COUNT(*) FROM quota_admissions")[0] == 1


# ── burst control ──────────────────────────────────────────────────────────────────────────────

def _burst(db, mapping, count):
    tally = {}
    for index in range(count):
        admitted = qr.admit(chain_work(mapping, key=("b", f"t_{index}", "1"), session_id=f"s_{index}"), CONFIG, db)
        tally[picked(admitted)] = tally.get(picked(admitted), 0) + 1
    return tally


def test_simultaneous_starts_charge_each_previous_commit(db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    barrier = threading.Barrier(4, timeout=10)
    record = qr.record
    def together(*args, **kwargs):
        barrier.wait()
        return record(*args, **kwargs)
    monkeypatch.setattr(qr, "record", together)
    readings = {p: reading(p, 30, 10) for p in ("sol", "claude")}
    def start(i):
        admitted = qr.admit(chain_work(key=(str(i),), session_id=str(i)), CONFIG, db, lambda: readings)
        assert admitted.route is not None
        return admitted.route.family
    with ThreadPoolExecutor(max_workers=4) as executor:
        assert sorted(executor.map(start, range(4))) == ["claude", "claude", "sol", "sol"]


def test_a_90_start_burst_spreads_in_proportion_to_the_gaps(db, serve):
    # Gaps 65 and 35 points, 1 point per session, 5 point threshold: each start takes the larger remaining gap.
    costs(sol=(1.0, 40), claude=(1.0, 40))
    serve(pool("sol", 65), pool("claude", 35))
    tally = _burst(db, "coder", 90)
    assert sum(tally.values()) == 90
    assert tally["sol"] > tally["claude"] > 0
    assert 1.5 <= tally["sol"] / tally["claude"] <= 2.5, tally  # the gaps are 65:35 (about 1.9:1)


def test_a_burst_against_a_pool_with_no_cost_estimate_makes_no_paced_picks(db, serve):
    costs(sol=(1.0, 40), glm=(1.0, 5))  # glm: under 20 sessions, no usable estimate
    serve(pool("sol", 0), pool("glm", 60))
    assert _burst(db, "newpool", 90) == {"sol": 90}
    assert db._read_one("SELECT COUNT(*) FROM quota_admissions WHERE reason LIKE 'pace:paced%'")[0] == 0


def test_missing_cost_removes_first_pool_from_competition(db, serve):
    costs(claude=(1.0, 20))
    serve(pool("sol", 90), pool("claude", 10))
    assert qr.admit(chain_work(), CONFIG, db).route == CLAUDE


def test_child_can_bind_an_included_fallback_after_pacing(db, serve, monkeypatch):
    from agent.agent_init_fallback import _bind_init_fallback, _pin_init_fallbacks
    admit_child, _ = _delegation(monkeypatch)
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    route, kwargs = admit_child(_parent(db), {"option": "paidmid"}, 0, _task_route(), "deleg_a")
    child = SimpleNamespace(model=route.creds["model"], provider=route.creds["provider"])
    fallbacks = _pin_init_fallbacks(child, route.routing_cfg.get("fallback_providers"), True,
                                    quota_admission=kwargs["quota_admission"])
    assert fallbacks == [SOL.entry()]
    assert _bind_init_fallback(child, SOL.provider, SOL.model, SimpleNamespace(base_url=""))[0]


def test_parent_can_see_pacing_skips_and_cooldown_on_the_active_model(db, serve, monkeypatch):
    from agent.chat_completion_helpers import _should_skip_fallback_candidate
    from tools import delegate_tool_registry as registry
    parent = _parent(db)
    admit_child, _ = _delegation(monkeypatch)
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    _, kwargs = admit_child(parent, {"option": "paidmid"}, 0, _task_route(), "d_live")
    child = SimpleNamespace(provider=CLAUDE.provider, model=CLAUDE.model, platform="subagent",
                            _touch_activity=lambda label: None)
    qr.install(child, kwargs["quota_admission"])
    monkeypatch.setattr(registry, "_active_subagents", {"s": {"subagent_id": "s", "owner_agent_session_id": "parent",
                                                            "agent": child, "model": SOL.model}})
    monkeypatch.setattr("agent.chat_completion_helpers._candidate_pool_exhausted", lambda *a: True)
    assert _should_skip_fallback_candidate(child, {"model": "glm-5", "provider": GLM_P}, (), GLM_P, "glm-5", set())
    payload = registry._list_payload(parent)["subagents"][0]
    assert payload["model"] == CLAUDE.model
    assert [(r["provider"], r["model"], r["reason"]) for r in payload["skipped_routes"]] == [
        (SOL_P, SOL.model, "provider pacing"), ("custom:paid", SOL.model, "not included"),
        (GLM_P, "glm-5", "credential pool exhausted")]


def test_a_stale_cost_report_is_no_estimate(db, serve):
    directory = get_hermes_home() / "state" / "quota-routing"
    directory.mkdir(parents=True, exist_ok=True)
    old = (now() - timedelta(days=3)).isoformat()
    (directory / "pool-cost.json").write_text(json.dumps({"pools": [
        {"pool": "glm", "median_session_pct": 1.0, "sessions": 90, "computed_at": old}]}))
    serve(pool("sol", 0), pool("glm", 60))
    assert picked(qr.admit(chain_work("newpool"), CONFIG, db)) == "sol"


# ── the real reader over a socket ──────────────────────────────────────────────────────────────

@pytest.fixture()
def cpa():
    body = {"payload": b""}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if body["payload"] is None:
                self.send_response(500)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body["payload"])

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    pools = {**CONFIG["quota_routing"]["pools"],
             "url": f"http://127.0.0.1:{server.server_port}/v0/management/quota/pools", "timeout_seconds": 2}
    yield body, {**CONFIG, "quota_routing": {**CONFIG["quota_routing"], "pools": pools}}
    server.shutdown()


def test_the_real_reader_paces_from_the_served_document_and_caches_it(db, cpa):
    body, config = cpa
    costs(claude=(1.0, 40))
    body["payload"] = json.dumps({"pools": [pool("sol", 0), pool("claude", 30)]}).encode()
    first = qr.admit(chain_work(), config, db)
    body["payload"] = None  # CPA goes down: the cached document still answers
    second = qr.admit(chain_work(key=("b", "t_c", "1"), session_id="s_c"), config, db)
    assert first.route == second.route == CLAUDE


def test_the_pools_cache_is_per_profile(db, cpa, tmp_path, monkeypatch):
    body, config = cpa
    body["payload"] = json.dumps({"pools": [pool("claude", 30)]}).encode()
    assert qp._fetch(config)["pools"][0]["name"] == "claude"
    body["payload"] = json.dumps({"pools": [pool("sol", 30)]}).encode()
    other = tmp_path / "other-profile"
    other.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(other))
    assert qp._fetch(config)["pools"][0]["name"] == "sol"  # not the first profile's cached document


def test_a_failed_read_starts_on_the_first_entry(db, cpa):
    body, config = cpa
    costs(claude=(1.0, 40))
    body["payload"] = None
    assert qr.admit(chain_work(), config, db).route == SOL


# ── goal loops ─────────────────────────────────────────────────────────────────────────────────

def test_a_background_goal_loop_is_paced_under_its_owners_mapping(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    chain = qr.chain_for_mapping("coder", CONFIG)
    owner = qr.GoalOwner(qr.Surface.GOAL, ("session", "bg", "goal", "2026-12-09T00:00:00"), "g1", "coder", True)
    admitted = qr.admit_goal_loop(owner, chain, CONFIG, db)
    assert admitted.route == CLAUDE and admitted.reason.startswith("pace:paced")


def test_an_attended_goal_loop_is_never_paced(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    chain = qr.chain_for_mapping("coder", CONFIG)
    attended = qr.GoalOwner(qr.Surface.GOAL, ("session", "me", "goal", "x"), "g2", "attended", False)
    assert qr.admit_goal_loop(attended, chain, CONFIG, db).route is None
    protected = qr.GoalOwner(qr.Surface.GOAL, ("session", "me", "goal", "y"), "g3", "main", True)
    assert qr.admit_goal_loop(protected, chain, CONFIG, db).route is None


def test_a_kanban_goal_loop_continues_the_cards_admission(db, serve):
    from gateway.session_kanban import _admit_goal_loop
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    claim = qr.admit(chain_work(key=("board", "t_k", "7"), session_id="card_s"), CONFIG, db)
    serve(pool("sol", 60), pool("claude", 0))
    agent = SimpleNamespace(session_id="card_s", _session_db=db, _quota_fence=qr.Fence(claim.route, CONFIG))
    _admit_goal_loop(agent, {"mapping": "coder", "board": "board", "task_id": "t_k", "run_id": 7})
    rows = [tuple(r) for r in db._read_all("SELECT execution_id, family FROM quota_admissions")]
    assert rows == [(claim.execution_id, "claude")]


# ── call sites ─────────────────────────────────────────────────────────────────────────────────

def _kanban_call(db, override=None, mapping="coder", config=CONFIG):
    from gateway.session_kanban import _admit_kanban
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id="/p", db=db),
                                 actor=SimpleNamespace(subject="owner"))
    task = SimpleNamespace(id="t_k", model_override=override, provider_override=None)
    policy = SimpleNamespace(provider=SOL_P, model="gpt-6.2-sol")
    mapped, _ = km.dispatch_mapping(mapping, override, config)  # what the claim resolves before admission
    return _admit_kanban(connection, {"run_id": 7}, "board", task, policy, config, mapped=mapped)


def test_kanban_claim_admits_on_the_card_mapping_and_replays_on_retry(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    payload = _kanban_call(db)
    assert payload["route"]["family"] == "claude" and payload["owner_key"] == ["board", "t_k", "7"]
    assert json.loads(json.dumps(payload)) == payload
    pin = qr.pin_from_payload(payload, CONFIG)
    assert pin.route == CLAUDE and pin.execution_id == payload["execution_id"]
    serve(pool("sol", 60), pool("claude", 0))
    assert _kanban_call(db)["execution_id"] == payload["execution_id"]


def test_an_unmapped_card_on_the_subagent_route_admits_in_chain_order(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    config = {"quota_routing": CONFIG["quota_routing"], "delegation": {
        "model": "gpt-6.2-sol", "provider": SOL_P,
        "fallback_providers": [{"provider": CLAUDE_P, "model": "claude-sonnet-5-5"}]}}
    payload = _kanban_call(db, mapping=None, config=config)
    assert payload["route"]["family"] == "sol"  # no mapping, no pace_band: chain order
    chain = qr.chain_for_route(km.delegation_route(config), config)
    assert chain.name == "delegation" and chain.band == 1 and [r.family for r in chain.routes] == ["sol", "claude"]


def test_kanban_card_override_is_an_explicit_pin(db, serve):
    serve(pool("sol", 0), pool("claude", 30))
    assert _kanban_call(db, override="@sol") is None


def test_unpinned_cron_runs_the_automation_mapping_and_is_paced(db, serve):
    from cron import scheduler
    from gateway import session_cron
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    token = session_cron._execution.set((None, "cron_s", "job", "2026-12-09T13:00:00+00:00"))
    try:
        jc = scheduler._CronJobConfig(cfg=CONFIG, model="gpt-6.2-sol", model_cfg={}, cron_default_provider=SOL_P)
        setup = scheduler._CronAgentSetup()
        paced = scheduler._admit_cron_route({"id": "job"}, "job", jc, setup, db)
    finally:
        session_cron._execution.reset(token)
    assert (paced.cron_default_provider, paced.model) == (CLAUDE_P, "claude-sonnet-5-5")
    assert setup.quota_pin.route == CLAUDE
    assert setup.quota_chain == [{"provider": SOL_P, "model": "gpt-6.2-sol"}]


def test_a_cron_replay_off_the_edited_chain_takes_no_other_entrys_endpoint(db, serve):
    from cron import scheduler
    from gateway import session_cron
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    # The edited mapping starts on an alias with its own endpoint and key (an alias with a base_url
    # resolves to provider ``custom``), and no longer lists the admitted Claude entry.
    routes = [{"provider": "custom", "model": "gpt-*", "family": "sol", "lane": "included"},
              *CONFIG["quota_routing"]["routes"]]
    edited = {**CONFIG, "quota_routing": {**CONFIG["quota_routing"], "routes": routes},
              "model_aliases": {"solx": {"model": "gpt-6.2-sol", "provider": SOL_P,
                                                   "base_url": "http://sol.invalid/v1", "api_key": "sol-only"}},
              "delegation": {"backends": {"model_map": {"options": [
                  {"name": "automation", "model": "solx", "fallback_providers": [{"provider": GLM_P, "model": "glm-5"}]}]}}}}
    token = session_cron._execution.set((None, "cron_e", "job_e", "2026-12-09T14:00:00+00:00"))
    try:
        for config in (CONFIG, edited):  # the retry runs after the mapping dropped the admitted entry
            jc = scheduler._CronJobConfig(cfg=config, model="gpt-6.2-sol", model_cfg={}, cron_default_provider=SOL_P)
            paced = scheduler._admit_cron_route({"id": "job_e"}, "job_e", jc, scheduler._CronAgentSetup(), db)
    finally:
        session_cron._execution.reset(token)
    assert (paced.cron_default_provider, paced.model) == (CLAUDE_P, "claude-sonnet-5-5")
    assert (paced.route.base_url, paced.route.api_key) == ("", "")


def _task_route(provider=SOL_P, model="gpt-6.2-sol", label="coder"):
    from tools.delegate_tool_routes import TaskRoute
    return TaskRoute(creds={"provider": provider, "model": model}, routing_cfg={}, label=label)


def _delegation(monkeypatch):
    from tools import delegate_tool_quota, delegate_tool_routes
    monkeypatch.setattr(delegate_tool_routes, "_full_config", lambda: CONFIG)
    monkeypatch.setattr("agent.runtime_session_store.is_worker_process", lambda: False)
    resolved = []

    def route_for_config(cfg, parent_agent):
        resolved.append((cfg["provider"], cfg["model"]))
        return _task_route(cfg["provider"], cfg["model"])

    monkeypatch.setattr(delegate_tool_routes, "route_for_config", route_for_config)
    return delegate_tool_quota.admit_child, resolved


def _parent(db):
    return SimpleNamespace(session_id="parent", _session_db=db, _quota_owner_key=("board", "t_1", "1"))


def test_each_delegation_child_is_its_own_admission_and_pins_are_untouched(db, serve, monkeypatch):
    admit_child, resolved = _delegation(monkeypatch)
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    parent = _parent(db)
    route, kwargs = admit_child(parent, {"goal": "g", "option": "coder"}, 0, _task_route(), "deleg_a")
    pin = kwargs["quota_admission"]
    assert resolved == [(CLAUDE_P, "claude-sonnet-5-5")] and route.creds["model"] == "claude-sonnet-5-5"
    assert pin.route.family == "claude" and pin.owner_key == ("board", "t_1", "1", "deleg_a", "0")
    _, sibling = admit_child(parent, {"goal": "g", "option": "coder"}, 1, _task_route(), "deleg_a")
    assert sibling["quota_admission"].execution_id != pin.execution_id
    pinned = _task_route()
    assert admit_child(parent, {"goal": "g", "model": "sol", "option": "coder"}, 0, pinned, "deleg_b") == (pinned, {})
    attended = _task_route(label="attended")
    assert admit_child(parent, {"goal": "g", "option": "attended"}, 0, attended, "deleg_b") == (attended, {})


# ── billing-lane fence ─────────────────────────────────────────────────────────────────────────

def _fenced_agent(route=SOL):
    agent = SimpleNamespace(model=route.model, provider=route.provider, allow_billing_fallback=False)
    qr.install(agent, qr.AgentPin(route, None, CONFIG))
    return agent


def _worker_parent(db, tmp_path):
    """A real worker store whose owner is the real ``child.reserve`` receipt transaction on ``db``."""
    import os
    from functools import partial
    import psutil
    import hermes_state_runtime as rt
    from agent.runtime_session_store import RuntimeSessionStore
    from gateway.session_worker_child import reserve_child_execution
    from hermes_cli.process_identity import worker_birth
    from tests.fakes.runtime_owner import begin_runtime_epoch
    db.create_session("parent", source="kanban", profile_name="coder")
    epoch = begin_runtime_epoch(db, instance_id="boot")
    rt.register_worker_execution(db, epoch=epoch, execution_id="worker", session_id="parent", generation=0,
                                 kind="compute", adoption_secret="private-fixture")
    identity = {"profile_id": "home", "pid": os.getpid(), "birth": worker_birth(psutil.Process())}

    def owner(method, **params):
        handler = partial(reserve_child_execution, epoch=params["epoch"], execution_id=params["execution_id"],
                          identity=identity, principal="local", limits=(100, 1), refused=None)
        return rt.apply_worker_receipt(db, **{k: params[k] for k in (
            "epoch", "execution_id", "session_id", "generation", "sequence", "operation", "payload")},
            handlers={"child.reserve": handler})
    scope = dict(epoch=epoch, execution_id="worker", session_id="parent", generation=0)
    return RuntimeSessionStore(owner, scope, tmp_path / "outbox")


def test_a_worker_process_child_is_paced_and_recorded_by_its_owner(db, serve, monkeypatch, tmp_path):
    admit_child, _ = _delegation(monkeypatch)
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    store = _worker_parent(db, tmp_path)
    qr.admit(chain_work(key=("board", "t_w", "1"), session_id="parent"), CONFIG, db)  # the parent's own row
    parent = SimpleNamespace(session_id="parent", _session_db=store, _quota_owner_key=("board", "t_w", "1"))
    children = []
    try:
        route, kwargs = admit_child(parent, {"goal": "g", "option": "coder"}, 0, _task_route(), "deleg_w")
        children.append(kwargs["child_session_db"])
        child_sid = kwargs["child_session_db"].reserved_session_id
        pin = kwargs["quota_admission"]
        assert pin.route == CLAUDE and route.creds["model"] == "claude-sonnet-5-5" and "session_id" not in kwargs
        row = qr.lookup(db, qr.admission_key(qr.Surface.DELEGATION, ("board", "t_w", "1", "deleg_w", "0")), child_sid)
        assert row["execution_id"] == pin.execution_id and row["reason"].startswith("pace:paced")
        # The owner charged it: a 30-point gap at 1 point a session closes as the fan-out lands.
        for index in range(1, 40):
            _, more = admit_child(parent, {"goal": "g", "option": "coder"}, index, _task_route(), "deleg_w")
            children.append(more["child_session_db"])
        families = [c.quota_admission["route"]["family"] for c in children]
        assert 20 <= families.count("claude") <= 30 and families.count("sol") >= 10
    finally:
        for child in children:
            child._outbox_owner.close()
        store._outbox_owner.close()


def test_init_fallback_chain_keeps_included_lanes_only():
    from agent.agent_init_fallback import _pin_init_fallbacks
    chain = [
        {"provider": CLAUDE_P, "model": "claude-sonnet-5-5"},
        {"provider": "custom:paid", "model": "gpt-6.2-sol"},
        {"provider": "unknown", "model": "gpt-6.2-sol"},
        {"provider": SOL_P, "model": "gpt-6.2-sol"},
    ]
    assert _pin_init_fallbacks(_fenced_agent(), chain, False) == [chain[0], chain[3]]


def test_mid_turn_and_init_binds_refuse_a_paid_entry():
    from agent.agent_init_fallback import _bind_init_fallback
    from agent.route_binding import bind_route_entry
    agent = _fenced_agent()
    assert _bind_init_fallback(agent, "custom:paid", "gpt-6.2-sol", None) == (False, False)
    assert bind_route_entry(agent, {"provider": "custom:paid", "model": "gpt-6.2-sol"},
                            "custom:paid", "gpt-6.2-sol") is None


def test_explicit_model_switch_clears_the_fence():
    agent = _fenced_agent()
    qr.clear_fence(agent)
    assert qr.recovery_allowed(agent, "custom:paid", "gpt-6.2-sol")


def _live_agent():
    """A real ``AIAgent`` carrying the fence, so ``switch_model`` runs its real client rebuild."""
    from unittest.mock import MagicMock
    from agent.context_compressor import ContextCompressor
    from run_agent import AIAgent
    agent = AIAgent.__new__(AIAgent)
    agent.model, agent.provider, agent.api_mode = "claude-sonnet-5-5", CLAUDE_P, "chat_completions"
    agent.base_url, agent.api_key = "http://claude.invalid/v1", "k"
    agent.client, agent.quiet_mode, agent._config_context_length = MagicMock(), True, None
    agent._client_kwargs = {"api_key": "k", "base_url": agent.base_url}
    agent.context_compressor = ContextCompressor(model=agent.model, threshold_percent=0.5, base_url=agent.base_url,
                                                 api_key="k", provider=CLAUDE_P, quiet_mode=True,
                                                 config_context_length=None)
    agent._primary_runtime = {}
    agent.allow_billing_fallback = False
    qr.install(agent, qr.AgentPin(CLAUDE, None, CONFIG))
    return agent


def _swap(agent, **kwargs):
    from unittest.mock import patch
    with patch("agent.model_metadata.get_model_context_length", return_value=131_072):
        agent.switch_model("gpt-6.2-sol", SOL_P, api_key="k2", base_url="http://sol.invalid/v1",
                           api_mode="chat_completions", **kwargs)


def test_automatic_switches_keep_the_fence_and_only_the_users_model_command_clears_it():
    agent = _live_agent()
    assert not qr.recovery_allowed(agent, "custom:paid", "gpt-6.2-sol")
    _swap(agent)  # the attended switch and the wire change call switch_model with no override
    assert agent.model == "gpt-6.2-sol" and not qr.recovery_allowed(agent, "custom:paid", "gpt-6.2-sol")
    _swap(agent, user_override=True)
    assert qr.recovery_allowed(agent, "custom:paid", "gpt-6.2-sol")


def test_the_automatic_wire_switch_keeps_the_fence():
    from agent.nous_wire import apply_pending_wire_switch
    agent = _live_agent()
    agent.provider = "nous"  # a wire change re-selects the same model and provider on another api_mode
    agent._nous_wire_pending = ("codex_responses", "gmi")
    from unittest.mock import patch
    with patch("agent.model_metadata.get_model_context_length", return_value=131_072):
        assert apply_pending_wire_switch(agent)
    assert agent.api_mode == "codex_responses"
    assert not qr.recovery_allowed(agent, "custom:paid", "gpt-6.2-sol")


def test_the_users_slash_model_clears_the_fence_on_the_cached_agent():
    from gateway.slash_commands_model import GatewayModelCommandsMixin
    calls = []

    class Cached:
        def switch_model(self, **kwargs):
            calls.append(kwargs)

    runner = SimpleNamespace(_cached_agent_for=lambda key: Cached())
    result = SimpleNamespace(new_model="gpt-6.2-sol", target_provider=SOL_P, api_key="k", base_url="u", api_mode="m")
    ctx = SimpleNamespace(session_key="s")
    assert GatewayModelCommandsMixin._switch_cached_agent_model(runner, result, ctx, False) is None
    assert calls[0]["user_override"] is True


# ── durable-pin contract: detached cron, 24h abandonment ───────────────────────────────────────

LEDGER = "2026-12-09T15:00:00+00:00"


def _worker_owner_store(db, tmp_path, unanswered=0, execution_id="cron-worker:" + LEDGER, lose_answer=False,
                        bounded=None):
    """A worker store whose owner runs the real ``worker.persist`` mutation transaction on ``db``. The first
    ``unanswered`` calls get no answer, as when the owner link drops: before the owner sees them, or (with
    ``lose_answer``) after it committed them."""
    import os
    import psutil
    import hermes_state_runtime as rt
    from agent.runtime_session_store import RuntimeSessionStore, WorkerAnswerTimeout
    from tests.fakes.runtime_owner import begin_runtime_epoch
    db.create_session("cron_w", source="cron", profile_name="default")
    epoch = begin_runtime_epoch(db, instance_id="boot")
    rt.register_worker_execution(db, epoch=epoch, execution_id=execution_id, session_id="cron_w", generation=0,
                                 kind="compute", adoption_secret="private-fixture")

    silent = [unanswered]

    def owner(method, **params):
        lost = bool(silent[0])
        if lost and not lose_answer:
            silent[0] -= 1
            raise WorkerAnswerTimeout("no answer from the owner")
        answer = rt.mutate_worker_execution(db, **{k: params[k] for k in (
            "epoch", "execution_id", "session_id", "generation", "sequence", "operation", "payload")})
        if lost:
            silent[0] -= 1
            raise WorkerAnswerTimeout("the answer was lost after the owner committed")
        return answer
    scope = dict(epoch=epoch, execution_id=execution_id, session_id="cron_w", generation=0)
    return RuntimeSessionStore(owner, scope, tmp_path / "outbox", bounded_rpc=bounded)


def _cron_work(ledger=LEDGER, job="job_d", session_id="cron_w"):
    chain = qr.chain_for_mapping("automation", CONFIG)
    return qr.Work(qr.Surface.CRON, (job, ledger), chain.name, session_id, False, chain.routes, chain.band)


def test_a_detached_cron_worker_is_durably_admitted_by_its_owner(db, serve, tmp_path):
    from cron import scheduler
    from gateway import session_cron
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    store = _worker_owner_store(db, tmp_path)
    token = session_cron._execution.set((None, "cron_w", "job_d", LEDGER))
    try:
        def fire():
            jc = scheduler._CronJobConfig(cfg=CONFIG, model="gpt-6.2-sol", model_cfg={}, cron_default_provider=SOL_P)
            setup = scheduler._CronAgentSetup()
            return scheduler._admit_cron_route({"id": "job_d"}, "job_d", jc, setup, store), setup
        paced, setup = fire()
        _, again = fire()  # the worker's retry replays the owner's row
    finally:
        session_cron._execution.reset(token)
        store._outbox_owner.close()
    assert (paced.cron_default_provider, paced.model) == (CLAUDE_P, "claude-sonnet-5-5")
    assert setup.quota_pin.route == CLAUDE and setup.quota_pin.execution_id
    rows = [tuple(r) for r in db._read_all("SELECT execution_id, family, session_id FROM quota_admissions")]
    assert rows == [(setup.quota_pin.execution_id, "claude", "cron_w")]
    assert again.quota_pin.execution_id == setup.quota_pin.execution_id


def test_a_replay_after_24h_reuses_the_execution_and_unreferenced_rows_are_abandoned(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    first = qr.admit(chain_work(key=("board", "t_old", "1"), session_id="s_old"), CONFIG, db)
    other = qr.admit(chain_work(key=("board", "t_gone", "1"), session_id="s_gone"), CONFIG, db)
    key = qr.admission_key(qr.Surface.KANBAN, ("board", "t_old", "1"))
    decided = db._read_one("SELECT decided_at FROM quota_admissions WHERE admission_key=?", (key,))[0]
    day = 24 * 3600
    row = qr.lookup(db, key, "s_old", now=decided + day + 60)  # a replay after the window
    assert row is not None and row["execution_id"] == first.execution_id
    # The replay is a use: the next window runs from it, so 2 more days of steady replays never abandon it.
    assert qr.lookup(db, key, "s_old", now=decided + 2 * day)["execution_id"] == first.execution_id
    gone = qr.admission_key(qr.Surface.KANBAN, ("board", "t_gone", "1"))
    assert db._read_one("SELECT outcome FROM quota_admissions WHERE admission_key=?", (gone,))[0] == "abandoned"
    assert other.execution_id != first.execution_id


def test_an_unanswered_owner_admission_starts_on_the_first_entry_and_never_wedges_the_worker(db, serve, tmp_path):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    store = _worker_owner_store(db, tmp_path, unanswered=1)
    try:
        down = qr.admit(_cron_work(), CONFIG, store)
        assert down.route == SOL and down.reason == "store_down"
        store.flush_token_counts()  # a mandatory write behind the fallback still lands (it raised before)
        store.append_message("cron_w", "user", "hello")
        assert not store.journal["pending"] and store.failure is None
    finally:
        store._outbox_owner.close()
    assert db._read_one("SELECT COUNT(*) FROM quota_admissions")[0] == 1  # the resend settled the pick


def test_a_refused_child_admission_starts_on_the_first_entry(db, tmp_path, monkeypatch):
    from tools import delegate_tool_quota
    work = chain_work(key=("board", "t_w", "1", "deleg_r", "0"), session_id=None, surface=qr.Surface.DELEGATION)
    parent = SimpleNamespace(session_id="parent", incognito=False)
    store = _worker_parent(db, tmp_path)
    try:
        for answer, reason in (({"refused": "foreign_owner"}, "foreign_owner"), ({"refused": "invalid_request"}, "store_down")):
            monkeypatch.setattr("agent.runtime_session_child.reserve_child_store",
                                lambda *_a, answer=answer: SimpleNamespace(quota_admission=answer))
            admitted, _ = delegate_tool_quota._admit_worker_child(work, CONFIG, store, parent)
            assert (admitted.route, admitted.reason) == (SOL, reason)
    finally:
        store._outbox_owner.close()


def test_an_admission_is_stamped_used_when_it_is_recorded(db, serve):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    qr.admit(chain_work(), CONFIG, db)
    stamps = db._read_one("SELECT decided_at, last_used_at FROM quota_admissions")
    assert stamps[1] == stamps[0]  # the 24 hours run from the admission, never from a NULL


# ── mapping lint gate ──────────────────────────────────────────────────────────────────────────

def test_a_hand_edited_failing_mapping_blocks_every_surface_and_starts_on_no_entry(db, serve, monkeypatch):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))

    def lint(name, entry, config):
        return ["fallback chain is not cost ordered"] if name == "coder" else []

    admit_child, _ = _delegation(monkeypatch)
    km.register_lint(lint)
    try:
        with pytest.raises(km.MappingError, match="fails the mapping lint"):
            qr.chain_for_mapping("coder", CONFIG)
        with pytest.raises(km.MappingError, match="fails the mapping lint"):
            _kanban_call(db)
        with pytest.raises(km.MappingError, match="fails the mapping lint"):
            admit_child(_parent(db), {"goal": "g", "option": "coder"}, 0, _task_route(), "deleg_lint")
        assert qr.chain_for_mapping("solo", CONFIG).name == "solo"  # other mappings are untouched
    finally:
        km.unregister_lint(lint)
    assert qr.lookup(db, qr.admission_key(qr.Surface.KANBAN, ("board", "t_k", "7")), None) is None
    assert qr.chain_for_mapping("coder", CONFIG).name == "coder"


# ── execution id and the cache key ─────────────────────────────────────────────────────────────

def test_a_provider_pick_leaves_prompt_cache_key_and_body_byte_for_byte(db, serve):
    costs(claude=(1.0, 40))
    request = {"model": "m", "input": [{"role": "user", "content": "héllo"}], "prompt_cache_key": "cache-é-1"}
    serve(pool("sol", 0), pool("claude", 0))
    unpaced = qr.admit(chain_work(key=("b", "t_u", "1"), session_id="s_u"), CONFIG, db)
    serve(pool("sol", 0), pool("claude", 30))
    paced = qr.admit(chain_work(key=("b", "t_p", "1"), session_id="s_p"), CONFIG, db)
    assert unpaced.route == SOL and paced.route == CLAUDE
    sent = [qr.with_execution_id(SimpleNamespace(_quota_execution_id=a.execution_id), {**request, "extra_headers": {}})
            for a in (unpaced, paced)]
    assert [json.dumps(s["prompt_cache_key"]) for s in sent] == [json.dumps(request["prompt_cache_key"])] * 2
    assert [{k: v for k, v in s.items() if k != "extra_headers"} for s in sent] == [request, request]
    assert sent[0]["extra_headers"][qr.EXECUTION_HEADER] != sent[1]["extra_headers"][qr.EXECUTION_HEADER]
    assert qr.with_execution_id(SimpleNamespace(), request) is request


# ── review follow-ups: owner-bound keys, switch fence, settled picks, bounded wait, malformed requests ──

def _request(work, *, readings=()):
    return qr.admission_request(work, CONFIG, read_pools=lambda: {r.name: r for r in readings})


def test_a_worker_cannot_read_or_reserve_another_executions_key(db, serve, tmp_path):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    store = _worker_owner_store(db, tmp_path)
    try:
        # Another run's fire already holds its admission; this worker names that key from its own session.
        theirs = qr.admit(_cron_work("ledger_theirs", session_id="cron_theirs"), CONFIG, db)
        stolen = store.admit_quota(_request(_cron_work("ledger_theirs")))
        assert stolen == {"refused": "foreign_owner"}
        # A key the assignment does not derive is not created for it either, so it cannot pre-reserve the
        # route the rightful execution later replays.
        assert store.admit_quota(_request(_cron_work("ledger_future"))) == {"refused": "unbound_key"}
        assert db._read_one("SELECT COUNT(*) FROM quota_admissions")[0] == 1
        assert theirs.execution_id
        # Its own key is still admitted.
        assert store.admit_quota(_request(_cron_work()))["execution_id"]
    finally:
        store._outbox_owner.close()


def test_a_worker_child_key_must_extend_its_parents_admission(db, tmp_path, monkeypatch):
    from tools import delegate_tool_quota
    store = _worker_parent(db, tmp_path)
    parent = SimpleNamespace(session_id="parent", incognito=False)
    qr.admit(chain_work(key=("board", "t_other", "1"), session_id="s_other"), CONFIG, db)
    try:
        for key in (("board", "t_other", "1", "deleg_x", "0"), ("board", "t_w", "1", "deleg_x", "0")):
            work = chain_work(key=key, session_id=None, surface=qr.Surface.DELEGATION)
            admitted, child = delegate_tool_quota._admit_worker_child(work, CONFIG, store, parent)
            child._outbox_owner.close()
            assert admitted.reason in {"foreign_owner", "store_down"} and admitted.execution_id is None
        assert db._read_one("SELECT COUNT(*) FROM quota_admissions WHERE surface='delegation'")[0] == 0
    finally:
        store._outbox_owner.close()


def test_an_automatic_switch_to_a_paid_destination_is_refused_before_it_mutates_the_agent():
    from agent.quota_routing import RouteRefused
    agent = _live_agent()
    client, model, runtime = agent.client, agent.model, dict(agent._primary_runtime)
    with pytest.raises(RouteRefused):
        agent.switch_model("gpt-6.2-sol", "custom:paid", api_key="k2", base_url="http://paid.invalid/v1",
                           api_mode="chat_completions")
    assert (agent.client, agent.model, agent.provider) == (client, model, CLAUDE_P)
    assert agent._primary_runtime == runtime and not qr.recovery_allowed(agent, "custom:paid", "gpt-6.2-sol")


def test_the_users_model_command_may_switch_to_a_paid_destination():
    from unittest.mock import patch
    agent = _live_agent()
    with patch("agent.model_metadata.get_model_context_length", return_value=131_072):
        agent.switch_model("gpt-6.2-sol", "custom:paid", api_key="k2", base_url="http://paid.invalid/v1",
                           api_mode="chat_completions", user_override=True)
    assert agent.provider == "custom:paid" and qr.recovery_allowed(agent, "custom:paid", "gpt-6.2-sol")


def test_a_lost_admission_answer_is_settled_to_the_route_the_worker_started_on(db, serve, tmp_path):
    costs(claude=(1.0, 40))
    serve(pool("sol", 0), pool("claude", 30))
    store = _worker_owner_store(db, tmp_path, unanswered=1, lose_answer=True)
    try:
        down = qr.admit(_cron_work(), CONFIG, store)  # the owner committed the pace pick, then the link dropped
        assert down.route == SOL and down.reason == "store_down"
        assert db._read_one("SELECT family FROM quota_admissions")[0] == "claude"
        store.append_message("cron_w", "user", "hello")  # the next write resends it ahead of itself
        assert not store.journal["pending"]
        row = db._read_one("SELECT family, model, reason FROM quota_admissions")
        assert tuple(row)[:2] == ("sol", "gpt-6.2-sol") and row[2].startswith(qr.PACE_REASON)
        replay = qr.admit(_cron_work(), CONFIG, store)  # a restart replays the route actually used
        assert replay.route == SOL and replay.reused
    finally:
        store._outbox_owner.close()


def test_an_admission_waits_once_on_the_owner_link_even_when_the_run_retries_owner_loss_forever(db, tmp_path):
    from agent.runtime_session_store import WorkerAnswerTimeout
    asked = []

    def bounded(method, **params):
        asked.append(method)
        raise WorkerAnswerTimeout("owner absent")
    store = _worker_owner_store(db, tmp_path, bounded=bounded)
    store.rpc = lambda *a, **k: pytest.fail("the detached reconnect loop would wait on the owner without end")
    try:
        down = qr.admit(_cron_work(), CONFIG, store)
        assert down.route == SOL and down.reason == "store_down" and asked == ["worker.persist"]
    finally:
        store._outbox_owner.close()


def test_a_malformed_nested_admission_is_a_refusal_and_never_blocks_a_later_write(db, tmp_path):
    store = _worker_owner_store(db, tmp_path)
    try:
        good = _request(_cron_work())
        for bad in (dict(good, chain=[None]), dict(good, chain=[{"family": "sol"}]), dict(good, readings=[None]),
                    dict(good, readings=[{"name": "sol", "windows": [None]}]), dict(good, key="abc")):
            assert store.admit_quota(bad) == {"refused": "invalid_request"}
        store.append_message("cron_w", "user", "hello")
        assert not store.journal["pending"] and store.failure is None
    finally:
        store._outbox_owner.close()
