"""2026-12-08: a transient overload became a four-hour host-wide ban.

Hundreds of kanban workers share one breaker record per route. Each one's own streak fed the
shared level until ``backoff_count`` reached 266, and every failure that landed inside the
window pushed its end back again, so one overload benched the route for ``60 * 2**266``
seconds. Attended turns then skipped each fallback with "has an active shared cooldown" and
failed in under a second as "fallback chain exhausted".

Two properties, each with the regression it came from:

- a cooldown with no provider reset stays short no matter how many processes feed it, while a
  provider-declared reset keeps the time the provider gave;
- a turn a person is waiting on makes a real request on the earliest-expiring backoff-held
  route before the chain counts as exhausted; machine-paced turns keep honouring the breaker.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import shared_primary_cooldown as spc
from agent.error_classifier import FailoverReason
from hermes_time import deadline_clock
from tests.agent import _shared_cooldown_stub as harness

ROOT = Path(__file__).resolve().parents[2]

# The live gpt-6.2-sol record at 10:14: level 303, reason overloaded, four hours out.
_SOL = ("custom:openai-proxy", "http://127.0.0.1:8317/v1", "gpt-6.2-sol")
_CAP = spc._NO_RESET_COOLDOWN_SECONDS


def _key(route):
    return spc.route_key(provider=route[0], base_url=route[1], model=route[2])


def _inflated(*, recorded_ago: float) -> None:
    """Write the record the incident left behind: an overload at level 303 with four hours left."""
    now = time.time()
    with spc._locked_state() as (path, state):
        state["routes"][_key(_SOL)] = {
            **spc._route_fields(_SOL),
            "reset_at": now - recorded_ago + 14_400,
            "recorded_at": now - recorded_ago,
            "reason": "overloaded",
            "source": "backoff",
            "backoff_count": 303,
            "notice_claimed": True,
            "outage_id": "1796753514.076797-31148-482029072384",
        }
        spc._write_state(path, state)


def _lapse(route, *, window: float) -> None:
    """Move the record's window into the past, as if the half-open probe just ran."""
    with spc._locked_state() as (path, state):
        entry = state["routes"][_key(route)]
        entry["reset_at"] = time.time() - 1
        entry["recorded_at"] = entry["reset_at"] - window
        spc._write_state(path, state)


# ── The shared record: a reset-less cooldown stays short ───────────────────────────────────

def test_inflated_overload_record_gives_a_short_cooldown():
    """The incident's record, read back a hundred seconds after it was written: no longer four
    hours, and a failure that lands inside it neither escalates nor extends."""
    _inflated(recorded_ago=100)
    entry = spc.active_cooldown(_SOL)
    assert entry is not None
    assert entry["backoff_count"] <= spc._MAX_BACKOFF_COUNT
    assert entry["reset_at"] - entry["recorded_at"] == _CAP
    assert entry["reset_at"] - time.time() <= _CAP - 100 + 1
    rearmed = spc.arm_cooldown(_SOL, reason="overloaded", request_id="req-1")
    assert rearmed is not None
    assert rearmed["reset_at"] == entry["reset_at"]
    assert rearmed["backoff_count"] == entry["backoff_count"]
    # The window lapsed and the route really is overloaded again: one more level, still short.
    _lapse(_SOL, window=_CAP)
    again = spc.arm_cooldown(_SOL, reason="overloaded", request_id="req-2")
    assert again is not None
    assert again["backoff_count"] <= spc._MAX_BACKOFF_COUNT + 1
    assert again["reset_at"] - again["recorded_at"] == _CAP
    assert again["source"] == "backoff" and again["reason"] == "overloaded"


def test_inflated_record_older_than_the_cap_no_longer_holds_the_route():
    """No manual reset needed: a record written more than five minutes ago is already over."""
    _inflated(recorded_ago=400)
    assert spc.active_cooldown(_SOL) is None
    reread = spc.read_cooldown(_SOL)
    assert reread is not None and reread["backoff_count"] == spc._MAX_BACKOFF_COUNT
    assert reread["reset_at"] < time.time()


