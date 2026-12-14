"""Route breaker behavior at the boundary between overload and quota exhaustion."""
from concurrent.futures import ThreadPoolExecutor
import logging
import time
from types import SimpleNamespace

import pytest

from agent import shared_primary_cooldown as store
from agent.agent_runtime_helpers import extract_api_error_context
from agent.error_classifier import FailoverReason, classify_api_error
from agent import fallback_cooldown as cooldown

ROUTE = ("custom:fixture", "http://127.0.0.1:8317/v1", "primary")
NOW = 1_797_200_000.0
DAY = 86_400


@pytest.fixture(autouse=True)
def clock(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(time, "time", lambda: NOW)


def monthly(reset=None):
    message = "You've reached your monthly usage limit for this billing cycle. Your quota will reset in the next cycle."
    error = Exception(message)
    error.status_code = 429
    error.body = {"error": {"type": "exceeded_current_quota_error", "message": message, "reset_at": reset}}
    classified = classify_api_error(error)
    assert classified.reason == FailoverReason.rate_limit
    return cooldown.route_reset_hint(classified, extract_api_error_context(error), error)


def test_distant_overload_is_clamped_on_disk_and_warns(caplog, monkeypatch):
    hint = "2027-01-10T00:00:00Z"
    with caplog.at_level(logging.WARNING):
        store.arm_cooldown(ROUTE, reason="overloaded", reset_at=hint)
    assert store.list_cooldowns(strict=True)[0]["reset_at"] == NOW + DAY
    assert hint in caplog.text
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    assert not store.active_cooldown(ROUTE)
    probe = store.claim_probe(ROUTE, store.read_cooldown(ROUTE)["outage_id"])
    assert store._settle_probe(ROUTE, probe.record["outage_id"], probe.token, success=False,
                               reason="overloaded", reset_at=hint)
    assert store.active_cooldown(ROUTE)["reset_at"] == time.time() + DAY


@pytest.mark.parametrize("hint", [None, "garbage", NOW - 10, NOW + 50 * DAY])
def test_monthly_exhaustion_has_one_shared_recheck(hint, monkeypatch):
    agent = SimpleNamespace(provider=ROUTE[0], base_url=ROUTE[1], model=ROUTE[2])
    assert cooldown._arm_rate_limit_cooldown(agent, FailoverReason.rate_limit, monthly(hint)) == DAY
    monkeypatch.setattr(time, "time", lambda: NOW + 301)
    record = store.active_cooldown(ROUTE)
    assert record["reset_at"] == NOW + DAY
    assert not store.active_cooldown((*ROUTE[:2], "healthy"))
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    with ThreadPoolExecutor(8) as workers:
        claims = list(workers.map(lambda _: store.claim_probe(ROUTE, record["outage_id"]), range(12)))
    owner, = [claim for claim in claims if claim.token]
    assert store.list_cooldowns(strict=True)[0]["reset_at"] > time.time()
    assert store._settle_probe(ROUTE, record["outage_id"], owner.token, success=False,
                               reason="rate_limit", reset_at=monthly())
    assert store.active_cooldown(ROUTE)["reset_at"] == time.time() + DAY
    monkeypatch.setattr(time, "time", lambda: NOW + 2 * DAY + 2)
    probe = store.claim_probe(ROUTE, record["outage_id"])
    assert store._settle_probe(ROUTE, record["outage_id"], probe.token, success=True)
    assert store.read_cooldown(ROUTE) is None


def test_authoritative_monthly_reset_survives_other_writers_and_clock_skew(monkeypatch):
    end = NOW + 31 * DAY
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly(end))
    monkeypatch.setattr(time, "time", lambda: NOW - 60)
    for reason, hint in [("overloaded", NOW + 26 * DAY), ("rate_limit", NOW + 60), ("rate_limit", monthly())]:
        store.arm_cooldown(ROUTE, reason=reason, reset_at=hint)
        assert store.active_cooldown(ROUTE)["reset_at"] == end


