"""A quota wall that resets past the retry wait cap is never slept on (Kanban t_d1566584, #6976).

On 2026-12-07 Io's turn went from an overloaded Sol route to Opus, the last chain entry, which
answered 429 ``model_cooldown`` with a reset ~27h35m away. Each retry slept the 600 s cap and met
the same wall, so the turn burned 30 minutes and still failed. A reset no single capped wait can
reach now ends that route at once: the turn moves to the next chain entry, or fails fast naming
the reset. A reset inside the cap is still waited out.

Io runtime-branch backport: this branch predates class-based retry waits, so the overloaded Sol
route still honors its 503 ``Retry-After`` once before failing over. The incident test therefore
asserts on the waits taken on the quota-walled Opus route rather than on the whole turn.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.retry_utils import RETRY_AFTER_CAP_S

pytestmark = pytest.mark.real_retry_backoff

_PROXY = "http://127.0.0.1:8317/v1"
_SOL = ("custom:openai-proxy", "gpt-6.2-sol")
_OPUS = ("custom:claude-proxy", "claude-opus-5-5")


class _Err(Exception):
    def __init__(self, status, body, retry_after=None):
        super().__init__(f"Error code: {status} - {body}")
        self.status_code = status
        self.body = body
        self.response = SimpleNamespace(headers={"retry-after": str(retry_after)} if retry_after else {})


def _overloaded():
    return _Err(503, {"error": {"code": "server_is_overloaded", "type": "service_unavailable_error",
                                "message": "Our servers are currently overloaded. Please try again later."}}, 320)


def _model_cooldown(reset_seconds):
    """CLIProxyAPI's local 429 while every Opus credential sits out a plan usage window."""
    return _Err(429, {"error": {
        "code": "model_cooldown", "model": _OPUS[1], "reset_seconds": reset_seconds,
        "message": f"All credentials for model {_OPUS[1]} are cooling down "
                   "(last error: usage_limit_reached: The usage limit has been reached)",
    }}, reset_seconds)


def _agent(primary, chain):
    from run_agent import AIAgent

    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="primary-key-abcdef12", base_url=_PROXY, provider=primary[0], model=primary[1],
            platform="slack", quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model=[{"provider": p, "model": m, "base_url": _PROXY} for p, m in chain],
        )
    agent.client = MagicMock()
    agent._api_max_retries = 3
    return agent


def _drive(agent, behaviour):
    """One turn on a fake clock: each call costs 1 s, each backoff advances it by its wait.
    Returns the result, the model of each call, and ``(model, wait)`` for each backoff."""
    from tests.agent.test_noninteractive_fallback_retry import _Clock

    clock, routes, sleeps = _Clock(), [], []

    def fake_api_call(_kwargs):
        routes.append(agent.model)
        clock.now += 1.0
        if len(routes) > 60:
            raise AssertionError("retry loop did not terminate")
        return behaviour(agent.model, clock.now)

    def fake_sleep(_agent, wait, *args, **kwargs):
        sleeps.append((agent.model, wait))
        clock.now += wait

    fb_client = MagicMock()
    fb_client.api_key, fb_client.base_url = "fallback-key-abcdef12", _PROXY
    fb_client._custom_headers = fb_client.default_headers = None
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.fallback_cooldown._monotonic", clock),
        patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=fake_sleep),
        patch("agent.turn_recovery.interruptible_backoff_sleep", side_effect=fake_sleep),
        patch("agent.agent_runtime_helpers.time.sleep"),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
        patch("agent.auxiliary_client.resolve_provider_client",
              side_effect=lambda provider, model=None, **_k: (fb_client, model)),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
    ):
        result = agent.run_conversation("hello")
    return result, routes, sleeps


def test_last_chain_entry_cooling_down_for_hours_fails_fast_without_a_600s_sleep():
    """The incident chain: Sol overloaded, then Opus (last entry) quota-walled for ~27.6 h."""
    from tests.agent.test_noninteractive_fallback_retry import _ok

    def behaviour(model, _now):
        if model == _SOL[1]:
            raise _overloaded()
        if model == _OPUS[1]:
            raise _model_cooldown(99_300)
        return _ok("unexpected route")

    result, routes, sleeps = _drive(_agent(_SOL, [_OPUS]), behaviour)

    assert routes[-1] == _OPUS[1] and routes.count(_OPUS[1]) == 1, routes
    assert [w for m, w in sleeps if m == _OPUS[1]] == [], sleeps
    assert all(w < RETRY_AFTER_CAP_S for _m, w in sleeps), sleeps
    assert result["completed"] is False
    # Honest: the reply names the reset instead of "wait a minute".
    assert "~28h" in result["final_response"], result["final_response"]


@pytest.mark.parametrize(("reset_seconds", "served"), [(300, True), (99_300, False)])
def test_quota_reset_is_waited_out_only_when_one_capped_wait_reaches_it(reset_seconds, served):
    """No fallback left: a 5 min usage window is waited out once; a 27 h one is not waited at all."""
    from tests.agent.test_noninteractive_fallback_retry import _ok

    reopens_at = 1000.0 + reset_seconds

    def behaviour(_model, now):
        if now < reopens_at:
            raise _model_cooldown(max(1, int(reopens_at - now)))
        return _ok("served by opus")

    result, routes, sleeps = _drive(_agent(_OPUS, []), behaviour)

    if served:
        assert result["final_response"] == "served by opus"
        assert len(sleeps) == 1 and reset_seconds - 2 <= sleeps[0][1] <= RETRY_AFTER_CAP_S, sleeps
    else:
        assert result["completed"] is False and routes == [_OPUS[1]] and sleeps == []