def test_worker_streaks_do_not_compound_in_the_shared_record():
    """Every worker re-arms with its own in-memory level; the record used to take the maximum,
    so fifty workers walked one route from level 300 to level 350."""
    for worker in range(50):
        for lapsed in (False, True):
            if lapsed:
                _lapse(_SOL, window=_CAP)
            entry = spc.arm_cooldown(_SOL, reason="overloaded", backoff_count=300 + worker,
                                     request_id=f"worker-{worker}-{int(lapsed)}")
            assert entry is not None
            assert entry["backoff_count"] <= spc._MAX_BACKOFF_COUNT + 1, (worker, lapsed)
            assert entry["reset_at"] - entry["recorded_at"] <= _CAP


def test_an_agents_own_level_cannot_seed_a_new_outage():
    """No record, an in-memory streak of ten: the shared outage starts at the first level."""
    agent_level = 10
    entry = spc.arm_cooldown(_SOL, reason="rate_limit", backoff_count=agent_level, request_id="req-1")
    assert entry is not None and entry["backoff_count"] == 1
    assert entry["reset_at"] - entry["recorded_at"] == 60


def test_in_flight_failures_never_push_the_window_back():
    """A busy host retries a cooled route continuously. Each in-flight failure used to re-base
    the window on "now", so the half-open probe never came due."""
    spc.arm_cooldown(_SOL, reason="overloaded", request_id="probe-1")
    _lapse(_SOL, window=60)
    second = spc.arm_cooldown(_SOL, reason="overloaded", request_id="probe-2")
    assert second is not None and second["backoff_count"] == 2
    # A hundred seconds into the 120 s window, twenty requests already in flight fail in a row.
    with spc._locked_state() as (path, state):
        row = state["routes"][_key(_SOL)]
        row["reset_at"] = time.time() + 20
        row["recorded_at"] = row["reset_at"] - 120
        spc._write_state(path, state)
    before = spc.read_cooldown(_SOL)
    for n in range(20):
        entry = spc.arm_cooldown(_SOL, reason="overloaded", request_id=f"in-flight-{n}")
        assert entry is not None
        assert (entry["reset_at"], entry["recorded_at"]) == (before["reset_at"], before["recorded_at"])
        assert entry["backoff_count"] == 2
    hinted = spc.arm_cooldown(_SOL, reason="overloaded", reset_at=time.time() + 3, request_id="in-flight-hint")
    assert hinted is not None and hinted["reset_at"] == before["reset_at"]
    assert hinted["source"] == "backoff"
    # A longer provider reset is evidence, not a re-base: it still extends the window.
    wall = spc.arm_cooldown(_SOL, reason="rate_limit", reset_at=time.time() + 7200, request_id="in-flight-wall")
    assert wall is not None and wall["reset_at"] - time.time() > 7100
    assert wall["source"] == "provider_reset"


@pytest.mark.parametrize("hours", [12, 30, 5 * 24])
def test_provider_declared_resets_keep_the_time_the_provider_gave(hours):
    """A provider reset is kept up to the 24 h stored ceiling; a longer wall is re-probed daily."""
    now = time.time()
    reset_at = min(now + hours * 3600, now + spc._MAX_STORED_RESET_SECONDS)
    entry = spc.arm_cooldown(_SOL, reason="rate_limit", reset_at=now + hours * 3600, request_id="req-1")
    assert entry is not None and entry["source"] == "provider_reset"
    assert abs(entry["reset_at"] - reset_at) < 1
    # A record an old release wrote with an inflated level: only the level is clamped.
    with spc._locked_state() as (path, state):
        state["routes"][_key(_SOL)]["backoff_count"] = 300
        spc._write_state(path, state)
    reread = spc.active_cooldown(_SOL)
    assert reread is not None
    assert abs(reread["reset_at"] - reset_at) < 1
    assert reread["backoff_count"] <= spc._MAX_BACKOFF_COUNT
    assert reread["source"] == "provider_reset"
    # A reset-less failure inside the wall is in flight: the wall stands.
    inside = spc.arm_cooldown(_SOL, reason="overloaded", request_id="req-2")
    assert inside is not None and abs(inside["reset_at"] - reset_at) < 1


def test_in_memory_ladder_shares_the_record_cap():
    """The in-memory ladder only runs when the record cannot be written; it must not outlive
    what the record would accept."""
    from agent.fallback_cooldown import _arm_rate_limit_cooldown
    agent = SimpleNamespace(
        provider="custom", model="gpt-6.2-sol", base_url=_SOL[1], api_mode="chat_completions",
        platform="cli", _rate_limit_backoff_count=10, _rate_limited_until=0,
    )
    with patch("agent.shared_primary_cooldown.arm_cooldown", side_effect=OSError("read-only state dir")):
        before = deadline_clock()
        armed = _arm_rate_limit_cooldown(agent, FailoverReason.rate_limit)
    assert armed == _CAP
    assert agent._rate_limited_until == pytest.approx(before + _CAP, abs=1)


