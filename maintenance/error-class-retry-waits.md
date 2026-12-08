# Error-class retry waits

Load this unit when changing how a main-turn retry handles a quota wall, how `Retry-After` is
honored on one, or when syncing this branch with the `main` line that carries the full unit.

## Required behavior

This branch keeps its existing retry waits (`agent/turn_recovery.py` `compute_error_backoff`):
`Retry-After`, capped at `RETRY_AFTER_CAP_S` (600 s), else jittered or adaptive backoff. Only the
quota-wall part of the `main` unit is carried here:

- A quota wall is a `FailoverReason.billing` verdict, or a 429 that names a plan usage window
  (Codex `usage_limit_reached`, or a proxy `model_cooldown` whose message carries it). The second
  case classifies as a rate limit when it carries a reset, so `_usage_window_as_quota_wall` reads
  it as a quota wall on the classifier's reset.
- A quota wall whose reset is past `RETRY_AFTER_CAP_S` is not waited on at all
  (`agent/turn_api_error.py` `quota_reset_outlasts_retry_wait`). Every capped retry would meet the
  same wall, so `settle_unrecovered_error` settles it like an over-cap `Retry-After`: the next
  chain entry takes over at once, or the turn ends naming the reset.
- A quota wall whose reset is inside the cap is still waited out.
- A plain rate limit, with no usage window named, retries exactly as before.

## Why

On 2026-12-07 an Io turn's last chain entry, Opus behind the Claude proxy, answered 429
`model_cooldown` with a reset about 27.6 h away. The turn slept the 600 s cap 3 times against a
wall that could not reopen, then failed after 30 minutes.

## Provenance and patches

Fork patch identity: `error-class-retry-waits`. Kanban t_d1566584 (#6976) on `main` (commit
d613e59d, PR #1724), backported to the Io runtime branch by t_8986ba2b (#7048).

The class-based waits that the `main` unit also describes (commit e5429aaf) are not on this
branch. When this branch syncs with `main`, take `main`'s copy of this file.

## Verification

Contract tests: `tests/agent/test_quota_wall_past_retry_cap.py`.

`scripts/run_tests.sh tests/agent/test_quota_wall_past_retry_cap.py tests/agent/test_retry_wait_cap.py`

## Retirement and rollback

Retire when upstream stops waiting on a quota wall whose reset outlasts the retry cap. Roll back by
reverting the commits carrying `Fork-Patch: error-class-retry-waits`.
