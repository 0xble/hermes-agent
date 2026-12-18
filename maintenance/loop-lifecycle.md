# Loop Lifecycle

Identity: `loop-lifecycle`

## Required Behavior

Keep `/loop` agent-editable without allowing an agent to silently make a loop more active than the user's instruction permits. `LoopManager.revise` records versioned changes, requires a verbatim user quote for prompt, stop-condition, faster-cadence, or increased-run authority, and preserves in-flight lifecycle state. `replace` is the explicit full-definition path and requires user authority; it keeps a paused loop paused because resuming a user pause is user-only. Both quote requirements lift under `loops.autonomy` (see Autonomy below). Switching to self-paced counts as faster whenever the self-paced floor is below the current delay. `/loop wakeup` prompts are runtime text, never a source for a user quote. A wakeup with nothing new to report replies with a bare `[SILENT]`, which every surface hides and which never reaches the `--until` judge (see `internal-notification-silence`).

Loop/goal overlap guidance uses the scheduler's `goal_blocks_loop_tick` predicate: only an active, non-waiting goal initially defers loop ticks. Parked/waiting, paused, and done goals do not block them, and the warning appears only when the goal currently blocks ticks. In the gateway, an idle active goal can defer a due tick for at most the shorter of 1 loop interval (the floor for self-paced loops) and 15 minutes. This preserves the head start for short cadences without adding hours to a long-interval loop. An existing turn keeps its execution slot at any age. Only the durable queue described below can accept a waiting prompt while that turn runs. Every deferral of a due loop (or one awaiting recovery) logs the session and reason at INFO, at most once per session, loop and reason per loop interval: `active goal`, `full background gate`, `turn owner: running|post-turn bookkeeping|adapter active|queued|resume marker`, `route moved`, `no adapter`, `no source`, `no session key`, `session lookup failed` and `compression lookup failed`. Loops that are not yet due stay quiet. The watcher isolates each loop's wake pass, so one raising loop logs a warning with its traceback and the remaining loops and parked goals still run. The background gate remains mandatory and leaves refused ticks unclaimed and due.

The CLI's cached manager must refresh before due checks and post-turn completion so a `loop_set` revision made during a wakeup cannot be overwritten by stale completion state. A failed refresh read keeps the cached state rather than dropping an in-flight tick. Gateway and TUI paths construct fresh managers and must retain that cross-surface behavior. Receipts for `goal_set` and `loop_set` use their configured `auto_notices` gates and distinct notice keys, while requiring successful persistence readback.

Every loop write goes through `save_loop`'s stored-row transaction, and every manager
publishes the result through the `commit_and_publish_snapshot` boundary it shares with
goals. In that transaction `save_loop` assigns both writer-owned tokens: a fresh mutation
token on every durable write, including same-value lifecycle changes, and the control
fence. The fence advances when a write changes status or loop instance, or clears or
replaces an in-flight tick outside tick settlement. A definition-only revise preserves
the tick and fence. Publication adopts the committed row only while no newer
same-manager command has published, and otherwise keeps or reloads the durable winner,
so a pause, clear or replacement that lands after a commit is never overwritten in
memory. Short lifecycle controls serialize with publication, not with model judging.

User controls (set, pause, resume, clear, `clear_loop`, reset) apply only their
command-owned edits to the current stored row, so a stale pause or resume cannot revive
a cleared row. Tick claim, release, skip and recovery also apply to the stored row,
behind one outcome fence: still this in-flight tick, in the expected phase, with no live
owner. Agent revisions, replacements and tick settlement stage on a copy instead and
commit only while the stored row still equals the exact snapshot they read. A stale
revision returns `state_changed` and refreshes its manager. It cannot overwrite a newer
definition, lifecycle control or tick. Legacy cached saves compare the full synchronized
snapshot and reject newer rows.

A judge verdict for an obsolete snapshot is discarded without a completion/blocker
notice. If a newer revision retained the same in-flight tick, release only that claim
and schedule from the winning cadence with a second CAS. Never release a replacement or
new tick, or alter paused/cleared state. A settlement that loses to compression retries
against the validated child only while it still holds the same claim. Requested
run-count and configured budget caps govern every settlement, release and skip. Existing quote, cadence,
run-count, and prompt authority policy is unchanged.

