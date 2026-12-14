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
    return cooldown.route_reset_hint(classified, extract_api_error_context(error))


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
    hint = cooldown.route_reset_hint(classify_api_error(error), extract_api_error_context(error))
    assert store.arm_cooldown(ROUTE, reason="rate_limit", reset_at=hint)["reset_at"] == NOW + 60
