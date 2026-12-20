"""Main-turn retry waits follow the error class, for every provider (Kanban t_36cbab1e).

On 2026-12-04 turns slept a 243-541 s ``Retry-After`` on overloaded OpenAI and Claude proxy routes
because no fallback was eligible. A transient class now ignores a ``Retry-After`` over 60 s: shared
capacity retries after a jittered 10-30 s, a 429 rate limit after 2-10 s, and only a quota wall
waits out its reset.
"""
from types import SimpleNamespace

import pytest

from agent.error_classifier import FailoverReason, classify_api_error
from agent.retry_utils import (
    CAPACITY_RETRY_MAX_S, CAPACITY_RETRY_MIN_S, LIVE_RETRY_WAIT_CAP_S, RATE_LIMIT_RETRY_MAX_S,
    RATE_LIMIT_RETRY_MIN_S, RETRY_AFTER_CAP_S, class_retry_wait,
)
from agent.turn_recovery import compute_error_backoff

pytestmark = pytest.mark.real_retry_backoff


class _Err(Exception):
    def __init__(self, status, body, retry_after=None):
        super().__init__(str(body))
        self.status_code = status
        self.body = body
        self.message = str(body)
        self.response = SimpleNamespace(headers={"Retry-After": str(retry_after)} if retry_after else {})


class _Agent:
    provider = "custom:openai-proxy"
    platform = "telegram"
    log_prefix = ""

    def __init__(self):
        self.announced, self.buffered, self.waits = [], [], []

    def _emit_diagnostic_status(self, text):
        self.announced.append(str(text))

    def _buffer_diagnostic_status(self, text):
        self.buffered.append(str(text))

    def _emit_diagnostic_wait(self, text):
        self.waits.append(str(text))

    def _client_log_context(self):
        return ""


def _wait(error, provider):
    classified = classify_api_error(error, provider=provider)
    agent = _Agent()
    wait = compute_error_backoff(
        agent, error, retry_count=1, max_retries=3,
        is_rate_limited=classified.reason in (FailoverReason.rate_limit, FailoverReason.billing),
        is_zai_coding_overload=False, base_url="http://127.0.0.1:8317/v1", model="m", classified=classified,
    )
    return wait, agent, classified


_CLASSES = {
    # Upstream OpenAI overload relayed by the proxy, with the 302 s Retry-After seen in agent.log.
    "openai_server_is_overloaded_503": ("custom:openai-proxy", _Err(503, {"error": {
        "code": "server_is_overloaded", "message": "Our servers are currently overloaded. Please try again later.",
    }}, retry_after=302)),
    # Every Claude credential rate-limited: the relay answers 503 auth_unavailable with Retry-After 541.
    "claude_auth_unavailable_503": ("custom:claude-proxy", _Err(503, {"type": "error", "error": {
        "type": "api_error", "message": "auth_unavailable: no auth available (providers=claude, model=claude-opus-5-5; "
        "last upstream error: rate_limit_error: This request would exceed your account's rate limit.)",
    }}, retry_after=541)),
    # The proxy's own 429 while every credential for the model cools down.
    "proxy_model_cooldown_429": ("custom:openai-proxy", _Err(429, {"error": {
        "code": "model_cooldown", "last_upstream_error": "server_is_overloaded: Our servers are currently overloaded.",
        "message": "All credentials for model gpt-6.2-sol are cooling down", "reset_seconds": 10,
    }}, retry_after=300)),
    "anthropic_overloaded_529": ("anthropic", _Err(529, {"type": "error", "error": {
        "type": "overloaded_error", "message": "Overloaded"}}, retry_after=300)),
    "account_rate_limit_429": ("custom:openai-proxy", _Err(429, {"error": {
        "code": "route_rate_limit_exceeded", "message": "Rate limit exceeded"}}, retry_after=300)),
    "xai_rate_limit_429": ("xai-oauth", _Err(429, {"error": "Too many requests"}, retry_after=360)),
}


_CAPACITY = (CAPACITY_RETRY_MIN_S, CAPACITY_RETRY_MAX_S)
_RATE_LIMIT = (RATE_LIMIT_RETRY_MIN_S, RATE_LIMIT_RETRY_MAX_S)
# Shared capacity (503/529, overloaded) waits 10-30 s; a per-route 429 rate limit waits 2-10 s.
_WINDOWS = {
    "openai_server_is_overloaded_503": _CAPACITY,
    "claude_auth_unavailable_503": _CAPACITY,
    "proxy_model_cooldown_429": _CAPACITY,
    "anthropic_overloaded_529": _CAPACITY,
    "account_rate_limit_429": _RATE_LIMIT,
    "xai_rate_limit_429": _RATE_LIMIT,
}


@pytest.mark.parametrize("name", sorted(_CLASSES))
def test_long_retry_after_on_a_transient_class_retries_in_its_class_window(name):
    provider, error = _CLASSES[name]
    wait, agent, classified = _wait(error, provider)
    assert classified.reason is not FailoverReason.billing
    low, high = _WINDOWS[name]
    assert low <= wait <= high, (name, classified.reason, wait)
    # A bounded class wait stays on the live status line and is not announced as a long pause.
    assert agent.announced == [] and agent.waits


def test_short_retry_after_is_still_honored():
    error = _Err(503, {"error": {"code": "server_is_overloaded", "message": "overloaded"}}, retry_after=7)
    wait, _, _ = _wait(error, "custom:openai-proxy")
    assert wait == 7


def test_overload_without_retry_after_uses_the_capacity_window():
    error = _Err(503, {"error": {"code": "server_is_overloaded", "message": "overloaded"}})
    wait, _, _ = _wait(error, "custom:openai-proxy")
    assert CAPACITY_RETRY_MIN_S <= wait <= CAPACITY_RETRY_MAX_S


