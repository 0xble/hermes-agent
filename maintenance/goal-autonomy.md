# Autonomous Goal Lifecycle

## Contract And Source Ownership

Fork patch identity: `goal-autonomy`.

`goals.autonomy` defaults to `false`. The existing judge, approval and continuation
behavior remains the default. When explicitly enabled, native goal management
supports agent set, revise, replace, pause, resume, clear and complete without approval.
The external `goal-lifecycle` plugin in `0xble/agents` owns the model tool. Under
`goals.autonomy`, clear requires a nonempty reason and retires only an obsolete,
superseded, duplicated or handed-off goal; cite verified takeover for a handoff.
Never clear to escape unmet criteria or failing checks. Use complete for an
achieved outcome. The shared session-control transaction records the reason and
agent/autonomy authority in existing goal revisions and the control receipt,
and the applied notice names the reason subject to the configured notice policy.
Every clear, including native `/goal clear`, appends its own clear revision with
its actor and authority. Only an autonomous clear of the current instance, found
after that instance's inherited-history boundary, carries history into the next
goal, so a user clear never inherits an earlier goal's autonomous retirement.
Native `/goal clear` and default-off controls are otherwise unchanged.

This belongs in core because contract preservation, evidence admission, atomic
completion, and idle wake admission share durable goal state across CLI, gateway
and TUI. The plugin remains a thin caller rather than keeping another goal store
or overriding scheduler internals. No core tool or dependency is added.

## Completion And Contract Preservation

`GoalManager.complete(reason=..., evidence=...)` accepts a mapping from every
exact verification item and additive criterion to a recorded proof excerpt. With
no verification items, the outcome or objective is also a required key. Proof must
match an eligible tool result recorded since this goal began, including archived
rows. Agent prose and goal bookkeeping cannot supply proof. Existing quality
gates run before completion and must pass. This validates recorded provenance
and coverage, while the calling agent owns the semantic adequacy of the proof.
Generic acknowledgments such as `ok` are refused. A proof excerpt must be a
measured passing test count, URL, SHA, or substantive text with at least 2 words
and the existing 12-character evidence minimum. Recorded provenance still binds.

Missing coverage, unrecorded proof, failed gates or a recorded hard-limit breach
refuse completion, keep the goal active and record the named gap. Successful
completion and refusals are appended to revisions and rendered by `/goal status`.
Autonomous mode does not accept the auxiliary judge's DONE as completion.

Autonomous edits patch only named contract fields. Every constraint, boundary,
stop condition, outcome, verification item and additive criterion is retained
unless a current verbatim user removal instruction names the exact item. A
replacement may change the objective. It advances the continuation-instance fence
and requires fresh proof, while preserving quality gates, consumed turns, budget
and breach history. Its reason and before/
after diff are recorded. A removal quote is rechecked under the commit lock so a
newer user message cannot inherit stale authority. Starting another goal after
completion retains the preceding goal's completion history.

Removal names may be unquoted, including exact existing names beginning with
negation or containing conditions. The parser binds the bounded complete existing
item before evaluating instruction authority; `constraint`, `requirement`,
`criterion` and `rule` are noun wrappers, not part of its identity. Case and
terminal punctuation do not change the binding. An inclusive-scope suffix applies
only to that same named removal and cannot authorize any other contract delta. Its
scope phrases come from a closed allowlist (anywhere mentioned, everywhere, memory),
so free-text qualifiers such as pending, while, for now or effective dates fail closed.
Overlapping target interpretations, questions, negated/conditional instructions,
examples, unrelated text and stale or synthetic messages still fail closed.
Binding uses the staged pre-edit requirements and the same expected pre-edit
snapshot under the writer lock; source provenance, current-input freshness and
full-snapshot CAS remain unchanged. There is no historical replay bypass.
The synthetic native regressions in `tests/hermes_cli/test_goal_removal_targets.py`
retain multiple independent constraints, verification items and subgoals, and
compare persisted goal bytes after refused edits. They cover the unquoted-name,
noun-wrapper and inclusive-scope failure shapes without private transcript data.

PR #781 owns preservation for the existing user-authorized replacement path.
This patch leaves that draft's broader default-off behavior separate and extends
the shared manager and payload normalizer only for autonomous edits.

## Blockers And Waits

A blocked judge verdict becomes CONTINUE with an instruction to choose another
route. It never pauses the goal for input. Explicitly recorded hard-constraint
violations persist as breach events and cannot be escaped through replacement.
Input waits become timed sleeps. PID and session waits have timed rechecks even
when the target stays live. Existing native idle wake admission, CAS markers,
source routing and busy-session fences remain in charge of waking the goal.