def test_monthly_429_advances_real_chain_once_and_holds_fallback(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import _chain_agent, KIMI, MINIMAX, h

    def respond(route, _now):
        if route == h.PRIMARY:
            raise h._billing()
        if route == KIMI:
            msg = "You've reached your monthly usage limit for this billing cycle."
            err = h._ProviderError(429, msg, retry_after="300")
            err.body = {"error": {"message": msg, "type": "exceeded_current_quota_error"}}
            raise err
        assert route == MINIMAX
        return h._ok("ok")

    for elapsed, attempts in [(0, 1), (301, 0), (DAY + 1, 1)]:
        monkeypatch.setattr(time, "time", lambda: NOW + elapsed)
        result, calls, _ = h._drive(_chain_agent("cron"), respond)
        assert result["final_response"] == "ok"
        assert [route for route, _ in calls].count(KIMI) == attempts
        record, = [r for r in store.list_cooldowns(strict=True) if r["model"] == KIMI[1]]
        assert record["reset_at"] == NOW + DAY + (elapsed if attempts else 0)


def test_recheck_is_not_recovery_and_a_confirmed_date_replaces_it(monkeypatch):
    record = store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    probe = store.claim_monthly_fallback(ROUTE)
    assert not store.claim_probe(ROUTE, record["outage_id"])
    assert store._settle_probe(ROUTE, record["outage_id"], probe.token, success=False, reason="overloaded")
    assert store.active_cooldown(ROUTE)["reset_at"] == time.time() + DAY
    end = time.time() + 90
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly(end), request_id="later")
    assert store.active_cooldown(ROUTE)["reset_at"] == end


def test_transient_limit_still_uses_short_backoff():
    error = Exception("Rate limit exceeded. Retry later.")
    error.status_code = 429
    hint = cooldown.route_reset_hint(classify_api_error(error), extract_api_error_context(error), error)
    assert store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=hint)["reset_at"] == NOW + 60

@pytest.mark.parametrize("reverse", [True, False])
def test_confirmed_renewal_beats_advisory_overload(reverse):
    writes = [("overloaded", NOW + 26 * DAY), ("rate_limit", monthly(NOW + 90))]
    for reason, hint in reversed(writes) if reverse else writes:
        store.arm_cooldown(ROUTE, reason=reason, reset_at=hint, request_id=reason)
    record = store.active_cooldown(ROUTE)
    assert record and record["reset_at"] == NOW + 90


@pytest.mark.parametrize("field,delay", [("resets_in_seconds", 300), ("reset_at", 2 * DAY)])
def test_retry_minimum_is_not_monthly_renewal(field, delay):
    from tests.agent.test_noninteractive_fallback_retry import _ProviderError
    msg = "You've reached your monthly usage limit for this billing cycle."
    err = _ProviderError(429, msg, retry_after=str(delay))
    err.body = {"error": {"message": msg, field: "unknown"}}
    hint = cooldown.route_reset_hint(classify_api_error(err), extract_api_error_context(err), err)
    record = store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=hint)
    assert record and record["reset_at"] == NOW + max(DAY, delay)
    assert record["monthly_quota"] == "recheck"


@pytest.mark.parametrize("wrapped", [True, False])
def test_response_only_renewal(wrapped):
    msg = "You've reached your monthly usage limit for this billing cycle."
    import httpx
    inner = httpx.HTTPStatusError("HTTP 429", request=httpx.Request("GET", ROUTE[1]),
                                  response=httpx.Response(429, json={
                                      "error": {"message": msg, "reset_at": NOW + 10 * DAY}}))
    err: Exception = inner
    if wrapped:
        err = Exception("provider error")
        err.__cause__ = inner
    hint = cooldown.route_reset_hint(classify_api_error(err), extract_api_error_context(err), err)
    assert hint == cooldown.MonthlyQuota(NOW + 10 * DAY, True)


def test_longer_retry_minimum_survives_concurrent_monthly_failures(monkeypatch):
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + 120)
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly())
    record = store.active_cooldown(ROUTE)
    assert record and record["reset_at"] == NOW + DAY
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=cooldown.MonthlyQuota(NOW + 2 * DAY, False))
    record = store.active_cooldown(ROUTE)
    assert record and record["reset_at"] == NOW + 2 * DAY


