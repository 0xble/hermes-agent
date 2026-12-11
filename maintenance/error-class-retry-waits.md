# Error-class retry waits

Load this unit when changing how a main-turn retry picks its wait, how `Retry-After` is honored, or
the post-exhaustion auto-recovery ladder schedule.

## Required behavior

The wait before a main-turn API retry is chosen by error class, the same way for every provider
(`agent/retry_utils.py` `class_retry_wait`, called from `agent/turn_recovery.py`
`compute_error_backoff`):

- **Quota wall** (`FailoverReason.billing`): the provider's `Retry-After`, capped at
  `RETRY_AFTER_CAP_S` (600 s). A usage window resets on its own clock. A 429 that names a plan
  usage window (Codex `usage_limit_reached`) classifies as a rate limit when it carries a reset,
  so `compute_error_backoff` treats it as a quota wall on the classifier's reset instead of
  retrying it every few seconds. A quota wall whose reset is past that cap is not waited on at all
  (`agent/turn_api_error.py` `quota_reset_outlasts_retry_wait`): every capped retry would meet the
  same wall, so the route is spent for the turn. The next chain entry takes over at once, or the
  turn ends naming the reset.
- **Any other class with `Retry-After` at or under `LIVE_RETRY_WAIT_CAP_S` (60 s):** honored.
- **Shared capacity** (`overloaded`, or HTTP 503/529) otherwise: a jittered 10-30 s wait. A longer
  `Retry-After` is ignored. This covers an upstream `server_is_overloaded`, a relay's
  `auth_unavailable` 503 and a proxy's local `model_cooldown` 429.
- **Rate limit** (`rate_limit`, `upstream_rate_limit`) with no `Retry-After` or one over 60 s: a
  jittered 2-10 s wait. The limit is per route, and a retry 2-10 s after
  `route_rate_limit_exceeded` succeeded about 97% of the time.
- **Any other class with a `Retry-After` over 60 s:** ignored, the 10-30 s window.
- **Other classes with no `Retry-After`:** the existing jittered or adaptive schedule. A Z.AI
  Coding overload keeps its own widening schedule.

Any wait over 60 s (only a quota wall can produce one) is announced when it starts instead of
buffered. The auto-recovery ladder honors `Retry-After` up to 60 s, not 120 s. With a pending
fallback, the 5 s fast-failover cap still applies first. Unattended transient holds still bound
the wait by their window.

Auxiliary calls already refuse a `Retry-After` over 5 s and rotate or fall back
(`agent/auxiliary_rate_limit_backoff.py`), so they need no change.

## User-started chats wait out a short reset

When retries, the chain and the auto-recovery ladder are spent, a user-started chat does not end at
once. `agent/attended_reset_wait.py` waits for the earliest known reset when it is inside
`agent.attended_reset_wait_seconds` (default 1200 s, total per turn) and retries from the top of the
chain. See `MAINTENANCE.md` "attended reset wait".

## Why

On 2026-12-04 the OpenAI and Claude proxies returned 503s with `Retry-After` 243-541 s. Turns with
no eligible fallback, often because every chain entry was under a shared cooldown, slept the full
value, leaving users waiting 4-9 minutes. On 2026-12-07 an Io turn's last chain entry, Opus behind
the Claude proxy, answered 429 `model_cooldown` with a reset about 27.6 h away. The turn slept the
600 s cap 3 times against a wall that could not reopen, then failed after 30 minutes. Proxy logs
for the same account and model showed the next attempt succeeding 89% of the time 10-30 s after
an overload, against 44% at 1-5 minutes.

## Provenance and patches

Fork patch identity: `error-class-retry-waits`. Kanban t_36cbab1e (#6732).

Upstream: NousResearch/hermes-agent #3809 introduced Retry-After support for 429s, and #26293 raised
the cap to 600 s for Anthropic Tier 1 token buckets. This unit keeps that cap for quota walls only.

## Verification

Contract tests: `tests/agent/test_error_class_retry_waits.py`, `tests/agent/test_quota_wall_past_retry_cap.py`, `tests/agent/test_fast_failover_on_capacity.py::test_same_overload_without_fallback_retries_within_30_seconds_not_retry_after`, `tests/agent/test_turn_recovery_autorecover.py`.

`scripts/run_tests.sh tests/agent/test_error_class_retry_waits.py tests/agent/test_quota_wall_past_retry_cap.py tests/agent/test_fast_failover_on_capacity.py tests/agent/test_turn_recovery_autorecover.py`

## Retirement and rollback

Retire when upstream bounds transient-class `Retry-After` waits per error class. Roll back by
reverting the commits carrying `Fork-Patch: error-class-retry-waits`.
