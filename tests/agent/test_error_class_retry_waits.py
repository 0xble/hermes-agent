"""Main-turn retry waits follow the error class, for every provider (Kanban t_36cbab1e).

On 2026-12-04 turns slept a 243-541 s ``Retry-After`` on overloaded OpenAI and Claude proxy routes
because no fallback was eligible. A transient class now ignores a ``Retry-After`` over 60 s and
retries shared capacity after a jittered 10-30 s; only a quota wall waits out its reset.
"""
from types import SimpleNamespace

import pytest

from agent.error_classifier import FailoverReason, classify_api_error
from agent.retry_utils import (
    CAPACITY_RETRY_MAX_S, CAPACITY_RETRY_MIN_S, LIVE_RETRY_WAIT_CAP_S, RETRY_AFTER_CAP_S, class_retry_wait,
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


@pytest.mark.parametrize("name", sorted(_CLASSES))
def test_long_retry_after_on_a_transient_class_retries_within_30_seconds(name):
    provider, error = _CLASSES[name]
    wait, agent, classified = _wait(error, provider)
    assert classified.reason is not FailoverReason.billing
    assert CAPACITY_RETRY_MIN_S <= wait <= CAPACITY_RETRY_MAX_S, (name, classified.reason, wait)
    # A 10-30 s wait stays on the live status line and is not announced as a long pause.
    assert agent.announced == [] and agent.waits


def test_short_retry_after_is_still_honored():
    error = _Err(503, {"error": {"code": "server_is_overloaded", "message": "overloaded"}}, retry_after=7)
    wait, _, _ = _wait(error, "custom:openai-proxy")
    assert wait == 7


def test_overload_without_retry_after_uses_the_capacity_window():
    error = _Err(503, {"error": {"code": "server_is_overloaded", "message": "overloaded"}})
    wait, _, _ = _wait(error, "custom:openai-proxy")
    assert CAPACITY_RETRY_MIN_S <= wait <= CAPACITY_RETRY_MAX_S


def test_rate_limit_without_retry_after_keeps_the_default_schedule():
    # No class wait: the caller's jittered schedule (2 s base) runs, not the capacity window.
    assert class_retry_wait("rate_limit", 429, None) == (None, None)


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
