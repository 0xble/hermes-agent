"""Real-import E2E for the session-start family picker (plan rev 6, Verification 2, 3 and 5a).

Everything runs against the sandboxed HERMES_HOME with a real storage interface handle and the real burn-state
reader; only provider resolution and network clients are replaced at their call sites.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agent import quota_routing as qr
from hermes_constants import get_hermes_home
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope

RESET = datetime(2026, 12, 9, 12, 39, tzinfo=UTC)
IN_WINDOW = RESET - timedelta(hours=40)
CONFIG = {
    "quota_routing": {
        "enabled": True,
        "routes": [
            {"provider": "custom:openai-proxy", "model": "gpt-*", "family": "sol", "lane": "included"},
            {"provider": "custom:claude-proxy", "model": "claude-*", "family": "claude", "lane": "included"},
            {"provider": "custom:paid", "model": "gpt-*", "family": "sol", "lane": "paid"},
            {"provider": "xai-oauth", "model": "grok-*", "family": "grok", "lane": "included"},
        ],
        "grok": {"provider": "xai-oauth", "model": "grok-4.3", "poll_interval_seconds": 300},
    },
}
SOL = qr.Route(qr.Family.SOL, "custom:openai-proxy", "gpt-6.2-sol", qr.Lane.INCLUDED)


def burn_state(now, *, fenced=True, active=False, age=timedelta(0), used=(1.0, 1.1)):
    directory = get_hermes_home() / "state" / "quota-burn"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.lock").touch()
    t1 = (now - age).timestamp()
    state = {"writes_fenced": fenced, "pools": {"grok": {
        "samples_reset": RESET.isoformat(),
        "samples": [[t1 - 300, used[0]], [t1, used[1]]],
        "records": {"delegation": {"active": active}}}}}
    (directory / "state.json").write_text(json.dumps(state))


_READ = qr.read_quota_state


def reader(now, credentials=(True, False)):
    return lambda ok: _READ(CONFIG, store_ok=ok, now=now, credentials=credentials)


def work(surface=qr.Surface.KANBAN, key=("board", "t_1", "1"), role="kanban_worker", session_id: str | None = "s1",
         explicit_pin=False, default=SOL):
    return qr.Work(surface, key, role, session_id, explicit_pin, default)


@pytest.fixture()
def db():
    store = open_persistence(profile_scope(), eager=True)
    yield store
    store.close()


# ── Verification 2: picker ─────────────────────────────────────────────────────────────────────

def test_admits_grok_only_in_the_final_window_when_behind_pace(db):
    burn_state(IN_WINDOW)
    admitted = qr.admit(work(), CONFIG, db, reader(IN_WINDOW))
    assert admitted.route is not None and admitted.execution_id is not None
    assert admitted.route.family is qr.Family.GROK and admitted.route.model == "grok-4.3"
    assert admitted.execution_id.startswith("hx_")

    early = RESET - timedelta(hours=60)
    burn_state(early)
    refused = qr.admit(work(key=("board", "t_2", "1"), session_id="s2"), CONFIG, db, reader(early))
    assert refused.route == SOL and refused.reason == "outside_window"


@pytest.mark.parametrize("case,expected", [
    ("stale", "quota_unknown"),
    ("unknown", "fence_absent"),  # no burn state: the fence cannot be verified
    ("fence_absent", "fence_absent"),
    ("burn_active", "fence_absent"),
    ("cooldown", "lane_unavailable"),
])
def test_unknown_quota_refuses_grok_and_installs_the_default(db, case, expected):
    if case == "stale":
        burn_state(IN_WINDOW, age=timedelta(minutes=20))
    elif case == "unknown":
        pass  # no state file at all
    else:
        burn_state(IN_WINDOW, fenced=case != "fence_absent", active=case == "burn_active")
    credentials = (True, True) if case == "cooldown" else (True, False)
    admitted = qr.admit(work(), CONFIG, db, reader(IN_WINDOW, credentials))
    assert admitted.route == SOL
    assert admitted.reason == expected


def test_explicit_pin_and_ineligible_role_are_never_managed(db):
    burn_state(IN_WINDOW)
    assert qr.admit(work(explicit_pin=True), CONFIG, db, reader(IN_WINDOW)).route is None
    assert qr.admit(work(role="attended"), CONFIG, db, reader(IN_WINDOW)).route is None
    assert qr.admit(work(), {"quota_routing": {**CONFIG["quota_routing"], "enabled": False}}, db,
                    reader(IN_WINDOW)).route is None


def test_no_session_id_and_store_down_refuse_grok(db):
    burn_state(IN_WINDOW)
    assert qr.admit(work(session_id=None), CONFIG, db, reader(IN_WINDOW)).route == SOL
    down = qr.admit(work(), CONFIG, None, reader(IN_WINDOW))
    assert down.route == SOL and down.reason == "store_down"


def test_restart_replays_the_record_without_re_rolling(db):
    burn_state(IN_WINDOW)
    first = qr.admit(work(), CONFIG, db, reader(IN_WINDOW))
    db.close()
    reopened = open_persistence(profile_scope(), eager=True)
    try:
        burn_state(IN_WINDOW, fenced=False)  # would refuse a fresh admission
        replay = qr.admit(work(), CONFIG, reopened, reader(IN_WINDOW))
    finally:
        reopened.close()
    assert replay.reused and replay.route == first.route and replay.execution_id == first.execution_id


def test_foreign_owner_with_the_same_session_is_refused(db):
    burn_state(IN_WINDOW)
    qr.admit(work(), CONFIG, db, reader(IN_WINDOW))
    other = qr.admit(work(key=("board", "t_9", "1")), CONFIG, db, reader(IN_WINDOW))
    assert other.route == SOL and other.reason == "foreign_owner"


def test_compressed_continuation_resolves_to_its_admission(db):
    burn_state(IN_WINDOW)
    db.sessions.create(NewSession(session_id="root", source="cli"))
    first = qr.admit(work(session_id="root"), CONFIG, db, reader(IN_WINDOW))
    db.sessions.end("root", "compression")
    db.sessions.create(NewSession(session_id="tip", source="cli", parent_session_id="root"))
    replay = qr.admit(work(session_id="tip"), CONFIG, db, reader(IN_WINDOW))
    assert replay.reused and replay.execution_id == first.execution_id


def test_failed_route_write_leaves_no_active_record(db):
    key = qr.admission_key(qr.Surface.KANBAN, ("board", "t_1", "1"))
    grok = qr.grok_route(CONFIG)
    assert grok is not None

    def boom(conn):
        raise RuntimeError("route write failed")

    with pytest.raises(qr.StoreDown):
        qr.record(db, key, qr.Surface.KANBAN, "s1", grok, "behind_pace", route_write=boom)
    assert qr.lookup(db, key, "s1") is None


def test_each_delegation_child_is_its_own_admission(db):
    burn_state(IN_WINDOW)
    parent = ("board", "t_1", "1")
    first = qr.admit(work(qr.Surface.DELEGATION, (*parent, "deleg_a", "0"), "worker", "c1"),
                     CONFIG, db, reader(IN_WINDOW))
    second = qr.admit(work(qr.Surface.DELEGATION, (*parent, "deleg_b", "0"), "worker", "c2"),
                      CONFIG, db, reader(IN_WINDOW))
    aliased = qr.admit(work(qr.Surface.DELEGATION, (*parent, "deleg_c", "0"), "worker", "c3", explicit_pin=True),
                       CONFIG, db, reader(IN_WINDOW))
    assert first.execution_id != second.execution_id
    assert aliased.route is None


# ── Verification 3: family guard on every automatic recovery path ──────────────────────────────

def _fenced_agent(route=SOL):
    agent = SimpleNamespace(model=route.model, provider=route.provider, allow_billing_fallback=False)
    qr.install(agent, qr.AgentPin(route, None, CONFIG))
    return agent


def test_init_fallback_chain_keeps_family_model_and_included_lane():
    from agent.agent_init_fallback import _pin_init_fallbacks
    agent = _fenced_agent()
    chain = [
        {"provider": "custom:claude-proxy", "model": "claude-opus-5-5"},
        {"provider": "xai-oauth", "model": "grok-4.3"},
        {"provider": "custom:paid", "model": "gpt-6.2-sol"},
        {"provider": "unknown", "model": "gpt-6.2-sol"},
        {"provider": "custom:openai-proxy", "model": "gpt-6.2-sol"},
    ]
    assert _pin_init_fallbacks(agent, chain, False) == [{"provider": "custom:openai-proxy", "model": "gpt-6.2-sol"}]


def test_init_bind_and_mid_turn_bind_refuse_cross_family():
    from agent.agent_init_fallback import _bind_init_fallback
    from agent.route_binding import bind_route_entry
    agent = _fenced_agent()
    assert _bind_init_fallback(agent, "xai-oauth", "grok-4.3", None) == (False, False)
    assert bind_route_entry(agent, {"provider": "custom:claude-proxy", "model": "claude-opus-5-5"},
                            "custom:claude-proxy", "claude-opus-5-5") is None


def test_explicit_model_switch_clears_the_fence():
    agent = _fenced_agent()
    qr.clear_fence(agent)
    assert qr.recovery_allowed(agent, "custom:claude-proxy", "claude-opus-5-5")


# ── Verification 5a: family / lane ─────────────────────────────────────────────────────────────

def test_stale_read_then_default_auth_failure_sends_zero_grok_requests(db, monkeypatch):
    from cron import scheduler
    from hermes_cli.auth import AuthError
    burn_state(IN_WINDOW, age=timedelta(minutes=30))
    resolved = []

    def resolve(**kwargs):
        resolved.append(kwargs["requested"])
        if kwargs["requested"] == "custom:openai-proxy":
            raise AuthError("expired", provider="custom:openai-proxy")
        return {"provider": kwargs["requested"], "api_key": "x", "base_url": "https://example.invalid"}

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", resolve)
    admitted = qr.admit(work(qr.Surface.CRON, ("job", "2026-12-07T13:00:00+00:00"), "cron", "cron_s"),
                        CONFIG, db, reader(IN_WINDOW))
    assert admitted.route is not None and admitted.route == SOL
    cfg = {**CONFIG, "fallback_providers": [{"provider": "xai-oauth", "model": "grok-4.3"},
                                            {"provider": "custom:claude-proxy", "model": "claude-opus-5-5"}]}
    jc = scheduler._CronJobConfig(cfg=cfg, model=SOL.model, model_cfg={}, cron_default_provider=SOL.provider)
    with pytest.raises(RuntimeError):
        scheduler._resolve_job_runtime({"id": "job"}, "job", jc, qr.Fence(admitted.route, cfg))
    assert "xai-oauth" not in resolved and "custom:claude-proxy" not in resolved


def test_same_model_paid_fallback_sends_zero_requests():
    from agent.route_binding import bind_route_entry
    agent = _fenced_agent()
    assert bind_route_entry(agent, {"provider": "custom:paid", "model": "gpt-6.2-sol"},
                            "custom:paid", "gpt-6.2-sol") is None


def test_grok_parent_child_after_reset_re_admits(db):
    burn_state(IN_WINDOW)
    parent = qr.admit(work(), CONFIG, db, reader(IN_WINDOW))
    assert parent.route is not None and parent.route.family is qr.Family.GROK
    after = RESET + timedelta(hours=1)
    burn_state(after)
    child = qr.Work(qr.Surface.DELEGATION, ("board", "t_1", "1", "deleg_x", "0"), "worker", "child", False, SOL,
                    inherited_family=qr.Family.GROK)
    assert qr.admit(child, CONFIG, db, reader(after)).route == SOL


# ── execution id ───────────────────────────────────────────────────────────────────────────────

def test_execution_id_header_leaves_prompt_cache_key_byte_for_byte():
    agent = SimpleNamespace(_quota_execution_id="hx_1")
    kwargs = {"prompt_cache_key": "cache-é-1", "extra_headers": {"x-hermes-execution-id": "stale"}}
    out = qr.with_execution_id(agent, kwargs)
    assert out["prompt_cache_key"] == kwargs["prompt_cache_key"]
    assert out["extra_headers"] == {qr.EXECUTION_HEADER: "hx_1"}
    assert qr.with_execution_id(SimpleNamespace(), kwargs) is kwargs


# ── delegation call site ───────────────────────────────────────────────────────────────────────

def _task_route(provider="custom:openai-proxy", model="gpt-6.2-sol", label="worker"):
    from agent.subagents.routes import TaskRoute
    return TaskRoute(creds={"provider": provider, "model": model}, routing_cfg={}, label=label)


def _parent(db, fence_route=None, key=("board", "t_1", "1")):
    parent = SimpleNamespace(session_id="parent", _session_db=db, _quota_owner_key=key)
    if fence_route is not None:
        qr.install(parent, qr.AgentPin(fence_route, None, CONFIG, key))
    return parent


def _delegation(monkeypatch):
    from tools import delegate_tool_quota
    import agent.subagents.routes as delegate_tool_routes
    monkeypatch.setattr(delegate_tool_routes, "_full_config", lambda: CONFIG)
    monkeypatch.setattr("agent.runtime_session_store.is_worker_process", lambda: False)
    resolved = []

    def route_for_config(cfg, parent_agent):
        resolved.append((cfg["provider"], cfg["model"]))
        return _task_route(cfg["provider"], cfg["model"])

    monkeypatch.setattr(delegate_tool_routes, "route_for_config", route_for_config)
    return delegate_tool_quota.admit_child, resolved


def test_delegation_child_admitted_to_grok_gets_its_own_pin(db, monkeypatch):
    admit_child, resolved = _delegation(monkeypatch)
    burn_state(IN_WINDOW)
    monkeypatch.setattr(qr, "read_quota_state", lambda cfg, store_ok: reader(IN_WINDOW)(store_ok))
    parent = _parent(db)
    route, kwargs = admit_child(parent, {"goal": "g", "option": "worker"}, 0, _task_route(), "deleg_a")
    pin = kwargs["quota_admission"]
    assert resolved == [("xai-oauth", "grok-4.3")] and route.creds["model"] == "grok-4.3"
    assert pin.route.family is qr.Family.GROK and pin.owner_key == ("board", "t_1", "1", "deleg_a", "0")
    _, sibling = admit_child(parent, {"goal": "g", "option": "worker"}, 1, _task_route(), "deleg_a")
    assert sibling["quota_admission"].execution_id != pin.execution_id


def test_delegation_alias_and_attended_role_are_untouched(db, monkeypatch):
    admit_child, resolved = _delegation(monkeypatch)
    burn_state(IN_WINDOW)
    monkeypatch.setattr(qr, "read_quota_state", lambda cfg, store_ok: reader(IN_WINDOW)(store_ok))
    route = _task_route()
    assert admit_child(_parent(db), {"goal": "g", "model": "sol"}, 0, route, "deleg_b") == (route, {})
    assert admit_child(_parent(db), {"goal": "g", "option": "attended"}, 0, _task_route(label="attended"),
                       "deleg_b") == (_task_route(label="attended"), {})
    assert resolved == []


def test_delegation_child_of_grok_parent_after_reset_gets_the_non_grok_default(db, monkeypatch):
    admit_child, resolved = _delegation(monkeypatch)
    after = RESET + timedelta(hours=1)
    burn_state(after)
    monkeypatch.setattr(qr, "read_quota_state", lambda cfg, store_ok: reader(after)(store_ok))
    grok = qr.grok_route(CONFIG)
    route, kwargs = admit_child(_parent(db, grok), {"goal": "g", "option": "worker"}, 0, _task_route(), "deleg_c")
    assert route.creds["model"] == "gpt-6.2-sol" and resolved == []
    assert kwargs["quota_admission"].route == SOL


# ── Kanban claim call site ─────────────────────────────────────────────────────────────────────

def _kanban_call(db, override=None):
    from gateway.session_kanban import _admit_kanban
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id="/p", persistence=db),
                                 actor=SimpleNamespace(subject="owner"))
    task = SimpleNamespace(id="t_k", model_override=override, provider_override=None)
    policy = SimpleNamespace(provider=SOL.provider, model=SOL.model)
    return _admit_kanban(connection, {"run_id": 7}, "board", task, policy, CONFIG)


def test_kanban_claim_admits_and_the_worker_rebuilds_the_same_pin(db, monkeypatch):
    burn_state(IN_WINDOW)
    monkeypatch.setattr(qr, "read_quota_state", lambda cfg, store_ok: reader(IN_WINDOW)(store_ok))
    payload = _kanban_call(db)
    assert payload["route"]["family"] == "grok" and payload["owner_key"] == ["board", "t_k", "7"]
    assert json.loads(json.dumps(payload)) == payload
    pin = qr.pin_from_payload(payload, CONFIG)
    assert pin.route == qr.grok_route(CONFIG) and pin.execution_id == payload["execution_id"]
    burn_state(IN_WINDOW, fenced=False)
    assert _kanban_call(db)["execution_id"] == payload["execution_id"]  # claim retry replays


def test_kanban_card_override_is_never_managed(db):
    assert _kanban_call(db, override="@sol") is None


def test_refusal_never_leaves_delegation_on_grok(db, monkeypatch):
    admit_child, resolved = _delegation(monkeypatch)
    burn_state(IN_WINDOW, fenced=False)
    monkeypatch.setattr(qr, "read_quota_state", lambda cfg, store_ok: reader(IN_WINDOW)(store_ok))
    grok = _task_route("xai-oauth", "grok-4.3")
    task = {"goal": "g", "option": "worker"}
    with pytest.raises(qr.RouteRefused, match="no classified non-Grok default"):
        admit_child(_parent(db), task, 0, grok, "deleg_refused")
    assert resolved == []


def test_managed_delegation_resolution_failure_never_returns_unfenced_route(db, monkeypatch):
    admit_child, _ = _delegation(monkeypatch)
    burn_state(IN_WINDOW, fenced=False)
    monkeypatch.setattr(qr, "read_quota_state", lambda cfg, store_ok: reader(IN_WINDOW)(store_ok))

    def unresolved(*args):
        raise ValueError("unavailable test provider")

    monkeypatch.setattr("agent.subagents.routes.route_for_config", unresolved)
    with pytest.raises(ValueError, match="unavailable test provider"):
        admit_child(_parent(db, SOL), {"goal": "g", "option": "worker"}, 0,
                    _task_route("xai-oauth", "grok-4.3"), "deleg_failed")


def test_delegation_durable_resume_keeps_admission_after_reset(db, monkeypatch):
    from agent.subagents.continuation import _durable_spec
    from tools.delegate_tool_quota import resume_pin
    from agent.subagents.resumable import _spec

    admit_child, _ = _delegation(monkeypatch)
    burn_state(IN_WINDOW)
    monkeypatch.setattr(qr, "read_quota_state", lambda cfg, store_ok: reader(IN_WINDOW)(store_ok))
    parent = _parent(db)
    route, kwargs = admit_child(parent, {"goal": "g", "option": "worker"}, 0, _task_route(), "deleg_resume")
    admitted = kwargs["quota_admission"]
    child = SimpleNamespace(session_id=kwargs["session_id"], model=route.creds["model"],
                            _delegate_resume={"route": route, "quota_admission": qr.pin_payload(admitted)})
    record = json.loads(json.dumps(_spec(child)))
    burn_state(RESET + timedelta(hours=1), fenced=False)
    spec, err = _durable_spec("child", record, parent)
    assert err is None and spec is not None
    pin, rebuilt = resume_pin(spec, parent, spec["route"])
    assert pin == admitted
    assert rebuilt.creds["model"] == admitted.route.model
    assert pin.route is not None and not qr.Fence(pin.route, pin.config).allows(SOL.provider, SOL.model)


@pytest.mark.parametrize("malformed", [None, 42, {"grok": {"records": []}}])
def test_malformed_burn_state_uses_fenced_default(db, malformed):
    burn_state(IN_WINDOW)
    path = get_hermes_home() / "state" / "quota-burn" / "state.json"
    path.write_text(json.dumps({"pools": malformed, "writes_fenced": True}))
    admitted = qr.admit(work(), CONFIG, db, reader(IN_WINDOW))
    assert admitted.route == SOL
