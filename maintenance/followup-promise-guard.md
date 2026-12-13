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

- a persisted, enabled one-shot cron job resolving to this exact conversation, or
- a persisted active goal or loop on this session that can resume without a completion notification.

A background process, manual cron dispatch, delegation or subscribed ticket
can return a result. They cannot by themselves guarantee that the agent
will notice noncompletion. The scheduled check can come before or after
the dispatch. A cross-session control is not evidence for this conversation.
Matching the subject and retiring the check remain the owner’s responsibility.

The guard uses tool results, not model intent, to recognize accepted work.
It does not hold the response stream: forcing a hold on every messaging turn
changed streaming, silence and progress delivery for all replies. On a
streamed surface, a held reply's preview is withdrawn through the stream
consumer's segment retract, the same path that drops a streamed silence
marker, so the recovery answer starts a fresh message. An unbacked promise
gets one recovery iteration. If it is still unbacked, the reply keeps its real
content, drops the promise sentences and says the follow-up was not arranged.
The held candidate and nudge are excluded from durable history.

Keep timing in the response rules. Dispatch and retry notices refer to
that single owner. Reuse the existing schedule for the same promise. If
there is no way to detect noncompletion, report the available result
without promising a later message.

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

`tests/tools/test_delegate_dispatch_note.py`
covers the dispatch note.

Contract tests: `tests/agent/test_promise_stop.py`, `tests/gateway/test_promise_stream_retract.py`, `tests/gateway/test_background_process_notifications.py`.