# ── The walk: an attended turn makes a real attempt ────────────────────────────────────────

_URL = "http://127.0.0.1:8317/v1"
# Chain order and remaining shared cooldown, in seconds. The earliest expiring route is last.
_HELD = {"cooled-late": 300, "cooled-mid": 120, "cooled-soon": 45}


def _chain():
    return [
        {"provider": "custom", "model": model, "base_url": _URL, "api_key": "fixture",
         "api_mode": "chat_completions"}
        for model in _HELD
    ]


def _agent(platform="telegram", **attrs):
    from run_agent import AIAgent
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="primary-key", base_url=_URL, provider="custom", model="primary-model",
            api_mode="chat_completions", quiet_mode=True, skip_context_files=True,
            skip_memory=True, fallback_model=_chain(), platform=platform,
        )
    agent.client = MagicMock()
    agent._pending_fallback_notice = None
    for name, value in attrs.items():
        setattr(agent, name, value)
    return agent


def _hold(model, *, remaining, source="backoff", reason="overloaded"):
    """Arm a route the way another process would have left it, with ``remaining`` seconds on it."""
    route = ("custom", _URL, model)
    spc.arm_cooldown(route, reason=reason, request_id=f"other-process-{model}")
    with spc._locked_state() as (path, state):
        entry = state["routes"][_key(route)]
        entry.update({"reset_at": time.time() + remaining, "recorded_at": time.time() + remaining - 60,
                      "source": source, "reason": reason})
        spc._write_state(path, state)
    return spc.read_cooldown(route)


def _walk(agent, reason=FailoverReason.overloaded, **kwargs):
    """Run the walk with client construction stubbed; report (switched, models a client was built for)."""
    resolved = []

    def _resolve(_provider, model=None, **_kw):
        resolved.append(model)
        client = MagicMock()
        client.base_url = _URL
        client.api_key = "fallback-key"
        return client, model

    with patch("agent.auxiliary_client.resolve_provider_client", side_effect=_resolve):
        switched = agent._try_activate_fallback(reason, **kwargs)
    return switched, resolved


def _hold_every_fallback(**overrides):
    for model, remaining in _HELD.items():
        _hold(model, **{"remaining": remaining, **overrides.get(model, {})})


@pytest.mark.parametrize("platform,attrs,source,expected", [
    ("telegram", {}, None, True),
    ("slack", {}, None, True),
    ("cli", {}, None, True),
    ("discord", {}, None, True),  # a messaging platform nobody listed yet is a person too
    ("kanban", {}, None, False),
    ("cron", {}, None, False),
    ("subagent", {}, None, False),
    ("telegram", {"side_agent": True}, None, False),
    ("telegram", {"_delegate_depth": 2}, None, False),
    ("telegram", {}, "kanban", False),  # a worker whose platform carries the chat it serves
    ("cli", {}, "oneshot", False),
    ("", {}, None, False),
])
def test_attended_turn_is_a_person_waiting(platform, attrs, source, expected, monkeypatch):
    from agent.fallback_cooldown import attended_turn
    if source is None:
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
    else:
        monkeypatch.setenv("HERMES_SESSION_SOURCE", source)
    agent = SimpleNamespace(platform=platform, **attrs) if platform else SimpleNamespace(**attrs)
    assert attended_turn(agent) is expected


def test_attended_turn_makes_one_real_attempt_on_the_earliest_expiring_route():
    agent = _agent()
    _hold_every_fallback()
    switched, resolved = _walk(agent)
    assert switched is True
    assert agent.model == "cooled-soon"  # 45 s left, not the chain's first entry
    assert resolved == ["cooled-soon"]


def test_adoption_switches_to_the_earliest_expiring_route_without_calling_the_primary():
    """A cached agent at turn start: the primary is benched by another process and so is every
    fallback. The turn used to go to the cooled primary and fail there."""
    agent = _agent()
    _hold_every_fallback()
    primary = _hold("primary-model", remaining=300)
    switched, resolved = _walk(agent, _shared_cooldown_record=primary)
    assert switched is True and agent.model == "cooled-soon"
    assert resolved == ["cooled-soon"]
    # One notice per outage: adopting another session's outage stays silent, as for any fallback.
    assert list(agent._pending_fallback_notice or []) == []


