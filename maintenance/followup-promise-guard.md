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

- an enabled one-shot cron job with an unclaimed occurrence resolving to this exact conversation, or
- a persisted active goal or loop on this session that can resume without a completion notification.

Check the final state, not just the original create receipt. The scheduler
owns eligibility in `cron/jobs_oneshot.py`. A recurring job with a budget of
1 run is not a one-shot. A queued manual dispatch cannot stand in for the
scheduled slot it temporarily replaced. A claimed or started occurrence cannot detect its
own stall. An expired occurrence will be held as missed even if a listing
still shows it as enabled. Check the stored record before display formatting
can hide a pause marker. The profile scheduler must not be known inactive.
Probe once at the end of the turn. If the probe is inconclusive, retain the
latest explicit readiness result from this turn. An inactive scheduler does
not invalidate an independent local goal or loop.

To verify an existing one-shot without editing it, pass its exact `job_id`
with `action=list`. The scheduler filters by ID before normalizing jobs or
looking up executions, so unrelated jobs cannot crowd the receipt out of context. The guard checks the returned ID,
then verifies eligibility and delivery against the stored job. For an external
scheduler, a local listing does not prove registration. Require a successful
enabled create or explicit registration confirmation for that job in this
turn. An edit or resume only notifies the provider on a best-effort basis.
Neither clears a reported registration failure or proves the new trigger.
An independent registered check can still cover the promise.

A resolved address alone is insufficient when the delivery policy can flatten
an origin thread or open a different one. Check native and relay surfaces.
Use the sender’s flat-session rule: a mirrored non-origin Slack group thread
without a seedable user keeps its thread even in `in_channel` mode.

A status read cannot establish a wake. A later inactive readback, local
pause, finish, clear or completion supersedes an earlier
active receipt for that lifecycle, not an independent wake. Compare the
resolved target and requester on an applied control. An explicit address
can still refer to this session.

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

Use the profile’s response timing rules. If none apply, the dispatch note,
recovery prompt and retry notice share a fallback: check in about 15 minutes
and double the interval while the result is pending. Reuse an existing check
for the same promise. Without a way to detect noncompletion, report the
available result without promising a later message.

Posting and sending count as promises only in the first person singular. "We'll
send Joe the link once…" describes a workflow, and "I'll share the list here:"
delivers content now.

## Proof

`tests/agent/test_promise_stop.py` uses the verbatim 2026-12-03 reply. It fails
on the base and passes with the gate.

A failed background completion routed into a messaging thread goes to its
owning session to screen (see [Owner-Screened Background Failures](release-defects.md#owner-screened-background-failures)).
The gateway no longer substitutes a blocker for the owner's silence marker: that
forced stale, already-retried failures onto the user.

`tests/tools/test_delegate_dispatch_note.py` and
`tests/tools/test_delegate_capacity_interrupt.py` cover the initial guidance
for dispatched and queued work. `tests/tools/test_cronjob_tools.py` checks
exact-ID verification alongside a large catalog.

Contract tests: `tests/agent/test_promise_stop.py`, `tests/gateway/test_promise_stream_retract.py`, `tests/gateway/test_background_process_notifications.py`.
