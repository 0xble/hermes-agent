# Follow-up promise guard

Fork patch identity: `followup-promise-guard`.

## Scope

A gateway agent speaks only when a turn runs. A messaging reply that promises a
later update ("I'm checking X. I'll post both answers here.") and ends the turn
without a wake handle leaves nothing that will ever run the agent again, so the
promise lapses silently. Prompt rules alone did not prevent this on an Everguide
Slack thread on 2026-12-03.

`agent/promise_stop.py` checks final messaging replies before verification
can publish them. Cron turns, delegated children and turns that do not expect
a reply are exempt. A narrow first-person follow-up promise needs a wake
handle from this turn:

- a persisted, enabled one-shot cron job delivering to this chat and thread;
- an accepted background delegation, including a manual cron run dispatched
  through background delegation;
- a background terminal process with completion notification armed;
- a Kanban card created and subscribed to this conversation;
- a persisted `goal_set` or `loop_set` mutation that leaves an active goal or
  loop on this session.

The guard uses tool results, not model intent, to recognize accepted work.
It does not hold the response stream: forcing a hold on every messaging turn
changed streaming, silence and progress delivery for all replies. On a
streamed surface the promise text may already be visible, so the guard's job
is to make sure it is backed. An unbacked promise gets one recovery
iteration. If it is still unbacked, the reply says so instead of repeating
the promise. The held candidate and nudge are excluded from durable history.

## Proof

`tests/agent/test_promise_stop.py` uses the verbatim 2026-12-03 reply. It fails
on the base and passes with the gate.

On a failed background completion routed into a messaging thread, the gateway
substitutes a short blocker for an empty reply or silence marker. A real result
is delivered as written, and successful completions may still be silent. This
covers the silent failure in [upstream #161272](https://github.com/NousResearch/hermes-agent/issues/161272).

Contract tests: `tests/agent/test_promise_stop.py`, `tests/gateway/test_background_process_notifications.py`.
