# Shared retry budget

Load this unit when changing when a main-turn API retry is allowed at all, the retry budget's
token values, or what counts against it. How long a retry waits belongs to
[Error-class retry waits](error-class-retry-waits.md).

## Required behavior

Every Hermes process on the host shares one token bucket per provider endpoint
(`agent/retry_budget.py`), stored at `<hermes root>/state/retry_budget.json` so all profiles,
gateway sessions, kanban workers and cron runs see the same count. It follows gRPC A6 retry
throttling:

- A **failed retry** (attempt 2 or later) whose class is `overloaded`, `server_error`, `timeout`,
  `rate_limit` or `upstream_rate_limit` takes 1 token. First attempts are never charged or
  refused. Client, auth, policy and quota-wall errors never touch the budget.
- A **validated response** returns 0.5 tokens, up to 100.
- While the bucket holds 50 tokens or fewer, a failing turn takes the same exit as
  `max_retry_wait_seconds` in `settle_unrecovered_error`: no further same-route retries, no
  transport rebuild, no auto-recovery ladder. A pending fallback runs now in its usual order,
  else the turn ends with its normal exhausted-retries result.
- An endpoint record untouched for 10 minutes reads as full. A full bucket is not stored, so a
  healthy host has no state file and a success costs one `stat`.
- State errors fail open: the retry is allowed and a warning is logged.

The endpoint key is the normalized `base_url` the agent is calling, so a fallback on another
endpoint keeps its own budget. Auxiliary calls are out of scope: they already refuse long waits and
fall back (`agent/auxiliary_rate_limit_backoff.py`).

## Why

During the 2026-12-04 and 2026-12-05 proxy outages, each gateway session and kanban worker
retried the same overloaded endpoint 2-3 times per turn, multiplying load while it was down.

A6's example values (10 tokens, 0.1 per success, every failure charged) were replayed against
2026-12-05 04:42-05:32 AM PT logs for the OpenAI proxy: about half of all first attempts failed
with 503 while nearly every retry succeeded, and those values would have refused 333 retries that
would have worked. Charging only failed retries, with 0.5 back per success, refused none of them.
The bucket holds 100, so an unattended turn's whole same-provider window (about 10 failed retries
over 180 s, owned by `agent/fallback_cooldown.py`) fits several times over. Only many turns
failing together spend it: retrying stops host-wide after 50 failed retries in a full outage.

## Provenance and patches

Fork patch identity: `shared-retry-budget`. Kanban t_3c9df2ce (#6832).

Upstream NousResearch/hermes-agent had no shared retry budget when this landed. Its nearest work
is #109889 (a proposed process-wide concurrency gate) and #126666 (per-turn retry counts), neither
of which limits retries across processes. Adaptive background concurrency (t_bfe65db8) is meant to
read this budget rather than keep its own.

## Verification

Contract tests: `tests/agent/test_retry_budget.py`, including
`test_a_spent_budget_refuses_the_turns_retries` (the real retry loop makes 1 attempt and no
retry once the budget is spent) and `test_the_budget_is_shared_across_processes`.

`scripts/run_tests.sh tests/agent/test_retry_budget.py tests/agent/test_error_class_retry_waits.py`

In production, a refusal logs `Retry budget spent for <endpoint>` in `agent.log`.

## Retirement and rollback

Retire when upstream ships a cross-process retry budget. Roll back by reverting the commits
carrying `Fork-Patch: shared-retry-budget`, or delete `state/retry_budget.json` to reset every
bucket to full.