def test_idle_primary_requires_one_recheck(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("cron", with_fallback=False)
    route = store.live_route_from_agent(agent)
    store.arm_cooldown(route, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + 3 * DAY)
    owner = store.claim_monthly_fallback(route)
    assert owner.token
    result, calls, _ = h._drive(agent, lambda *_: h._ok("unexpected"))
    assert not calls and result["failure_reason"] == "rate_limit"
    monkeypatch.setattr(time, "time", lambda: NOW + 4 * DAY)

    def recover(*args):
        # _drive replaces the provider wrapper that normally settles successful requests.
        response = h._ok("recovered")
        assert store.primary_probe_is_owned(agent)
        assert store.complete_primary_recovery(agent)
        return response

    result, calls, _ = h._drive(agent, recover)
    assert len(calls) == 1 and result["final_response"] == "recovered"
    assert store.read_cooldown(route) is None


def test_monthly_last_route_does_not_spend_retry_budget():
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("cron", with_fallback=False)
    def request(*args):
        raise h._ProviderError(429, "You've reached your monthly usage limit for this billing cycle.")
    result, calls, _ = h._drive(agent, request)
    assert len(calls) == 1 and result["failed"]
    result, calls, _ = h._drive(agent, request)
    assert not calls and result["failure_reason"] == "rate_limit"


def test_raw_overload_header_survives_extraction(caplog):
    from tests.agent.test_noninteractive_fallback_retry import _ProviderError
    err = _ProviderError(529, "overloaded", retry_after="172800")
    err.body = {"error": {"reset_at": "unknown"}}
    hint = cooldown.route_reset_hint(classify_api_error(err), extract_api_error_context(err), err)
    store.arm_cooldown(ROUTE, reason="overloaded", reset_at=hint)
    record = store.active_cooldown(ROUTE)
    assert record and record["reset_at"] == NOW + DAY
    assert "172800" in caplog.text


@pytest.mark.parametrize("reason", [FailoverReason.timeout, FailoverReason.server_error, "cancel"])
def test_fallback_probe_exit(reason, monkeypatch):
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    claim = store.claim_monthly_fallback(ROUTE)
    agent = SimpleNamespace(provider=ROUTE[0], base_url=ROUTE[1], model=ROUTE[2],
                            _fallback_activated=True, _shared_fallback_cooldown_record=claim.record)
    if reason == "cancel":
        store.settle_primary_probe_on_exit(agent, reason=reason)
    else:
        cooldown._arm_rate_limit_cooldown(agent, reason)
    record = store.read_cooldown(ROUTE)
    assert record and not record.get("probe_owner")
    assert record["reset_at"] == (NOW + DAY if reason == "cancel" else time.time() + DAY)


def test_monthly_hold_during_tool_round_preserves_rate_limit(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import _chain_agent, KIMI, h

    cached, other = _chain_agent("cron"), _chain_agent("cron")
    store.arm_cooldown(store.route_from_agent(cached), reason="rate_limit", reset_at=NOW + 2 * DAY)
    for agent in (cached, other):
        h._drive(agent, h._primary_down_fallback_up(h._billing))
        assert (agent.provider, agent.model) == KIMI
    cached._fallback_chain = cached._fallback_chain[:1]

    cached.valid_tool_names = {"web_search"}
    cached.tools = [{"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}]

    def request(route, now):
        response = h._ok("")
        response.choices[0].finish_reason = "tool_calls"
        response.choices[0].message.tool_calls = [SimpleNamespace(
            id="lookup", type="function", function=SimpleNamespace(name="web_search", arguments="{}"),
        )]
        return response

    def tool(*args, **kwargs):
        cooldown._arm_rate_limit_cooldown(other, FailoverReason.rate_limit, monthly())
        return "lookup complete"

    monkeypatch.setattr("model_tools.handle_function_call", tool)
    result, calls, _ = h._drive(cached, request)
    assert [route for route, _ in calls] == [KIMI]
    assert any(m.get("tool_call_id") == "lookup" for m in result["messages"])
    assert result["failed"] and result["failure_reason"] == "rate_limit"
    assert "quota" in result["final_response"].lower()


@pytest.mark.parametrize("mode", ["advance", "exhausted", "preflight"])
def test_cached_fallback_obeys_another_agents_monthly_hold(mode, monkeypatch):
    from functools import wraps
    from agent import conversation_loop
    from tests.agent.test_quota_429_advances_chain import _chain_agent, KIMI, MINIMAX, h

    cached = _chain_agent("cron")
    store.arm_cooldown(store.route_from_agent(cached), reason="rate_limit", reset_at=NOW + 2 * DAY)
    h._drive(cached, h._primary_down_fallback_up(h._billing))
    assert (cached.provider, cached.model) == KIMI
    other = _chain_agent("cron")
    h._drive(other, h._primary_down_fallback_up(h._billing))
    cooldown._arm_rate_limit_cooldown(other, FailoverReason.rate_limit, monthly())
    route = store.live_route_from_agent(cached)
    if mode == "exhausted":
        cached._fallback_chain = cached._fallback_chain[:1]
    if mode == "preflight":
        monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    prompts = []
    gate = conversation_loop.run_preflight_gate

    @wraps(gate)
    def observe(agent, **kwargs):
        verdict = gate(agent, **kwargs)
        prompts.append(kwargs["api_messages"][0]["content"])
        if mode == "preflight":
            record = store.read_cooldown(route)
            assert record and record.get("probe_owner")
            verdict.action = "return"
            verdict.result = {"failed": True, "error": "deferred", "messages": kwargs["messages"]}
        return verdict

    monkeypatch.setattr(conversation_loop, "run_preflight_gate", observe)
    result, calls, _ = h._drive(cached, h._primary_down_fallback_up(h._billing))
    if mode == "exhausted":
        assert not calls and result["failed"] and result["failure_reason"] == "rate_limit"
        assert "quota" in result["final_response"].lower()
    elif mode == "preflight":
        assert not calls and result["error"] == "deferred"
        record = store.read_cooldown(route)
        assert record and not record.get("probe_owner")
    else:
        assert result["final_response"] == "served by fallback"
        assert [route for route, _ in calls] == [MINIMAX]
        assert MINIMAX[1] in prompts[0]


def test_invalid_legacy_overload_is_not_repaired_into_a_hold():
    store.arm_cooldown(ROUTE, reason="overloaded", reset_at=NOW + 100)
    with store._locked_state() as (path, state):
        next(iter(state["routes"].values()))["reset_at"] = 1e20
        store._write_state(path, state)
    assert not store.list_cooldowns(strict=True)


def test_attended_monthly_limit_does_not_restart_on_short_header(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import h
    monkeypatch.setattr("agent.attended_reset_wait.applies_to_turn", lambda agent: True)
    agent = h._agent("telegram", with_fallback=False)
    monkeypatch.setattr(agent, "_attended_reset_wait_s", 60, raising=False)

    def request(*args):
        if getattr(agent, "_attended_wait_cycles", 0):
            return h._ok("unexpected retry")
        raise h._ProviderError(429, "You've reached your monthly usage limit for this billing cycle.", "30")

    result, calls, sleeps = h._drive(agent, request)
    assert len(calls) == 1 and not sleeps and result["failed"]


@pytest.mark.parametrize("independent", [False, True])
def test_failed_monthly_fallback_probe_spends_route(monkeypatch, independent):
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("cron")
    h._drive(agent, h._primary_down_fallback_up(h._billing))
    route = store.live_route_from_agent(agent)
    assert route[2] == h.FALLBACK[1]
    store.arm_cooldown(store.route_from_agent(agent), reason="rate_limit", reset_at=NOW + 2 * DAY)
    store.arm_cooldown(route, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    attempts = []

    def request(current, _now):
        attempts.append(current)
        if len(attempts) > 1:
            return h._ok("unexpected retry")
        if independent:
            monkeypatch.setattr(agent, "_turn_independent_attempt_active", True, raising=False)
            raise h._ProviderError(429, "You've reached your monthly usage limit for this billing cycle.")
        raise h._ProviderError(529, "overloaded")

    result, _, _ = h._drive(agent, request)
    assert attempts == [h.FALLBACK] and result["failed"]
    record = store.active_cooldown(route)
    assert record and not record.get("probe_owner") and record["reset_at"] == time.time() + DAY


@pytest.mark.parametrize("probe", [False, True])
@pytest.mark.parametrize("status, message", [
    (429, "You've reached your monthly usage limit for this billing cycle."),
    (529, "overloaded"), (503, "Service Unavailable"), (429, "overloaded"),
])
def test_retry_upgrades_transient_window(monkeypatch, caplog, probe, status, message):
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("telegram", with_fallback=probe)
    route = store.live_route_from_agent(agent)
    if probe:
        store.arm_cooldown(route, reason="rate_limit")
        monkeypatch.setattr(time, "time", lambda: NOW + 61)
        monkeypatch.setattr("agent.chat_completion_helpers._bind_fallback_candidate", lambda *a, **kw: False)
    monthly_limit = "monthly" in message
    second = h._ProviderError(status, message) if monthly_limit else h._ProviderError(status, message, "172800")
    errors = iter([h._rate_limited(), second])

    def request(*args):
        raise next(errors, second)

    _, calls, _ = h._drive(agent, request)
    assert len(calls) == 2 if monthly_limit else len(calls) >= 2
    record = store.active_cooldown(route)
    assert record and record["reset_at"] == time.time() + DAY
    if not monthly_limit:
        assert "172800" in caplog.text


@pytest.mark.parametrize("probe", [False, True])
def test_first_overload_survives_headerless_retry_with_pending_fallback(caplog, monkeypatch, probe):
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("telegram")
    monkeypatch.setattr(agent, "_api_max_retries", 2)
    primary = store.live_route_from_agent(agent)
    if probe:
        # A due ordinary backoff makes this turn the primary's half-open probe.
        store.arm_cooldown(primary, reason="rate_limit")
        monkeypatch.setattr(time, "time", lambda: NOW + 61)
    hints = iter(["172800", None])

    def respond(route, _now):
        if route == h.PRIMARY:
            raise h._ProviderError(503, "Service Unavailable", next(hints))
        return h._ok("served")

    _, calls, _ = h._drive(agent, respond)
    assert [route for route, _ in calls] == [h.PRIMARY, h.PRIMARY, h.FALLBACK]
    record = store.active_cooldown(primary)
    assert record and record["reset_at"] == time.time() + DAY
    assert "172800" in caplog.text


def test_voice_replaces_fallback_probe_and_records_own_limit(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import _chain_agent, KIMI, MINIMAX, h
    agent = _chain_agent("telegram")
    leased = (KIMI[0], h._FALLBACK_BASE, KIMI[1])
    store.arm_cooldown(leased, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    store.arm_cooldown(store.live_route_from_agent(agent), reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(agent, "_voice_turn_pending", True, raising=False)
    monkeypatch.setattr("agent.auxiliary_task_config._get_auxiliary_task_config", lambda *a, **kw: {
        "provider": h.FALLBACK[0], "model": h.FALLBACK[1], "base_url": h._FALLBACK_BASE,
    })
    routes = []

    def respond(route, _now):
        if route == h.FALLBACK:
            routes.append(store.live_route_from_agent(agent))
            raise h._ProviderError(429, "You've reached your monthly usage limit for this billing cycle.")
        return h._ok("served")

    _, calls, _ = h._drive(agent, respond)
    assert [route for route, _ in calls] == [h.FALLBACK, MINIMAX]
    held = store.active_cooldown(routes[0])
    assert held and held["monthly_quota"]
    assert store.claim_monthly_fallback(leased).token


def test_voice_failure_does_not_consume_primary_probe(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import h
    from agent import voice_turn_route
    agent = h._agent("telegram")
    primary = store.live_route_from_agent(agent)
    h._drive(agent, h._primary_down_fallback_up(h._billing))
    store.arm_cooldown(primary, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    monkeypatch.setattr(agent, "_voice_turn_pending", True, raising=False)
    begin = voice_turn_route.begin_voice_turn_route

    def check_claim(current, messages, prompt):
        assert store.primary_probe_is_owned(current)
        return begin(current, messages, prompt)

    monkeypatch.setattr(voice_turn_route, "begin_voice_turn_route", check_claim)
    monkeypatch.setattr("agent.auxiliary_task_config._get_auxiliary_task_config", lambda *a, **kw: {
        "provider": h.FALLBACK[0], "model": h.FALLBACK[1], "base_url": h._FALLBACK_BASE,
    })
    routes = []

    def request(*args):
        routes.append(store.live_route_from_agent(agent))
        raise h._ProviderError(429, "You've reached your monthly usage limit for this billing cycle.")

    _, calls, _ = h._drive(agent, request)
    assert [r for r, _ in calls] == [h.FALLBACK]
    held = store.active_cooldown(routes[0])
    assert held and held["monthly_quota"]
    assert store.claim_monthly_fallback(primary).token


@pytest.mark.parametrize("recheck", [False, True])
def test_monthly_minimum_does_not_defer_fallback(monkeypatch, recheck):
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("telegram")
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: {"fallback": {"min_switch_reset_seconds": 120}})
    error = h._ProviderError(429, "You've reached your monthly usage limit for this billing cycle.", "30")
    if recheck:
        h._drive(agent, h._primary_down_fallback_up(h._billing))
        store.arm_cooldown(store.route_from_agent(agent), reason="rate_limit", reset_at=monthly())
        monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
        error = h._ProviderError(429, "rate limit exceeded", "30")
    _, calls, _ = h._drive(agent, h._primary_down_fallback_up(lambda: error))
    assert [route for route, _ in calls] == [h.PRIMARY, h.FALLBACK]


@pytest.mark.parametrize("trigger", ["expiry", "peer", "monthly"])
def test_hold_does_not_buy_another_switch(trigger):
    from tests.agent.test_quota_429_advances_chain import _chain_agent, KIMI, h
    agent = _chain_agent("cron")
    agent._api_max_retries = 1
    if trigger == "expiry":
        agent._noninteractive_transient_retry_window_seconds = 2
    attempts = []

    def request(current, _now):
        if current == h.PRIMARY:
            raise h._billing()
        if current == KIMI:
            attempts.append(current)
            if trigger == "peer":
                store.arm_cooldown(store.live_route_from_agent(agent), reason="rate_limit", reset_at=monthly())
            if trigger == "monthly" and len(attempts) > 1:
                raise h._ProviderError(429, "You've reached your monthly usage limit for this billing cycle.")
            raise h._ProviderError(500, "server error")
        return h._ok("unexpected switch")

    _, calls, _ = h._drive(agent, request)
    assert [route for route, _ in calls] == [h.PRIMARY] + [KIMI] * (1 if trigger == "peer" else 2)


def test_probe_does_not_spend_chain_restarts(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import _chain_agent, KIMI, MINIMAX, h
    agent = _chain_agent("cron")
    route = (KIMI[0], h._FALLBACK_BASE, KIMI[1])
    store.arm_cooldown(route, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)

    def request(current, _now):
        if current == h.PRIMARY:
            raise h._billing()
        if current == KIMI:
            raise h._ProviderError(500, "server error")
        return h._ok("healthy")

    result, calls, _ = h._drive(agent, request)
    assert [r for r, _ in calls] == [h.PRIMARY, KIMI, MINIMAX]
    assert result["final_response"] == "healthy"


@pytest.mark.parametrize("fallback", [True, False])
def test_competing_hold_before_retry(fallback):
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("cron", with_fallback=fallback)
    route = store.live_route_from_agent(agent)

    def request(current, _now):
        if current == h.PRIMARY and not store.get_cooldown(route):
            store.arm_cooldown(route, reason="rate_limit", reset_at=monthly(), request_id="peer")
            raise h._ProviderError(500, "server error")
        return h._ok("served")

    result, calls, sleeps = h._drive(agent, request)
    assert sleeps
    assert [r for r, _ in calls] == ([h.PRIMARY, h.FALLBACK] if fallback else [h.PRIMARY])
    assert result["final_response"] == "served" if fallback else result["failure_reason"] == "rate_limit"


@pytest.mark.parametrize("auxiliary", [True, False])
def test_live_probe_ownership_after_binding(monkeypatch, auxiliary):
    from agent.shared_primary_probe_runtime import claim_primary_probe
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("cron")
    route = store.live_route_from_agent(agent)
    record = store.arm_cooldown(route, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(time, "time", lambda: NOW + DAY + 1)
    if auxiliary:
        monkeypatch.setattr(agent, "_fallback_activated", True, raising=False)
    else:
        monkeypatch.setattr(agent, "_shared_primary_cooldown_record", record, raising=False)
        assert claim_primary_probe(agent, "expired").token
    assert store.admit_live_route(agent)
    if auxiliary:
        assert store.complete_primary_recovery(agent)
        assert store.read_cooldown(route) is None
    else:
        assert store.monthly_probe_failed(agent, FailoverReason.rate_limit)


@pytest.mark.parametrize("held", ["backoff", "recheck"])
def test_renewal_from_another_binding_supersedes_an_older_probe(monkeypatch, held):
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly() if held == "recheck" else None)
    monkeypatch.setattr(time, "time", lambda: NOW + (DAY + 1 if held == "recheck" else 61))
    record = store.read_cooldown(ROUTE)
    assert record
    probe = store.claim_probe(ROUTE, record["outage_id"])
    assert probe.token
    end = time.time() + 10 * DAY
    store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=monthly(end), request_id="fallback")
    assert not store._settle_probe(ROUTE, record["outage_id"], probe.token, success=False, reason="server_error")
    current = store.active_cooldown(ROUTE)
    assert current["reset_at"] == end and current["monthly_quota"] == "confirmed"
    assert not current.get("probe_owner")


@pytest.mark.parametrize("wrapped", [True, False])
def test_top_level_cycle_reset_beside_nested_error(wrapped):
    import httpx
    msg = "You've reached your monthly usage limit for this billing cycle."
    inner = httpx.HTTPStatusError("HTTP 429", request=httpx.Request("GET", ROUTE[1]), response=httpx.Response(
        429, json={"error": {"message": msg}, "reset_at": NOW + 10 * DAY}))
    err: Exception = inner
    if wrapped:
        err = Exception("provider error")
        err.__cause__ = inner
    hint = cooldown.route_reset_hint(classify_api_error(err), extract_api_error_context(err), err)
    assert hint == cooldown.MonthlyQuota(NOW + 10 * DAY, True)


@pytest.mark.parametrize("message, held", [
    ("You've reached your monthly usage limit.", "recheck"),
    ("Monthly usage limit reached. Upgrade your plan.", "recheck"),
    ("Rate limit exceeded. Retry later.", None),
])
def test_monthly_wording_without_billing_cycle_suffix(message, held):
    from tests.agent.test_noninteractive_fallback_retry import _ProviderError
    err = _ProviderError(429, message, retry_after="300")
    classified = classify_api_error(err)
    assert classified.reason == FailoverReason.rate_limit
    hint = cooldown.route_reset_hint(classified, extract_api_error_context(err), err)
    record = store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=hint)
    assert record.get("monthly_quota") == held
    assert record["reset_at"] == (NOW + DAY if held else NOW + 300)


def test_credential_billing_is_not_a_monthly_route_limit():
    from tests.agent.test_noninteractive_fallback_retry import _ProviderError
    classified = classify_api_error(_ProviderError(402, "Insufficient credits. Add more credits to continue."))
    assert classified.reason == FailoverReason.billing
    assert not (classified.error_context or {}).get("monthly_quota")


def test_held_voice_route_keeps_the_healthy_session_model(monkeypatch):
    from tests.agent.test_quota_429_advances_chain import h
    agent = h._agent("telegram", with_fallback=False)
    voice = (h.FALLBACK[0], h._FALLBACK_BASE, h.FALLBACK[1])
    store.arm_cooldown(voice, reason="rate_limit", reset_at=monthly())
    monkeypatch.setattr(agent, "_voice_turn_pending", True, raising=False)
    monkeypatch.setattr("agent.auxiliary_task_config._get_auxiliary_task_config", lambda *a, **kw: {
        "provider": h.FALLBACK[0], "model": h.FALLBACK[1], "base_url": h._FALLBACK_BASE,
    })
    result, calls, _ = h._drive(agent, lambda *_: h._ok("served by session model"))
    assert [route for route, _ in calls] == [h.PRIMARY]
    assert result["final_response"] == "served by session model"
