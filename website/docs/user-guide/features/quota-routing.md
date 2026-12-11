---
title: Quota Routing
description: Pace background sessions across provider pools. Each session starts on the entry of its mapping's quality band whose pool is furthest behind pace, and keeps every automatic fallback on included billing lanes.
sidebar_label: Quota Routing
sidebar_position: 9
---

# Quota Routing

Quota routing starts a background session on the provider whose subscription pool is furthest behind
its pace, so every pool is used by its reset. The pick is made once, when the session's logical
execution starts, and never changes `prompt_cache_key`. It is off by default.

A logical execution is:

| Surface | Owner key |
|---|---|
| Kanban worker | board, task id, execution sequence |
| Cron job | job id and the scheduled fire |
| Delegated child | the parent's key, the `deleg_*` invocation id and the child index |
| Goal loop | the owning session's or card's key |

## What it does

- **Pace gap.** For each pool and each of its reset windows, the gap is elapsed% minus used%. A pool's
  gap is its smallest window gap. Readings come from CLIProxyAPI's `GET /v0/management/quota/pools`,
  cached for 5 minutes. A failed, missing or stale reading is gap 0.
- **Band.** Only the first `pace_band` entries of the mapping's chain compete. `pace_band` is set on the mapping's entry in
  `delegation.backends.model_map.options` and defaults to 1, which means no pacing. The entry with the
  largest gap wins. Ties and gaps under 5 points keep chain order. An entry never moves ahead when its
  pool has `pace_boost: false`, when it is on a paid lane, or when it is marked `expensive`.
- **Who is paced.** Background roles only: Kanban cards under their mapping, unpinned crons under the
  `automation` mapping (when one is configured), delegated children under their role's mapping, and goal loops whose owner is a
  background role. Main, critical and attended sessions and explicit pins always start on their first
  choice.
- **Burst control.** Each pick adds its estimated cost to its pool for the admissions this profile has
  already recorded since the reading's `observed_at`, so a burst of starts spreads in proportion to the
  gaps. The estimate is the median session cost in
  `<HERMES_HOME>/state/quota-routing/pool-cost.json`. A pool with fewer than 20 sessions or a stale
  report has no usable estimate, so it is never paced. It can still be the mapping's first entry.
- **Mapping lint.** Resolving a mapping runs the registered mapping lints. A mapping that fails one
  blocks the session loudly, as an unknown mapping does, and never starts on any entry.
- **Durable record.** Each pick is stored in the profile's `state.db` (`quota_admissions`). A restart,
  retry or compressed continuation reuses it, and 2 racing starts of one execution both get the stored
  row's route and execution id. A different execution presenting the same session id is refused.
  Every lookup counts as a use, and records unused for 24 hours are abandoned, so a replay of a
  live execution never re-picks. A detached cron worker and a worker's delegated children are admitted by
  the gateway owner, which hosts the table. When the store is down, the session starts on the
  mapping's first entry.
- **Billing-lane fence.** Every automatic recovery path refuses a credential whose lane is not
  `included`, so a paced session falls back along its mapping chain but never to a paid entry. An
  the user's own `/model` is an override and clears the fence. Automatic switches, such as a wire
  change or an attended switch, keep it.
- **Execution id.** On providers that opt in with `hermes_request_class: true`, Hermes sends
  `X-Hermes-Execution-Id` with the admission's id. The id also rides auxiliary requests (compression, titles) and is dropped on a redirect with the
  request class header. `prompt_cache_key` and the request body are
  unchanged.

## Configuration

```yaml
quota_routing:
  enabled: false            # master switch
  routes:                   # the one pool/lane table admission and recovery read
    - {provider: custom:openai-proxy, model: "gpt-*",    family: sol,    lane: included}
    - {provider: custom:claude-proxy, model: "claude-*", family: claude, lane: included}
    - {provider: custom:claude-proxy, model: "claude-opus-*", family: claude, lane: included, expensive: true}
  pools:
    url: ""                 # CLIProxyAPI /v0/management/quota/pools
    key_env: ""             # .env variable holding its management key
    cache_seconds: 300
    max_age_seconds: 1200   # a window observed longer ago is stale (gap 0)
    timeout_seconds: 3
  cost:
    min_sessions: 20
    max_age_hours: 36
  retry_owner_key_env: ""   # .env variable holding the CLIProxyAPI retry-owner client key
  retry_owner_deadline_seconds: 1800

delegation:
  backends:
    model_map:
      options:
        - name: coder
          model: "@sol"
          pace_band: 2      # pace between the first 2 entries of this mapping's chain
          fallback_providers: [{provider: custom:claude-proxy, model: claude-sonnet-5-5}]
```

`family` is the pool name CLIProxyAPI reports. A route that matches no row has no pool and is never
paced. Under an active fence it is also refused as a fallback.

## Kanban owns proxy defers

When `retry_owner_key_env` names a key, a quota-admitted Kanban worker sends that key on its own turn
requests, alongside its execution ID. CLIProxyAPI answers that key, and only that key, with a typed
pre-send defer (`quota_floor`, `quota_stale` or `traffic_defer`) instead of waiting inside the
request. The worker then ends the run as a neutral rate-limited requeue and records a checkpoint on
the card. The next claim resumes that checkpoint under the same admission and execution ID, keeping
the completed tool results, so no tool effect runs twice. If an effect is uncertain, such as a tool
that timed out, the card is blocked for you to reconcile instead.

`retry_owner_deadline_seconds` after the first defer, the worker drops back to the ordinary key.
Delegated children and spawned sessions always use the ordinary key. A run with no tool effect restarts
its prompt.