def test_adoption_keeps_the_turn_on_a_primary_that_recovers_first():
    """"On the primary or the earliest-expiring route": when the primary's own backoff ends
    first, staying on it is the earliest-expiring choice and its next request is the attempt."""
    agent = _agent()
    _hold_every_fallback()
    primary = _hold("primary-model", remaining=20)
    switched, resolved = _walk(agent, _shared_cooldown_record=primary)
    assert switched is False and agent.model == "primary-model"
    assert resolved == []


@pytest.mark.parametrize("platform,attrs,source", [
    ("kanban", {}, None),
    ("cron", {}, None),
    ("subagent", {}, None),
    ("telegram", {"side_agent": True}, None),
    ("telegram", {"_delegate_depth": 1}, None),
    ("telegram", {}, "kanban"),
])
def test_machine_paced_turns_keep_honouring_the_shared_cooldown(platform, attrs, source, monkeypatch, caplog):
    if source is None:
        monkeypatch.delenv("HERMES_SESSION_SOURCE", raising=False)
    else:
        monkeypatch.setenv("HERMES_SESSION_SOURCE", source)
    agent = _agent(platform, **attrs)
    _hold_every_fallback()
    with caplog.at_level("INFO"):
        switched, resolved = _walk(agent)
    assert switched is False and agent.model == "primary-model"
    assert resolved == [] and agent._turn_fallback_chain_exhausted is True
    assert "attended turn makes one" not in caplog.text
    assert [m for m in _HELD if "has an active shared cooldown" in caplog.text and m in caplog.text] == list(_HELD)


def test_each_backoff_held_route_is_tried_once_per_turn():
    """Earliest first, one real request each, and then the chain really is exhausted. A route
    the turn already ran a request on is never offered again, including the one just left."""
    from agent.fallback_endpoint_domain import note_route_request
    agent = _agent()
    _hold_every_fallback()
    walks = []
    for _ in range(4):
        switched, resolved = _walk(agent)
        walks.append((switched, agent.model, resolved))
        note_route_request(agent)  # the production request boundary, before the request is sent
    assert walks == [
        (True, "cooled-soon", ["cooled-soon"]),
        (True, "cooled-mid", ["cooled-mid"]),
        (True, "cooled-late", ["cooled-late"]),
        (False, "cooled-late", []),
    ]
    assert agent._turn_fallback_chain_exhausted is True
    assert len(agent._turn_attempted_routes) == 3


def test_provider_declared_resets_are_never_overridden():
    agent = _agent()
    _hold_every_fallback(**{model: {"source": "provider_reset", "reason": "rate_limit", "remaining": 30}
                            for model in _HELD})
    switched, resolved = _walk(agent)
    assert switched is False and agent.model == "primary-model" and resolved == []


def test_a_quota_wall_does_not_hide_a_route_held_only_by_our_backoff():
    agent = _agent()
    _hold_every_fallback(**{
        "cooled-late": {"source": "provider_reset", "reason": "rate_limit", "remaining": 400},
        "cooled-soon": {"source": "provider_reset", "reason": "rate_limit", "remaining": 30},
    })
    switched, resolved = _walk(agent)
    assert switched is True and resolved == ["cooled-mid"]


def test_a_free_route_is_used_before_any_held_one():
    """The guarantee is a floor, not a preference: an uncooled fallback still wins."""
    agent = _agent()
    _hold_every_fallback(**{"cooled-mid": {"remaining": 0}})  # its window is over
    switched, resolved = _walk(agent)
    assert switched is True and resolved == ["cooled-mid"]


# ── Real turns against the loopback stub ───────────────────────────────────────────────────

_ARM_CHILD = r'''
import json, sys, time
from agent import shared_primary_cooldown as spc
url, plan = sys.argv[1], json.loads(sys.argv[2])
now = time.time()
for model, remaining in plan.items():
    route = ("custom", url, model)
    spc.arm_cooldown(route, reason="overloaded", request_id=f"other-process-{model}")
    with spc._locked_state() as (path, state):
        entry = state["routes"][spc.route_key(provider=route[0], base_url=url, model=model)]
        entry.update({"reset_at": now + remaining, "recorded_at": now + remaining - 60})
        spc._write_state(path, state)
print(json.dumps({"armed": sorted(plan)}))
'''

