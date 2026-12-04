# Follow-up promise guard

Fork patch identity: `followup-promise-guard`.

## Scope

A gateway agent speaks only when a turn runs. A messaging reply that promises a
later update ("I'm checking X. I'll post both answers here.") and ends the turn
without a wake handle leaves nothing that will ever run the agent again, so the
promise lapses silently. Prompt rules alone did not prevent this on an Everguide
Slack thread on 2026-12-03.

`agent/promise_stop.py` adds a stop gate after the kanban guard in
`agent/turn_stop_gates.py`. On a messaging surface (not cron, not a delegated
child, not a reply-not-expected turn), a final reply matching a narrow
first-person follow-up shape is held once, kept out of the chat and out of
durable history (`_promise_stop_synthetic` is scaffolding), unless this turn
holds a wake handle:

- a successful `cronjob`, `kanban_create`, `kanban_schedule`, `goal_set` or
  `loop_set` call, including through the deferred `tool_call` wrapper;
- a `delegate_task` result with `status: dispatched, mode: background`;
- a `terminal` result with `notify_on_complete: true`.

Handles are read from tool results because runtime policy, not model
arguments, picks inline vs background delegation and notify arming. Detection
is a regex on purpose: a miss costs nothing new, a false positive costs one
extra model call, and the nudge budget is 1 per turn.

## Proof

`tests/agent/test_promise_stop.py` uses the verbatim 2026-12-03 reply. It fails
on the base and passes with the gate.

Contract tests: `tests/agent/test_promise_stop.py`.

## Related

Upstream issue [#161272](https://github.com/NousResearch/hermes-agent/issues/161272)
(a failed background completion answered with NO_REPLY) is the sibling failure
and is not fixed here.
