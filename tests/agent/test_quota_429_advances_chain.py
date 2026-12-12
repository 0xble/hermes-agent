"""A quota-window 429 on a fallback cools that route and advances the chain within the same run."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from tests.agent import test_noninteractive_fallback_retry as h

KIMI = ("kimi", "kimi-k3.1-pro")
MINIMAX = ("minimax", "minimax-m4")
QUOTA_MSG = (
    "You've reached your 5-hour usage limit. Your quota will reset when the current 5-hour window "
    "ends. To continue now, purchase extra usage or upgrade your plan: "
    "https://www.kimi.com/settings/subscription?tab=quota"
)


def _quota_429():
    err = h._ProviderError(429, QUOTA_MSG)
    err.body = {"error": {"message": QUOTA_MSG, "type": "exceeded_current_quota_error"}}
    return err


def _chain_agent(platform):
    agent = h._agent(platform)
    agent._fallback_chain = [
        {"provider": KIMI[0], "model": KIMI[1], "base_url": "https://kimi.example/v1"},
        {"provider": MINIMAX[0], "model": MINIMAX[1], "base_url": "https://minimax.example/v1"},
    ]
    return agent


@pytest.mark.parametrize("platform", ["cron", "subagent", "telegram"])
def test_quota_window_429_on_fallback_advances_to_next_provider(platform):
    agent = _chain_agent(platform)

    def behaviour(route, _now):
        if route == h.PRIMARY:
            raise h._billing()
        if route == KIMI:
            raise _quota_429()
        if route == MINIMAX:
            return h._ok("served by minimax")
        raise AssertionError(route)

    result, calls, _sleeps = h._drive(agent, behaviour)
    routes = [r for r, _ in calls]
    assert result["final_response"] == "served by minimax"
    assert routes.count(KIMI) == 1


def test_rolling_window_quota_message_is_flagged_quota_exhausted():
    from agent.error_classifier import classify_api_error
    verdict = classify_api_error(_quota_429(), provider="custom:cpa-chat", model=KIMI[1])
    assert verdict.should_fallback is True
    assert verdict.error_context.get("quota_exhausted") is True
