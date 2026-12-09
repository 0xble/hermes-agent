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
streamed surface, a held reply's preview is withdrawn through the stream
consumer's segment retract, the same path that drops a streamed silence
marker, so the recovery answer starts a fresh message. An unbacked promise
gets one recovery iteration. If it is still unbacked, the reply keeps its real
content, drops the promise sentences and says the follow-up was not arranged.
The held candidate and nudge are excluded from durable history.

A background delegation is a wake handle, but it wakes the parent only when the
work ends, which can be over an hour later. The guard does not time a promise.
The background dispatch note in `tools/delegate_tool_dispatch.py` therefore tells
the parent to give a waiting user a check-in time and create a one-shot cron job
for it in the same turn. On 2026-12-08 a reply promised a list "when it
finishes" behind an accepted delegation and the user heard nothing for 100
minutes.

Posting and sending count as promises only in the first person singular. "We'll
send Joe the link once…" describes a workflow, and "I'll share the list here:"
delivers content now.

## Proof

`tests/agent/test_promise_stop.py` uses the verbatim 2026-12-03 reply. It fails
on the base and passes with the gate.

On a failed background completion routed into a messaging thread, the gateway
substitutes a short blocker for an empty reply or silence marker. A real result
is delivered as written, and successful completions may still be silent. This
covers the silent failure in [upstream #161272](https://github.com/NousResearch/hermes-agent/issues/161272).

`tests/tools/test_async_delegation.py::test_background_payload_tells_parent_to_arm_a_check_in_for_a_waiting_user`
covers the dispatch note.

Contract tests: `tests/agent/test_promise_stop.py`, `tests/gateway/test_promise_stream_retract.py`, `tests/gateway/test_background_process_notifications.py`.