The initial comparison uses the manager's complete canonical state, not only its
mutation token, so unequal legacy rows with empty tokens still conflict. No-op
returns validate inside the same SessionDB write transaction. Each new tick also
carries a claim ID that revisions retain, so abandon/re-fire cannot impersonate
the old claim even when its timestamps and counters match. Already-running legacy
ticks use their creation/fire/count identity until the next claim. Operational
read/write failures log the cause and return `persistence_failed`, preserving
staged edits only in the discarded copy. A cursor owner runs the snapshot read and CAS
through its own transaction and sees write failures directly. Only a manager with an
empty session ID uses intentional ephemeral operation.

Conflict cleanup compares against the isolated initial snapshot, never the live
manager reference. Commands on that same manager during judging may pause,
resume, abandon, or fire another tick. They cannot mutate the cleanup identity
and cause the old response to release a newer claim.

Successful empty turns, failed display notices, and interrupted turns remain
separate admission outcomes. The goal admission decision does not prevent loop
claim cleanup. Failed/incomplete output is not judged as loop completion evidence,
and the CLI's existing Ctrl+C pause remains authoritative. Gateway evaluation
uses the agent's raw final output, including explicit emptiness, before display
normalization can manufacture retry/cleanup notices. Silent replies still
skip the loop judge. This repair changes neither self-paced backoff nor the user's
cadence/quote-authority policy.

The gateway claims a wake with 1 stored-row compare-and-swap. A direct wake enters `started` with its run generation. An interval prompt waiting in the durable queue enters `queued` and binds its execution generation when its own turn starts. The transaction checks the stored loop instance, active/idle state, tick count, control generation and schedule. Loop discovery binds only the existing home context, so admission runs before turn preparation, profile hydration, `agent:start`, command hooks, command dispatch or model work. A failed admission CAS starts no work. An admitted tick is never refundable, even if adapter admission fails or a producer is cancelled after an effect.

On startup or a later scan, recovery first proves that no live, admitted, queued or restart-recovering turn owns the tick, and repeats that check at the stored-row settlement boundary. It consumes an interrupted tick as skipped with an unknown outcome and schedules the next tick on the stored cadence. It never replays the interrupted tick or pauses the loop awaiting inspection. Legacy `claimed`, `executing` and unmarked rows also have unknown outcomes and follow the same recovery rule. Tick settlement requires the synthetic wake's exact `gateway_loop_tick` identity. Missing or malformed identities and stale loop-instance/tick identities cannot settle a claim.

Explicit final `LOOP_COMPLETE` is separate from tick settlement. Before each gateway model turn,
including a queued follow-up, the gateway captures the active loop's session, instance, definition
version and control generation off the event loop. A successful final marker from a user, goal,
relay or loop turn atomically finishes that captured definition, whether idle, started or already
recovered as skipped. Completion clears `awaiting_response` and advances the existing control
fence, so a claimed wake cannot start afterward and an old settlement cannot revive it. A revision,
replacement, pause/resume, another session or failed turn cannot inherit the completion. Queued
chains carry the terminal turn's captured identity, including absence. Older callers without a
capture retain exact-tick behavior. No marker changes a loop created during the answering turn.

The model-facing loop tool's existing `LOOP_COMPLETE` route now works from ordinary gateway
turns too. User `/loop stop` remains the unconditional explicit stop route. The marker remains
present in raw final output for control processing before display filtering.

Authority admission retains the private producer projection and quiet reply context, so a
native or LOCAL wake's own reply can settle its stamped tick. Only the process-private
synthetic token bypasses the ordinary metadata allowlist. A fresh-session reset cannot
rewrite a strict synthetic transcript pin: native route-wake movement and LOCAL descriptor
retargeting share cancellation and exact-tick abandonment instead. The cancellation and
claim release remain tracked through an interrupted reset. Unpinned Kanban wakes still
move, other completions keep their existing routing, and an unknown FIFO head still bars
movement. A cancelled old descriptor never releases a newer loop instance's claim.