Automatic budget and gate-retry pauses become timed holds. In autonomous mode,
`max_turns` is a pacing checkpoint: exhaustion records the consumed turns in
history, resets the continuation counter and sleeps before automatically waking.
This permits ongoing model spend. Explicit contract hard limits still bind.
Autonomous resume and replacement do not refund the current counter. Genuine explicit pauses
remain paused. Legacy blocked/input/approval states and automatic pauses migrate
to active timed waits on load. Idle scans include those rows so migration is not
dependent on a new user message. Stale resume_pending takeover continues through
the existing generation-fenced gateway path.
Explicit `goal_set action=pause` controls use the native paused transition for both self
and cross-session targets. They clear wait barriers, survive reload and stay out of the idle
wake scan until resumed. Session-control pause reasons carry a control prefix so legacy
judge/budget migration cannot reinterpret model-supplied reason text as an automatic pause.
Native user pauses and default-off authority requirements remain unchanged.
The CLI idle hook refreshes its cached goal snapshot before deciding whether a
tool-authored wait is due. Reload adopts durable state and retains the existing
snapshot/CAS fences.
Cleared and completed rows remain terminal even if legacy wait fields survive.
Load and idle-store scans cannot reactivate those rows.

Autonomous continuation text rides the next user-role injection, never a system
prompt rebuild. It calls for another route or timed sleep instead of stopping
for input. The generated wording registry includes it and preserves all earlier
shipped entries, including wordings whose source branches have been retired.

## Notice Visibility

`goals.notices` and `loops.notices` default to `true`. When `goals.notices` is false, the shared profile-scoped helper
suppresses routine gateway lifecycle output, automatic CLI/TUI revival, barrier
and judge output, and every persisted `goal_set` receipt, including completion.
The legacy `goals.auto_notices` preference still independently controls inline
receipts. Loop receipts and loop completion output retain their existing policy.
Explicit `/goal status`, `/goal show`, command errors and approval requests remain
visible. Structured tool results and TUI control snapshots remain available.

Terminal session-control records with `authority.via=autonomy` settle their
cosmetic target and requester flags as `target_notice_skipped` and
`requester_notification_skipped`, including when adapters are offline. They still
perform normal cleanup, continuation admission, supersession checks and expiry.
Reconnect does not replay the skipped notices. Quote, button and session
authorities retain their outcome replies. Visibility never authorizes a mutation
or bypasses evidence, inherited requirements or wake fences.

`loops.notices: false` hides loop outcome cards and `loop_set` receipts the same
way, and settles autonomous loop control receipts like goal ones.

`notices: hidden` (per section) hides every automatic card for that lifecycle in
the gateway. That covers achieved, failed, blocked and paused outcomes, loop
completion and backstop cards, `goal_set`/`loop_set` receipts and the target's
session-control receipt for every authority. The level is `hidden`, not `none`,
because `hermes config set` turns `none` into null. Approval cards cannot be
answered while hidden, so `request_control` refuses with `approval_cards_hidden`
and asks the agent to quote the user's words, and the watcher fails any older
unposted request with the same code. A requester that was not the autonomous
actor still receives the outcome injection. Replies to the user's own `/goal`
and `/loop` commands, including the `/goal` set confirmation and drafting
progress, and the agent's own replies stay visible. CLI and TUI loop outcome and
wakeup lines follow `loops.notices` the way goal lines follow `goals.notices`.

A hidden stall card (goal blocked, paused or failed, a loop tick-budget pause or
an unachievable stop condition) must not leave the lifecycle silent. The gateway
records it in SessionDB `state_meta` (`hermes_cli/lifecycle_wakes.py`), and the
session-control watcher wakes that exact session with an internal turn through
the shared plugin injector, pinned to the recorded session ID. The agent resolves
the stall within its authority or tells the user in its own reply. Records
survive restarts, refused admission retries on the next pass, and an
undeliverable wake settles after a day. The same card text wakes a session at
most once every 6 hours, so a stall that repeats each turn cannot loop. A user's
`/stop` pause never wakes the agent. Other hidden cards only log, because the goal
or loop row keeps the outcome.

## Pause Authority

`GoalState.paused_by` records who paused a goal (`agent`, `user` or `system`).
It is never inferred from `paused_reason`. An autonomous session-control pause records
`agent`. Under `goals.autonomy` a session-control resume or clear lifts or ends only an
`agent` pause and refuses any other with `user_paused`, so a `/goal pause`, `/stop`,
Ctrl+C, quoted or system pause stays the user's even when the agent supplies a clear
reason. A current user quote to resume still applies with quote authority.
Legacy rows load with an empty owner, which counts as not the agent's.