@pytest.mark.parametrize("reason", ["rate_limit", "upstream_rate_limit"])
def test_rate_limit_without_retry_after_uses_the_rate_limit_window(reason):
    # A per-route 429 recovers within seconds: 2-10 s, not the exponential schedule's 60 s ceiling.
    for _ in range(20):
        wait, policy = class_retry_wait(reason, 429, None)
        assert RATE_LIMIT_RETRY_MIN_S <= wait <= RATE_LIMIT_RETRY_MAX_S and policy == "rate_limit_window"


def test_server_error_without_retry_after_keeps_the_default_schedule():
    assert class_retry_wait("server_error", 500, None) == (None, None)


@pytest.mark.parametrize("body", [
    {"error": {"type": "usage_limit_reached", "message": "The usage limit has been reached", "resets_in_seconds": 1800}},
    {"error": {"code": "usage_limit_reached", "message": "The usage limit has been reached", "resets_in_seconds": 1800}},
])
def test_usage_window_429_with_a_reset_is_not_retried_every_few_seconds(body):
    # Codex names its plan window in the body and classifies as a rate limit because it carries a
    # reset. It reopens in 30 min, so the turn waits as a quota wall (capped, announced) instead.
    error = _Err(429, body)
    wait, agent, classified = _wait(error, "openai-codex")
    assert classified.reason is FailoverReason.rate_limit
    assert wait == RETRY_AFTER_CAP_S
    assert agent.announced


def test_quota_wall_waits_out_its_reset_and_announces_it():
    assert class_retry_wait("billing", 429, 900) == (RETRY_AFTER_CAP_S, "retry_after")
    assert class_retry_wait("billing", 429, 120) == (120, "retry_after")
    classified = SimpleNamespace(reason=FailoverReason.billing, status_code=429)
    agent = _Agent()
    wait = compute_error_backoff(
        agent, _Err(429, {"error": {"message": "quota"}}, retry_after=120), retry_count=1, max_retries=3,
        is_rate_limited=True, is_zai_coding_overload=False, base_url="http://x", model="m", classified=classified,
    )
    assert wait == 120
    # Past the live cap a person must be told when the wait starts, not after every retry fails.
    assert wait > LIVE_RETRY_WAIT_CAP_S and agent.announced


@pytest.mark.parametrize("retry_after", [61, 300, 3600])
def test_no_transient_class_ever_waits_past_the_live_cap(retry_after):
    for reason in ("overloaded", "rate_limit", "server_error", "timeout", "unknown", None):
        for status in (429, 500, 502, 503, 529, None):
            wait, _ = class_retry_wait(reason, status, retry_after)
            assert wait is not None and wait <= LIVE_RETRY_WAIT_CAP_S, (reason, status, wait)


# --- the real retry loop: a messaging turn on an overloaded primary ---------------------------

_PROXY = "http://127.0.0.1:8317/v1"


def _gateway_agent(*, model_pinned):
    from unittest.mock import MagicMock, patch

    from run_agent import AIAgent

    chain = [{"provider": "custom:claude-proxy", "model": "claude-opus-5-5", "base_url": "http://127.0.0.1:8318/v1"}]
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="primary-key-abcdef12", base_url=_PROXY, provider="custom:openai-proxy", model="gpt-6.2-sol",
            platform="telegram", quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model=chain, model_pinned=model_pinned,
        )
    agent.client = MagicMock()
    agent._api_max_retries = 3
    agent._auto_recovery_cycles = 0
    return agent


def _drive_overloaded_primary(agent):
    """One turn where the primary answers 503 ``server_is_overloaded`` with ``Retry-After: 300``."""
    from unittest.mock import MagicMock, patch

    from tests.agent.test_noninteractive_fallback_retry import _ok

    routes, sleeps = [], []

    def fake_api_call(_kwargs):
        routes.append(agent.model)
        if len(routes) > 20:
            raise AssertionError("retry loop did not terminate")
        if agent.model == "gpt-6.2-sol":
            raise _Err(503, {"error": {"code": "server_is_overloaded", "message": "overloaded"}}, retry_after=300)
        return _ok("served by fallback")

    fb_client = MagicMock()
    fb_client.api_key, fb_client.base_url = "fallback-key-abcdef12", "http://127.0.0.1:8318/v1"
    fb_client._custom_headers = fb_client.default_headers = None
    record = lambda _agent, wait, *a, **k: sleeps.append(wait)
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=record),
        patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", side_effect=record),
        patch("agent.agent_runtime_helpers.time.sleep"),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(fb_client, "claude-opus-5-5")),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200000),
    ):
        result = agent.run_conversation("hello")
    return result, routes, sleeps


def test_messaging_turn_with_a_fallback_moves_on_after_one_short_retry():
    agent = _gateway_agent(model_pinned=False)
    result, routes, sleeps = _drive_overloaded_primary(agent)
    assert result["final_response"] == "served by fallback"
    assert routes[-1] == "claude-opus-5-5" and routes.count("gpt-6.2-sol") <= 2
    assert all(s <= 5.0 for s in sleeps), sleeps


def test_pinned_model_without_a_same_model_fallback_retries_within_30_seconds_never_300():
    """A ``/model`` pin keeps only same-model fallbacks (#1355), so this session has none: each
    retry still comes inside the 10-30 s capacity window, never the 300 s ``Retry-After``."""
    agent = _gateway_agent(model_pinned=True)
    assert agent._fallback_chain == []
    _result, routes, sleeps = _drive_overloaded_primary(agent)
    assert set(routes) == {"gpt-6.2-sol"} and sleeps
    assert all(CAPACITY_RETRY_MIN_S <= s <= CAPACITY_RETRY_MAX_S for s in sleeps), sleeps
