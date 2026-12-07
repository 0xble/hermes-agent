"""Retry-owner lane contract: who carries the key, when it drops, and what counts as a CPA defer."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import kanban_defer as kd

CONFIG = {"quota_routing": {"retry_owner_key_env": "CPA_RETRY_OWNER_KEY", "retry_owner_deadline_seconds": 1800}}


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("CPA_RETRY_OWNER_KEY", "sk-owner")


def _defer(code="quota_floor", status=503, retryable=True):
    return SimpleNamespace(status_code=status, body={"error": {"code": code, "retryable": retryable}}, response=None)


def test_worker_with_lane_sends_retry_owner_bearer_and_keeps_other_headers():
    agent = SimpleNamespace(_quota_retry_owner=kd.retry_owner_for(CONFIG, None))
    out = kd.apply_retry_owner(agent, {"extra_headers": {"authorization": "Bearer ordinary", "X-Hermes-Execution-Id": "hx_1"}})
    assert out["extra_headers"] == {"Authorization": "Bearer sk-owner", "X-Hermes-Execution-Id": "hx_1"}


def test_agent_without_lane_keeps_ordinary_key():
    """A delegated child or any spawned session holds no lane, so it never sends the retry-owner key."""
    kwargs = {"extra_headers": {"X-Hermes-Execution-Id": "hx_1"}}
    assert kd.apply_retry_owner(SimpleNamespace(), kwargs) is kwargs


def test_lane_drops_to_ordinary_key_at_the_deadline():
    owner = kd.retry_owner_for(CONFIG, first_defer_at=1000.0)
    assert owner.active(now=1000.0 + 1799) and not owner.active(now=1000.0 + 1800)
    assert kd.retry_owner_for({"quota_routing": {}}, None) is None


@pytest.mark.parametrize("err,expected", [
    (_defer("quota_floor"), "quota_floor"), (_defer("traffic_defer"), "traffic_defer"),
    (_defer("quota_parked"), None), (_defer(retryable=False), None), (_defer(status=429), None),
])
def test_only_typed_retryable_pre_send_defer_is_owned(err, expected):
    got = kd.typed_defer(err)
    assert (got or {}).get("code") == expected


def test_uncertain_effects_mark_the_checkpoint():
    call = {"role": "assistant", "tool_calls": [{"id": "a"}, {"id": "b"}]}
    assert kd.run_effects([call, {"role": "tool", "tool_call_id": "a"}, {"role": "tool", "tool_call_id": "b"}]) == (2, False)
    assert kd.run_effects([call, {"role": "tool", "tool_call_id": "a"}]) == (1, True)
    timed_out = {"role": "tool", "tool_call_id": "a", "effect_disposition": "unknown"}
    assert kd.run_effects([{"role": "assistant", "tool_calls": [{"id": "a"}]}, timed_out]) == (1, True)


def test_stream_5xx_probe_never_resends_a_typed_defer():
    """The non-streaming 5xx probe would be a second send of a request CPA deferred before sending."""
    import httpx
    import openai

    from agent.chat_completion_stream_probe import stream_error_allows_unmask
    body = {"error": {"message": "deferred", "code": "quota_floor", "retryable": True}}
    response = httpx.Response(503, json=body, request=httpx.Request("POST", "http://cpa/v1/chat/completions"))
    error = openai.OpenAI(api_key="k", base_url="http://cpa/v1")._make_status_error_from_response(response)
    agent = SimpleNamespace(_quota_retry_owner=kd.retry_owner_for(CONFIG, None), api_mode="chat_completions",
                            provider="custom:cpa", model="m", base_url="http://cpa/v1", api_key="k")
    assert stream_error_allows_unmask(agent, error, False) is False