A due interval prompt may queue behind the same session authority’s executing turn. Its claim stays in the `queued` phase until the durable queue reaches it. Only that admission can bind the claim to a fresh run generation and advance it to `started`. A stopped or replaced loop loses its claim. Slash commands, self-paced loops and adapters without an executing authority wait for idle. A waiting prompt never falls back to direct dispatch. The admission CAS repeats the local ownership check. An owner appearing after successful admission leaves a consumed tick for recovery, never a refunded tick or wake text offered as a human reply. Gateway-authored synthetic events (`internal`) never answer pending clarify, `/update` or slash-confirm prompts, including the adapter's inline clarify bypass. Explicit `/new` retires the old conversation's loop and goal. Compression follows the existing lineage tip and preserves responsibility. `/resume` and topic rebinds are reversible, so a loop whose route resolves to another, non-tip session defers untouched until the route returns; the scanner never retires a loop. A restart marker counts as an owner only inside the auto-resume freshness window. The loop and goal scanners share one stale-marker rule: a stale marker is compare-and-swap cleared before the scan acts, and a refreshed marker wins.

## Autonomy

`loops.autonomy` defaults to `false`, mirroring `goals.autonomy`, and resolves through the same
profile-scoped `hermes_cli.goals_autonomy.autonomy_enabled` helper. When it is true:

- An agent `revise` may change any field, and `replace` needs no user quote. Each records
  `authority: "autonomy"` on its revision. A supplied quote is still validated. The
  `loops.min_interval_seconds` clamp and the self-paced floor still apply.
- A replacement without the user's words keeps `ticks_fired` and `last_fired_at`, so the
  `loops.max_ticks` backstop keeps counting. A requested `times` means that many more runs,
  and the first tick waits for the new interval (or self-paced floor) since the last one. A
  replacement keeps a paused loop paused.
- Session-control `pause`, `resume` and `stop` for loops apply at once under `via: autonomy`
  instead of creating an approval request, the same path autonomous goals use. A current user
  quote for pause, resume or stop still applies with quote authority.
- Pause authority lives in `LoopState.paused_by` (`agent`, `user` or `system`), never in the
  caller-written `paused_reason`. An agent pause applies only to an active loop. An autonomous
  resume or finish works only on the agent's own pause and refuses any other with
  `user_paused`, so `/loop pause`, a quoted pause, Ctrl+C and a tick-budget pause stay the
  user's. An agent resume re-arms no sooner than the full interval since the last tick.
- An autonomous `stop` finishes an active loop or the agent's own pause: status `done` with the
  reason, row kept. Clearing stays user-only through `/loop stop`, `/loop clear` or an approved
  control.

The external `loop-lifecycle` plugin owns `loop_set`. Targeted `revise` and `replace` use
`apply_control` only with `loops.autonomy` enabled. They apply without a quote or approval
card and store a schedule receipt in the same transaction. Local loop controls and user-only
clear are unchanged. `tests/hermes_cli/test_session_controls_remote_edit.py` verifies this path.
The plugin also uses `apply_control` for pause, resume and stop. Residual: its `set` refuses only
an active or paused loop, so after the agent finishes a loop, a new `set` starts a fresh tick
budget.

## Proof Surface

Focused tests cover LoopState compatibility and versioning, authority branches, cadence re-anchoring, preservation of ticks/route/created_at, replacement, status and wakeup text, receipt registry behavior, and stale-manager survival through CLI/TUI completion paths. `tests/hermes_cli/test_loop_settlement.py` covers continue/done/blocked races, stale revisions, legacy entry checks, no-op and commit-edge conflicts, pause/resume ABA, claim cleanup races, same-manager commands after a revision, settlement or claim commit, persistence failures, and ephemeral operation with the real SessionDB. `tests/hermes_cli/test_loop_control_atomic.py` covers stale user controls and revisions against every newer lifecycle, write failures, and cursor-owned claims, settlements and revisions. `tests/hermes_cli/test_loop_autonomy.py` covers autonomous revise and replace inside the floors, replacement keeping the tick budget and cadence, agent pause and resume waiting out the interval, the pause, resume and finish controls, refusal to lift or end a user, quoted, Ctrl+C or tick-budget pause (including a quoted pause whose reason imitates the agent), and default-off quote authority. `tests/gateway/test_loop_interruption_recovery.py` puts `finish` under the execution fence. Run the affected tests through `scripts/run_tests.sh`; run the repository's canonical gate before publication.

