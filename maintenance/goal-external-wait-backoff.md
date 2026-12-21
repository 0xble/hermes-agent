# External-wait goal backoff

## Fork patch identity

This maintenance unit owns the fork patch identity `goal-external-wait-backoff`.

Fork-Patch-Backfill: 64b91fe87498d069db8ac2a7cf70c068a10330ec; goal-external-wait-backoff

## Required behavior

A real user turn or new actionable evidence resets the no-progress counter.
An automatic turn that only checks status or repeats a wait parks immediately.
The shared delays are 15 minutes, 1 hour, 4 hours and 24 hours. Keep the last
delay for later repeats. A requested delay may be longer. Persist the reason
and delay so a restart cannot reset the counter. Do not send duplicate notices
when only the delay or deadline changes. Preserve material outcomes and user
controls through [goal notice delivery](goal-notice-flood-retry.md).

The stable manager holds the goal while this session owes a delegated result.
Skip judgment and spend no turn budget during the hold. Release it when the
last result reaches the delivery queue, including when its worker is still
finalizing. Existing timed waits tied to a delegation count can lift early.
Explicit waits take precedence. Check live process and session waits against
their actual targets. The judge may request a deadline, relative delay or
user response. Only explicit controls can select a PID or session.

Keep at most 1 queued continuation per goal round. A later affirmative
judgment may reuse the existing admission. Use the latest dispatch for failure
recovery while preserving the durable request identity. A budget reset starts
a new round and invalidates earlier reminders. Preserve the admission checks
for stop, changed session, changed goal and a newly armed wait.
A wait acknowledgement must settle its own transaction.

## Evidence and verification

Use the [evidence classifier](../hermes_cli/goal_evidence.py) for tool calls,
including full arguments. A write or incomplete evidence must never count as
a verified read-only check. A changed status string alone is insufficient
evidence of progress. The [original comparison and test history](https://github.com/0xble/hermes-agent/blob/0ee025766816150871647786eedd0911c7c60740/maintenance/goal-external-wait-backoff.md)
documents earlier versions of this behavior.

Run the contract tests below for the wait ladder, dispatch, active worker,
reload and stale reminder cases. Exercise the CLI, TUI, adapter FIFO and
durable gateway queue with disposable stores and a scripted provider.

## Retirement and rollback

Retire when a released upstream implementation satisfies the complete contract
and passes the focused regressions. Rollback is a source revert of every commit
carrying `Fork-Patch: goal-external-wait-backoff` (production code, tests and this
record together). The durable fields remain optional, so old rows stay readable.

Contract tests: `tests/hermes_cli/test_goal_judge_delegations.py`, `tests/gateway/test_goal_continuation_idle_admission.py`, `tests/gateway/test_goal_single_pending_continuation.py`, `tests/hermes_cli/test_goal_readonly_evidence.py`, `tests/gateway/test_goal_parked_idle_wake.py`, `tests/hermes_cli/test_goal_external_wait_backoff.py`, `tests/hermes_cli/test_goal_external_wait_backoff_real_path.py`.
