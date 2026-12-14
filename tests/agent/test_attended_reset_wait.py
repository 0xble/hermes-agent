"""Attended chats wait out a short quota reset instead of ending with "fallback chain exhausted" (#7049).

Drives the real ``run_conversation`` retry loop against a fake provider and a fake clock: the wait
advances the clock instead of sleeping.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import attended_reset_wait as wait_mod
from run_agent import AIAgent

PRIMARY = ("zai", "glm-5.1")
FALLBACK = ("deepseek", "deepseek-chat")
_FALLBACK_BASE = "https://api.deepseek.com/v1"
_BASE = "https://open.bigmodel.cn/api/coding/paas/v4"
T0 = 1_000.0


class _Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


class _QuotaError(Exception):
    def __init__(self, retry_after: int):
        super().__init__("Error code: 429 - rate limit exceeded")
        self.status_code = 429
        self.response = SimpleNamespace(headers={"retry-after": str(retry_after)})
        self.body = {"error": {"message": "rate limit exceeded"}}


def _ok(content):
    msg = SimpleNamespace(content=content, tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], model="m", usage=None)


def _agent(platform: str = "telegram", *, budget: float | None = None) -> AIAgent:
    fallback = [{"provider": FALLBACK[0], "model": FALLBACK[1], "base_url": _FALLBACK_BASE}]
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="primary-key-abcdef12", base_url=_BASE, provider=PRIMARY[0], model=PRIMARY[1],
            platform=platform, quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model=fallback,
        )
    agent.client = MagicMock()
    agent._api_max_retries = 2
    if budget is not None:
        agent._attended_reset_wait_s = budget
    return agent


def _drive(agent: AIAgent, behaviour, *, steer_during_wait: str | None = None, on_wait=None, history=None):
    """One turn. ``behaviour(route, now)`` returns a response or raises. Every provider call costs
    1 fake second and every wait slice advances the clock by its length."""
    clock = _Clock()
    calls: list[tuple[tuple[str, str], float]] = []
    slices: list[float] = []
    statuses: list[str] = []

    def fake_api_call(api_kwargs):
        calls.append(((agent.provider, agent.model), clock.now))
        clock.now += 1.0
        if len(calls) > 300:
            raise AssertionError("retry loop did not terminate")
        return behaviour((agent.provider, agent.model), clock.now)

    def fake_backoff(agent_, wait, *args, **kwargs):
        clock.now += wait
        if agent_._attended_waiting:
            slices.append(wait)
            if on_wait and len(slices) == 1:
                on_wait()
            if steer_during_wait is not None and len(slices) == 2:
                agent_._pending_steer = steer_during_wait

    fb_client = MagicMock()
    fb_client.api_key, fb_client.base_url = "fallback-key-abcdef12", _FALLBACK_BASE
    fb_client._custom_headers = fb_client.default_headers = None
    with (
        patch("agent.retry_utils.jittered_backoff", side_effect=lambda attempt, **k: 1.0),
        patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch.object(agent, "_emit_status", side_effect=lambda m, *a, **k: statuses.append(m) if m.startswith("Models are busy") else None),
        patch("agent.fallback_cooldown._monotonic", clock),
        patch.object(wait_mod, "_mono", clock),
        patch.object(wait_mod, "_now", clock),
        patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=fake_backoff),
        patch("agent.turn_recovery.interruptible_backoff_sleep", side_effect=fake_backoff),
        patch("agent.agent_runtime_helpers.time.sleep"),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(fb_client, FALLBACK[1])),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length",
              side_effect=lambda model, *a, **kw: 32000 if model == "default-model" else 200000),
        patch("agent.shared_primary_cooldown.read_cooldown", return_value=None),
    ):
        result = agent.run_conversation("hello", turn_origin="user", conversation_history=history)
    return result, calls, slices, statuses, clock


def _every_route_cooling_until(reset_in: int):
    """Every route answers 429 with ``Retry-After`` until ``reset_in`` fake seconds have passed."""
    def behaviour(route, now):
        remaining = int(T0 + reset_in - now)
        if remaining > 0:
            raise _QuotaError(remaining)
        return _ok(f"served by {route[0]}")
    return behaviour


def test_every_route_cooling_for_under_20_minutes_waits_then_succeeds():
    agent = _agent()
    result, calls, slices, statuses, _clock = _drive(agent, _every_route_cooling_until(300))

    assert result["completed"] is True and result["final_response"].startswith("served by")
    assert "fallback chain" not in result["final_response"]
    # It slept through the reset, then the first attempt after the wait began at the top of the chain.
    assert sum(slices) >= 290
    assert calls[-1][1] >= T0 + 300
    # Exactly one short status line, naming the retry time.
    assert len(statuses) == 1 and statuses[0].startswith("Models are busy, retrying at ")


def test_reset_past_20_minutes_fails_at_once_and_names_the_reset_time():
    agent = _agent()
    result, _calls, slices, statuses, _clock = _drive(agent, _every_route_cooling_until(3 * 3600))

    assert slices == [] and statuses == []
    assert result["completed"] is False
    assert "fallback chain was exhausted" in result["final_response"]
    assert "The earliest route comes back at " in result["final_response"]


def test_budget_spent_across_repeated_waits_fails_as_before():
    """A reset that keeps slipping (each retry finds a fresh 400 s window) stops at the 20 minute budget."""
    agent = _agent()

    def behaviour(route, now):
        raise _QuotaError(400)

    result, _calls, slices, _statuses, _clock = _drive(agent, behaviour)

    assert 0 < sum(slices) <= 1200
    assert result["completed"] is False
    assert "fallback chain was exhausted" in result["final_response"]


def test_steer_takes_precedence_over_reset_in_same_slice():
    agent = _agent()

    def intervene():
        setattr(agent, "_pending_steer", "new task")
        getattr(agent, "_attended_model_reset").set()

    with patch.object(wait_mod, "_restart_from_top_of_chain", wraps=wait_mod._restart_from_top_of_chain) as restart:
        result, _, slices, _, _ = _drive(agent, _every_route_cooling_until(600), on_wait=intervene)
    restart.assert_not_called()
    assert len(slices) == 1 and result["interrupted"]
    assert result["pending_steer"] == "new task"


def test_new_message_during_the_wait_cancels_it_and_is_handed_on():
    agent = _agent()
    result, _calls, slices, _statuses, _clock = _drive(
        agent, _every_route_cooling_until(600), steer_during_wait="actually use the other repo",
    )

    assert len(slices) == 2, "the wait must stop at the slice where the message arrived"
    assert result["completed"] is False and result.get("interrupted") is True
    assert result["pending_steer"] == "actually use the other repo"
    assert "fallback chain" not in result["final_response"]
    assert agent._attended_waiting is False


@pytest.mark.parametrize("platform", ["cron", "subagent"])
def test_unattended_turns_keep_failing_over_without_waiting(platform):
    agent = _agent(platform)
    _result, _calls, slices, statuses, _clock = _drive(agent, _every_route_cooling_until(300))

    assert slices == [] and statuses == []


def test_kanban_worker_turn_never_waits(monkeypatch):
    monkeypatch.setattr("agent.delegation_context.owned_kanban_task", lambda: "t_worker")
    agent = _agent()
    _result, _calls, slices, statuses, _clock = _drive(agent, _every_route_cooling_until(300))

    assert slices == [] and statuses == []


def test_budget_of_zero_disables_the_wait():
    agent = _agent(budget=0)
    result, _calls, slices, statuses, _clock = _drive(agent, _every_route_cooling_until(300))

    assert slices == [] and statuses == []
    assert "fallback chain was exhausted" in result["final_response"]


def test_overload_with_no_reset_time_backs_off_inside_the_same_budget():
    agent = _agent()

    class _Overloaded(Exception):
        status_code = 503
        response = SimpleNamespace(headers={})
        body = {"error": {"message": "service unavailable"}}

    def behaviour(route, now):
        if now < T0 + 200:
            raise _Overloaded("Error code: 503 - service unavailable")
        return _ok("recovered")

    result, _calls, slices, statuses, _clock = _drive(agent, behaviour)

    assert result["completed"] is True and result["final_response"] == "recovered"
    assert 0 < sum(slices) <= 1200
    assert len(statuses) == 1


def test_budget_config_default_is_20_minutes():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["agent"]["attended_reset_wait_seconds"] == 1200
    assert wait_mod.wait_budget_seconds(SimpleNamespace(_attended_reset_wait_s=1200)) == 1200.0
    assert wait_mod.wait_budget_seconds(SimpleNamespace(_attended_reset_wait_s=0)) == 0.0


def test_clock_text_has_no_leading_zero():
    from datetime import UTC, datetime

    epoch = datetime(2026, 12, 8, 9, 5, tzinfo=UTC).timestamp()
    text = wait_mod._clock_text(epoch)

    assert text[0] != "0" and text.endswith(("AM", "PM")) and ":05 " in text


def _planning_agent(**attrs):
    base = {"_attended_reset_wait_s": 1200, "_fallback_chain": [], "provider": "zai", "model": "glm-5.1",
            "base_url": _BASE, "_attended_wait_started": None, "_attended_wait_cycles": 0}
    return SimpleNamespace(**{**base, **attrs})


def test_local_cooldown_expiry_counts_when_it_is_a_real_window(monkeypatch):
    monkeypatch.setattr(wait_mod.time, "monotonic", lambda: 500.0)
    monkeypatch.setattr("agent.shared_primary_cooldown.earliest_available", lambda routes: (None, None))
    agent = _planning_agent(_rate_limited_until=500.0 + 240.0)

    assert wait_mod.earliest_eligibility_seconds(agent, None, None) == pytest.approx(240.0)

    short = _planning_agent(_rate_limited_until=500.0 + 3.0)
    assert wait_mod.earliest_eligibility_seconds(short, None, None) is None


@pytest.mark.parametrize(("reset_in", "waits"), [(300, True), (3 * 3600, False)])
def test_billing_wall_waits_only_when_its_reset_is_inside_the_budget(monkeypatch, reset_in, waits):
    from agent.error_classifier import FailoverReason
    import time as _time

    monkeypatch.setattr("agent.shared_primary_cooldown.earliest_available", lambda routes: (None, None))
    agent = _planning_agent()
    classified = SimpleNamespace(reason=FailoverReason.billing)
    plan = wait_mod.plan_wait(agent, None, classified, {"reset_at": _time.time() + reset_in})

    assert (plan is not None) is waits
    if waits:
        assert plan.reason == "reset" and 290 <= plan.seconds <= 330
