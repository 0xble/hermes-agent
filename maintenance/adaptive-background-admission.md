# Adaptive background admission

Load this unit when changing which provider attempts take a background permit, what cuts or grows
a quota domain's limit, or how a throttled background turn waits or requeues. Whether a failed
attempt may be retried at all belongs to [Shared retry budget](shared-retry-budget.md). Gateway
turn starts are gated separately by [Background turn admission](background-turn-admission.md).

## Required behavior

Every background provider attempt takes a host-wide permit first (`agent/background_admission.py`,
called from `nous_rate_limit_guard` in `agent/turn_api_call.py`). State lives at
`<hermes root>/state/background_admission.json` under an exclusive file lock, so every profile,
gateway session, kanban worker and cron run shares it.

- **Background** means a dispatcher-owned Kanban worker, a `cron`, `subagent` or `batch` platform,
  a delegated or side agent, a `cron`/`kanban` turn origin, or a `background_review` fork (memory,
  skill and curator review after a chat turn). A turn the user steered and a side question are
  attended. Attended turns never wait and take no permit.
- **Quota domains.** The route `(provider, endpoint, model)` always; the account
  `(provider, endpoint)` too when the error is an account `rate_limit`. Keys never carry
  credentials (`retry_budget.endpoint_key`).
- **No ceiling.** A domain with no record is unlimited. Nothing caps growth, and a domain with no
  congestion for 30 minutes after its last cut is unlimited again.
- **Cut sharply.** A failure in `retry_budget.BUDGET_REASONS` (429, 503, overload, timeout, 5xx)
  from any turn, attended included, halves the domain's limit (from the in-flight count when it
  had none), floor 1. A background attempt whose first byte is 3 times its domain's average and
  at least 20 s also cuts, its route only: models on one account differ in speed. One cut per
  congestion epoch: a failure from an attempt that started before the last cut is ignored.
- **Grow slowly.** After `limit` consecutive background successes the limit grows by 1, only while
  in-flight is at least half the limit (Netflix `AIMDLimit`).
- **Throttle locally.** An attempt over its limit waits in 2 s interruptible slices. A fresh
  Kanban run (no history, first call) that waits 60 s ends as a `rate_limit` failure instead, which
  exits 75 so the dispatcher requeues it without charging a failure. With
  `kanban.launch_check.enabled`, the launch check reads the same state (`route_full`) for the route a
  new worker calls first (the chain head, or its fallback when a shared cooldown is armed on it),
  counting this tick's launches against that route's route and account keys. If that route is full
  the card parks for `congestion_pause_seconds` (default 120) as a short pause, not a quota park: a
  free later route does not help, because nothing moves a worker off a full domain before the wait.
- **Bounded wait per route.** After 60 s (`ADMISSION_WAIT_CAP_S`) waiting on one route, the turn
  moves to the next chain entry that could take it now (`has_admissible_fallback`, then the normal
  fallback walk with no failure reason, so no shared cooldown is armed for a local wait). With no
  such entry it keeps waiting and asks again every cap. A cut to 1 with the permit held elsewhere
  is not a reason to park a delegated child for tens of minutes while a later route is healthy.
- **Visible to the parent.** While waiting, `delegate_task(action="list")` shows
  `admission.route` and `admission.waiting_s`; each switch adds
  `{from_route, to_route, waited_s}` to `admission.failovers` and to the completion's
  `route.admission_failovers`, with `fallback_reason` `background_admission_wait`.
- **Per physical attempt.** The permit is released when the call returns or raises, before any
  backoff, and on interrupt. Permits from dead processes or older than 30 minutes are pruned.
- State errors fail open: the attempt is admitted and a warning is logged. A mistyped permit is
  dropped and a mistyped success count reads as 0.

## Why

On 2026-12-04 the local proxy sustained 180-409 requests a minute of 429s after a 9:17 AM
overload, and 744 kanban runs ended `rate_limited` between 5 AM and 10 AM. The retry budget stops
retries but not new first attempts, so background work kept sending into the wall. Brian rejected
a static in-flight cap in November; on 2026-12-04 he approved this self-adjusting limit instead.

On 2026-12-09 delegated research and review children waited 25 to 54 minutes at admission on
routes cut to 1 by repeated 503s while later routes in their chains were healthy (Kanban
t_70aedeae, #7226). Nothing told the parent why they were silent. The per-route cap and the
parent-visible status came from that case.

## Provenance and patches

Fork patch identity: `adaptive-background-admission`. Kanban t_bfe65db8 (#6907), stacked on
`shared-retry-budget`.

Upstream NousResearch/hermes-agent has no adaptive controller. #65740 (closed) was a per-process
static cap and #128752 is a static `kanban.provider_concurrency` budget. The algorithm is borrowed
from Netflix concurrency-limits `AIMDLimit` without its `maxLimit`, and the local rejection from
Google SRE adaptive throttling.

## Verification

Contract tests: `tests/agent/test_background_admission.py`, including
`test_an_outage_halves_admission_and_each_new_epoch_halves_it_again`,
`test_sustained_success_grows_the_limit_without_a_ceiling`,
`test_an_attended_turn_proceeds_while_background_admission_is_full` and
`test_permits_and_limits_are_shared_across_processes`. The bounded wait is pinned by
`test_a_route_cut_to_one_by_repeated_503s_fails_over_at_the_cap_to_a_healthy_later_route` and
`test_with_no_route_to_move_to_the_wait_continues_and_re_asks_every_cap`.

In production, `agent.log` shows `Background admission for <domain> cut to N`, `grew to N`, and
`waiting for ... capacity`, and `waited Ns for <route>; failed over to <route>` at a capped switch.

## Retirement and rollback

Retire when upstream ships adaptive cross-process admission. Roll back by reverting the commits
carrying `Fork-Patch: adaptive-background-admission`, or delete
`state/background_admission.json` to make every domain unlimited.