_TURN_CHILD = r'''
import json, sys
from run_agent import AIAgent
url, platform = sys.argv[1:3]
chain = [{"provider": "custom", "model": m, "base_url": url, "api_key": "fixture", "api_mode": "chat_completions"}
         for m in ("cooled-late", "cooled-soon", "cooled-mid")]
agent = AIAgent(
    api_key="fixture", base_url=url, provider="custom", model="primary-model",
    api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
    enabled_toolsets=[], fallback_model=chain, max_iterations=3, platform=platform,
)
try:
    result = agent.run_conversation("hello")
finally:
    agent.close()
print(json.dumps({
    "model": agent.model, "final_response": result.get("final_response"),
    "failed": bool(result.get("failed")),
}))
'''


def _child(home: Path, code: str, *argv: str) -> dict:
    env = os.environ.copy()
    env.update({"HERMES_HOME": str(home), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"})
    for key in ("HERMES_SESSION_SOURCE", "HERMES_SINGLE_QUERY_SESSION", "OPENAI_API_KEY",
                "OPENROUTER_API_KEY", "ANTHROPIC_API_KEY"):
        env.pop(key, None)
    done = subprocess.run([sys.executable, "-c", code, *argv], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=180, check=False)
    if done.returncode != 0:
        raise AssertionError(f"child failed ({done.returncode}):\n{done.stdout}\n{done.stderr}")
    return json.loads(done.stdout.strip().splitlines()[-1])


# Every route on the host, as the kanban workers left it: the primary and all three fallbacks.
_EVERY_ROUTE = {"primary-model": 300, "cooled-late": 300, "cooled-soon": 45, "cooled-mid": 120}


def _requested_models(stub) -> list[str]:
    """Chat requests only: the stub also sees model-list and ``/api/show`` probes with no model."""
    return [r["model"] for r in stub.requests if r["model"]]


@pytest.mark.parametrize("platform", ["telegram", "slack", "cli"])
def test_attended_turn_with_every_route_shared_cooled_still_gets_an_answer(tmp_path, platform):
    home = tmp_path / ".hermes"
    harness.write_home_config(home)
    with harness.StubProvider() as stub:
        armed = _child(home, _ARM_CHILD, stub.url, json.dumps(_EVERY_ROUTE))
        assert armed["armed"] == sorted(_EVERY_ROUTE)
        result = _child(home, _TURN_CHILD, stub.url, platform)
    # One chat request, to the earliest-expiring route; none to the cooled primary or the other two.
    assert result["failed"] is False, result
    assert result["model"] == "cooled-soon" and result["final_response"] == "OK from cooled-soon"
    assert _requested_models(stub) == ["cooled-soon"]


def test_a_route_that_really_failed_is_not_tried_again_in_the_same_turn(tmp_path):
    """The earliest-expiring route is tried for real and refuses: the turn moves on to the next
    one, earliest first, and never comes back to the route it just left."""
    home = tmp_path / ".hermes"
    harness.write_home_config(home)
    with harness.StubProvider() as stub:
        _child(home, _ARM_CHILD, stub.url, json.dumps(_EVERY_ROUTE))
        stub.primary_model = "cooled-soon"  # the stub refuses exactly this model (429, Retry-After)
        stub.requests.clear()
        result = _child(home, _TURN_CHILD, stub.url, "telegram")
    requested = _requested_models(stub)
    assert result["failed"] is False and result["model"] == "cooled-mid", result
    assert list(dict.fromkeys(requested)) == ["cooled-soon", "cooled-mid"], requested
    assert requested[-1] == "cooled-mid" and requested.count("cooled-mid") == 1, requested


@pytest.mark.parametrize("platform", ["kanban", "cron"])
def test_machine_paced_turn_with_every_route_shared_cooled_touches_no_fallback(tmp_path, platform):
    home = tmp_path / ".hermes"
    harness.write_home_config(home)
    with harness.StubProvider() as stub:
        _child(home, _ARM_CHILD, stub.url, json.dumps(_EVERY_ROUTE))
        result = _child(home, _TURN_CHILD, stub.url, platform)
    assert result["model"] == "primary-model"
    assert set(_requested_models(stub)) == {"primary-model"}
    assert result["failed"] is True