Upstream preflight read root and affected-subsystem guidance at
`0c771d7a5ba7742bd336adb98d30058ba545e327`. Searches for goal notices and the
exact `goals.notices` preference found no applicable upstream implementation.
The correction reuses the visibility helper from `417de3eea2ef23ff4ca7df928d511e4267453eb4`
and the automatic surface guards from `53ca66814c6a47556ab6622d93d5cb7123fd7901`,
adapted to current source and extended to blocked-goal revival and both control
recipients. No upstream contribution or moving-main synchronization is included.

## Verification And Activation Boundary

Run the complete goal and session-control test inventory with the canonical
`scripts/run_tests.sh` through the machine-wide heavy-work queue. Regressions in
`tests/hermes_cli/test_goal_autonomy.py` exercise evidence completion, inherited
requirements, removal quotes, blocker and gate/budget waits, external rechecks,
legacy migration, profile selection, and default-off behavior. Historical prompt
classification runs in `tests/agent/test_synthetic_prompt_legacy_goals.py`.
Notice visibility runs in `tests/agent/test_quiet_goal_receipts.py`,
`tests/gateway/test_lifecycle_cards_hidden.py` (including the durable stall wake),
`tests/gateway/test_goal_notices_config.py`,
`tests/gateway/test_quiet_goal_control_recovery.py` and both
`test_goal_notice_surfaces.py` files under `tests/hermes_cli` and `tests/tui_gateway`.
The companion plugin tests drive the registered goal_set handler through the
native managers and durable readbacks.

Default-install worktrees can place their shared Git metadata inside the real
Hermes home. Startup recovery must apply its existing pytest checkout exclusion
before resolving or probing recovery markers. Both Git and ZIP paths leave the
running checkout unprobed, while temporary copied installations remain eligible
for recovery tests. The real-home I/O guard is unchanged.

No Hermes gateway or agent.service may be restarted, updated or reloaded by this
change's implementation task. Source merge does not establish live adoption.
Runtime installation and config enablement, real platform probes on each host,
and installed plugin activation require the separately controlled rollout.

## Breach Evidence

A BLOCKED judgment records a permanent `hard_limit_breach` row only when the judge names, in
`breach_tool`, the exact name of a non-read-only tool the agent called in the turn just judged
(case-insensitive). Evidence rows carry the called tool names read from the untruncated call
arguments, with `tool_call` bridge calls unwrapped, and the judge is shown that list. Text alone (a
draft shown for approval, a copy block, the user's report that they sent something), a tool name
that only appears inside another call's arguments, a bridge name and a read-only shell command name
nothing. An MCP tool whose server marked it `readOnlyHint: true` at discovery, called directly or
through `tool_call`, is a read too: it is left out of the judge's list and never records a breach.
An MCP tool with no recorded hint stays an action, as it does at the MCP trust gate. A mutating
MCP call such as `mcp__relay__send` still counts even in a turn that only shows a draft, since
whether it is the forbidden act is the judge's reading of the limit. The check fails closed: a call that fell outside the 120-message evidence scan is not
recorded, and a long chat history alone never counts as proof of an action. A blocked verdict that names none is
logged and records no row, and a send flagged a turn late is not recorded. Migrating a legacy
blocked goal no longer records a breach, since no action evidence is stored with its reason.

## Retirement And Rollback

Retire this fork patch when an upstream release provides the same opt-in
contract-preserving autonomous lifecycle and passes the behavioral regressions.
Rollback reverts this source/test/doc change and disables `goals.autonomy` through
the normal configuration owner. History uses the existing optional revision rows,
so earlier builds can still read the store. Reverting code alone does not reverse
already recorded goal transitions or authorize a service restart.

Stack fit: existing Python, GoalManager, optimistic SQLite snapshots, session
controls, native idle wake admission and pytest. No new dependencies or services.

Contract tests: `tests/hermes_cli/test_goal_removal_targets.py`, `tests/hermes_cli/test_goal_autonomy.py`, `tests/agent/test_synthetic_prompt_legacy_goals.py`, `tests/agent/test_quiet_goal_receipts.py`, `tests/gateway/test_lifecycle_cards_hidden.py`, `tests/gateway/test_goal_notices_config.py`, `tests/gateway/test_quiet_goal_control_recovery.py`.