`tests/gateway/test_loop_tick_native_settlement.py` exercises real scheduler admission and
post-turn settlement for `LOOP_COMPLETE`, `NO_REPLY`, `[SILENT]`, and an `--until` verdict.
`tests/gateway/test_loop_tick_reset.py` admits a producer-stamped tick behind a blocked
human turn, invokes real `/new` and exhaustion reset callers, and checks that later human
input runs on the fresh transcript without executing or cloning the stale wake. It covers
LOCAL exhaustion, exact claim release, replacement-loop preservation, and idempotent movement.

### Execution-Entry Fence

`gateway/run_loop_wake.py::GatewayLoopWakeMixin` owns the shared execution fences inherited by turn, inbound and goal hosts; non-loop events pass through without runner state.

The exact session, tick, control fence and owned run-generation token travel on the event's `_gateway_loop_execution_fence`. Preparation and command/model paths revalidate that identity after awaits. Async effect producers read the stored row through the existing context-preserving executor because SessionDB opens and locks are forbidden on the gateway loop thread. Synchronous plugins read it in the worker that invokes the handler. A synchronous local control/run check immediately precedes invocation, with no await in the final check-to-call interval. Controls that win the executor-return gap therefore suppress stale work, while an interruption always leaves a started tick for skip-only recovery.

The process-local fence is keyed by store home and session, and a retired loop leaves none, so the synchronous check fails closed for it.

Sentinel installation performs the same synchronous check. All running-agent, lease and override cleanup uses the wake's captured token, never the current generation after an await. A stale wake cannot overwrite or release a successor agent or its lease. `/learn`, `/plan`, hook rewrites, aliases, plugins and skills that fall through to the model remain in the same wake and generation. A queued tick acquires its generation once before preparation. Hook rewrites to `/plan` or `/learn` still enter the canonical handler to build the same constrained prompt as a direct invocation. Synthetic prompt builds suppress transport acknowledgments. Command-only completion settles the exact tick only when dispatch actually ran; fence-suppressed hooks, handlers, exec commands and plugins keep the tick started for skip-only recovery without a finished notice. Model fallthrough settles after the model turn. Legacy direct adapters without native admission retain inline completion.

Pre-turn hygiene compression can move the started tick to a child during preparation. The fence follows only the validated compression successor that holds the same started tick, run generation and control fence, and rebinds the wake to it. Any other route defers without settling. Every fence-suppressed exit logs the session, tick and reason.

A watcher whose parent route resolves to the matching compression tip re-homes the loop with the existing migration owner: one stored-row CAS preserves the claim and retires the parent under the control fence. A failed migration logs and retains the parent for retry, never orphan-clears it.

Native behavior tests cover cancellation after admission, during preparation, after an `agent:start` effect and at model entry. Recovery consumes tick 1 and runs tick 2 without repeating tick 1. They also cover public `/new` at the final `/learn` command-check boundary with a generation-2 successor agent and lease, canonical hook-rewritten prompts, strict zero/nonzero tokens, every loop control and separate-process controls that cannot update the local cache.

## Upstream Disposition and Retirement

This is a fork-only core adaptation for the external `loop_set` plugin contract. An upstream PR is a follow-up once the plugin contract and native `/loop` lifecycle API have stabilized. Retire this unit only when released upstream behavior provides the same versioned revisions, authority split, cross-surface cache freshness, and receipt registry contract; remove the fork implementation and tests after equivalent upstream coverage is verified.

Contract tests: `tests/hermes_cli/test_session_controls_remote_edit.py`, `tests/gateway/test_authority_automation.py`, `tests/gateway/test_loop_queued_turn.py`, `tests/hermes_cli/test_loop_settlement.py`, `tests/hermes_cli/test_loop_control_atomic.py`, `tests/hermes_cli/test_loop_autonomy.py`, `tests/gateway/test_loop_interruption_recovery.py`, `tests/gateway/test_loop_tick_native_settlement.py`, `tests/gateway/test_loop_tick_reset.py`.
