---
title: Quota Routing
description: Pick a background session's model family once at start, admit Grok only in its final quota window, and keep every automatic fallback inside the admitted family and included billing lane.
sidebar_label: Quota Routing
sidebar_position: 9
---

# Quota Routing

Quota routing picks the model family (Sol, Claude or Grok) for a background session once, when the
session's logical execution starts. Later fallback never changes that family. It is off by default.

A logical execution is:

| Surface | Owner key |
|---|---|
| Kanban worker | board, task id, execution sequence |
| Cron job | job id and the scheduled fire |
| Delegated child | the parent's key, the `deleg_*` invocation id and the child index |

## What it does

- **Grok admission.** A Kanban worker, an unpinned cron job or a delegated `worker`, `explorer` or
  `coder` child runs on Grok only if all of the following hold:
  - the Grok weekly window is in its final 48 hours
  - usage is behind pace
  - the quota reading is fresh
  - the Grok credential is on the included lane, with no cooldown
  - the legacy burn job's writes are fenced

  Any unknown, such as a stale reading, a missing session id or an unavailable admission store,
  refuses Grok.
- **Refusal installs the default.** When Grok is refused, the surface's own non-Grok default
  becomes the automatic pin before any fallback runs. A Grok or family-unknown entry in an inherited
  fallback chain is dropped.
- **Durable record.** Each admission is stored in the profile's `state.db` (`quota_admissions`).
  A restart, retry or compressed continuation of the same execution reuses it. A different execution
  presenting the same session id is refused Grok. Records unreferenced for 24 hours are abandoned.
- **Family and lane fence.** Every automatic recovery path refuses a route outside the admitted
  family or concrete model, and any credential whose lane is not `included`. These paths are init
  fallback, mid-turn fallback, credential recovery and the cron pre-agent fallback. A refused route
  fails the turn rather than sending a request. An explicit `/model` is a user override and clears
  the fence.
- **Execution id.** On providers that opt in with `hermes_request_class: true`, Hermes sends
  `X-Hermes-Execution-Id` with the admission's id. It differs for every cron fire, sibling child and
  fresh Kanban run, and it stays the same across retries and resumes. `prompt_cache_key` and the
  request body are unchanged.

An explicit pin always wins, and the picker never rewrites it. Explicit pins include a cron job's
model, provider or base URL, a Kanban card's model or provider override, and a delegation task's
`model` alias.

## Configuration

```yaml
quota_routing:
  enabled: false            # master switch
  routes:                   # the one family/lane table admission and recovery read
    - {provider: custom:openai-proxy, model: "gpt-*",    family: sol,    lane: included}
    - {provider: custom:claude-proxy, model: "claude-*", family: claude, lane: included}
    - {provider: xai-oauth,           model: "grok-*",   family: grok,   lane: included}
  grok:
    provider: xai-oauth     # the concrete Grok route admitted in the final window
    model: grok-4.3
    state_dir: ""           # burn job state ("" = <HERMES_HOME>/state/quota-burn)
    poll_interval_seconds: 300
  retry_owner_key_env: ""   # .env variable holding the CLIProxyAPI retry-owner client key
  retry_owner_deadline_seconds: 1800
```

A route that matches no row has no family and is never admitted. Under an active fence it is also
refused as a fallback.

## Kanban owns proxy defers

When `retry_owner_key_env` names a key, a quota-admitted Kanban worker sends that key on its own turn
requests, alongside its execution ID. CLIProxyAPI answers that key, and only that key, with a typed
pre-send defer (`quota_floor`, `quota_stale` or `traffic_defer`) instead of waiting inside the
request. The worker then ends the run as a neutral rate-limited requeue and records a checkpoint on
the card. The next claim resumes that checkpoint under the same admission and execution ID, keeping
the completed tool results, so no tool effect runs twice. If an effect is uncertain, such as a tool
that timed out, the card is blocked for you to reconcile instead.

`retry_owner_deadline_seconds` after the first defer, the worker drops back to the ordinary key.
Delegated children and spawned sessions always use the ordinary key. A direct Grok 429 or 5-hour
limit after a tool effect resumes the same way. A run with no tool effect restarts its prompt.
