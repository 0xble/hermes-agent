# State.db prune lock batching

## Scope

Automatic session retention pruning is destructive background maintenance. It must not spend its daily throttle on a daytime run or hold SQLite's WAL write lock while deleting an unbounded session/message/FTS set.

Fork-Patch-Backfill: dd8b51a7f52d926fc084cd7e84bc8b72a651ff0f; state-prune-lock-batching

Retry sweeps read candidate IDs before opening the immediate writer transaction,
then revalidate only that bounded set while claiming. A busy writer therefore
defers the claim phase without holding the writer lock during the scan.

## Contract

- The automatic-prune function itself and its gateway/CLI callers run only when `maintenance.deletion_window` is open. Outside the window they return before touching the state database or spending throttle markers, so alternate entrypoints cannot bypass the gate.
- Retention pruning selects candidates read-only, then rechecks each bounded batch inside its own idempotent write transaction. Active write guards protect the complete compression-descendant lineage, not only the rows in the current batch.
- Each batch commits before the next batch begins and yields briefly so foreground writers can acquire the lock. Unreferenced system prompts are also removed in bounded transactions.
- `_execute_write_marked` emits a warning when one acquired transaction holds the lock for several seconds, including the originating callback, process id, bounded transcript target and input-row count when known. Acquisition time is separate from the lock-hold threshold. Callback wall/thread-CPU time, commit/rollback time and settlement outcome distinguish expensive work from a failed or slow commit without logging transcript payloads or SQL.
- The same attempt-local `WriteMetrics` context retains archive/mark-inactive, insert (including inline FTS), clone (including inline FTS), display-reconcile, callback-total and commit/rollback timings, with affected message-row counts. Callback-total includes the named callback phases, so those durations must not be summed. Failed transactions report attempted row writes, not committed totals. Fast transactions add no log lines or diagnostic SQL. On macOS, the lock-owner diagnostic says `/proc/locks` is unavailable rather than claiming that a holder released just before the deadline.

## Operator Prune Window and Single Pass

On 2026-11-07 an agent ran `hermes sessions prune --source subagent|cron --older-than 7 --yes` at 11:00 AM PT against the 107 GB default store. The CLI handed the work to the gateway's shielded `session.prune`, gave up after its 600 s client timeout, and its loop started the next source while the first pass kept running in the gateway. Two passes alternated 5-20 s transactions with a 10 ms gap until a restart at 4:26 PM, and foreground writers (Telegram replies, the delegation retry sweep) waited behind them.

- `hermes sessions prune`, the owner's `session.prune` and `POST /api/sessions/prune` refuse to delete outside `maintenance.deletion_window`, naming the configured window. Dry runs still preview. `--now` (CLI), `now: true` (RPC and web body) is the explicit daytime override.
- A window-bound pass (`prune_sessions(within_deletion_window=True)`: every manual prune without the override and automatic retention) stops between transactions once the window closes and leaves the rest for the next run. Automatic maintenance does not start a VACUUM after the window has closed.
- The CLI sends `now` only when `--now` is given, so a CLI newer than its gateway still prunes inside the window. `session.prune`'s canonical params declare `now`. The dashboard's prune toast shows the refusal reason. The web route reads the window from the dashboard's active profile, not `body.profile`.
- One prune pass per store runs at a time in a process (`hermes_state_prune_pacing.prune_pass`). A second request while the first is still running is refused with `prune_in_progress` instead of starting beside it.

## Per-Transaction Cost

The 25-session transactions were slow because of fixed work, not FTS: messages were already deferred to bounded cleanup pages (`rows[none]` in every slow-write warning), and the warnings showed ~6 s of thread CPU per batch. `retire_prunable` and `retire_local_receipts` each re-read and JSON-decoded every local creation receipt (19.6k rows, 1.15 GB, mostly each cron fire's stored launch request) inside every batch, and `retire_routes` decoded all 41.5k routing entries in Python. Cold pages pushed a batch to 9-22 s of wall time.

Both receipt paths now resolve each id's receipt by primary key through its lineage owner (`local_lineage_owner`, the `sessions.chat_id` pointer that `local_conversation_ids` and explicit deletes already use), and routing entries are filtered in SQL. Known gap, shared with explicit deletes: a reset segment whose `chat_id` was rewritten by a lane move no longer resolves to its owner, so a sweep can take it without the rest of its conversation. The live default store had 0 multi-segment receipts and 0 owner-pointer mismatches on 2026-11-07. Candidates are grouped by local conversation before batching, because `retire_prunable` sweeps a conversation only when all its segments share a transaction. On a synthetic store of the same shape (20k receipts of ~58 KB, 40k routes), a 25-session `retire_prunable` went from 2.5 s to 0.02 s with the same receipts and routes retired. Each pass also sizes its next batch by measured hold time (`PrunePacer`: halve above 0.5 s, down to 1 session) and pauses at least as long as it held the lock (0.05-2 s).

## Bounded Deletion

Session-count pruning batches alone do not bound a large transcript's FTS-trigger work. Explicit single, bulk/chain and runtime deletes, and retention pruning, now publish the existing durable retirement fence before reclaiming messages. Guard, expected-id and expected-display checks remain inside that retirement transaction. Public session, transcript, timeline and search reads exclude the retired ids, including hidden/archive and LIKE fallback routes. Late transcript appends and child creation reject a retired id or parent.

`hermes_state_deletion.py` extends the same retirement marker with pending cleanup, rather than adding a schema or independent deletion identity. Explicit single, bulk and runtime deletes use pages of 64 rows / 256 KiB, 8-row SQL steps and a fixed 10 ms yield. Inside a retention budget, pages use 16 rows / 64 KiB, single-row SQL steps and adaptive 50 ms–2 s yields. Both paths admit an oversized row alone, enumerate lengths on a reader outside the writer lock, and stop a page after the 100 ms work target. All existing FTS delete triggers remain enabled.

Each retention pass creates a fresh budget for its own store, never a shared budget across served profiles. `max_seconds`, when supplied, and the end of an admitted deletion window bound candidate reads, SQLite VM work, cleanup pages and transcript unlinks. Without either bound the pass has no total runtime deadline. All capped prune writes use `run_prune_write`: roll back a 250 ms expiry, yield, halve the batch or page and retry in the same pass. Only the minimum unit receives a logged byte- or observed-work-scaled cap, bounded by 2 s and the pass/window deadline. Atomic local conversations stay together when batches shrink. Failure to fit the scaled cap logs an error naming the session. The window admission policy remains authoritative: a closed fallback specification cannot turn an admitted always-open policy into an already-expired deadline. SQLite progress handlers interrupt expensive statements, including FTS triggers. An OS fsync or blocked filesystem operation cannot be preempted.

A minimum unit expiring at its scaled cap records `cleanup.attempts` and `cleanup.last_expired_at` on its existing retirement marker and defers that session for the rest of the pass. A deferred retirement rechecks eligibility, guards and idle conversation membership before publishing that fence, with `cleanup.retirement_pending` retaining its unfinished receipt work. When the staged fence itself rolls back, its fallback reruns the caller's selection in the fence transaction and fences only the attempted ids that are still eligible, so a pin, reactivation or write guard committed in between keeps the session. Cleanup resumes that work before deleting messages. Deferred markers are tried first on the next pass, before candidate selection, without blocking unrelated victims. Previously expired pages start at 1 row. Lock misses yield with no transaction held and retry the same unit until the pass deadline, so foreground writes win without abandoning the whole prune. Media collection gets a separate 2 s slice capped by the remaining pass budget, even when no new sessions match. SQL reference scans and file loops check that slice, retaining uncollected candidates for later passes.

An unbounded pass continues retrying a foreign writer without adding a deadline. It warns at most every 30 s, including the write-lock holder when identifiable. Per-write FTS merges remain deferred during retention, then one incremental merge command per present index runs at pass completion inside the remaining budget and transaction cap. Exhausted passes skip that maintenance step.

The next explicit delete or retention prune resumes pending work. Spillover pointers are retired per page before their rows disappear. Session rows are removed only after their messages, and pending markers cannot expire or be replaced by another sweep. Each page rechecks its original marker so a delayed cleaner cannot delete a later generation. System-prompt cleanup remains separately bounded.

Runtime session resolution and the shared compression/branch/reset child-row publisher check the existing retirement fence inside their write transaction. A retained physical row cannot authorize new admissions, workers or child publication. Pending cleanup isolates and logs each marker's integrity failure, retaining its fence and retry work rather than disabling a guard. Unrelated deletes and prunes continue, but failures reclaiming the caller's requested ids still propagate after the pass.

`tests/persistence_sqlite/core/test_session_delete_batches.py` covers a 1,025-message single/chain/prune regression, another SQLite writer committing between pages, interruption immediately after retirement and after a committed page, restart/next-prune recovery, invisibility through FTS and LIKE, propagated database errors, pending-marker expiry, snapshot fences, and message-byte bounds. Existing guard, cascade, compression, retirement, media and prune tests remain authoritative.

Contract tests: `tests/persistence_sqlite/core/test_compaction_prepare_snapshot.py`, `tests/persistence_sqlite/core/test_compaction_prepare_fallback.py`,
  `tests/gateway/test_session_prune_budget.py`, `tests/hermes_cli/test_sessions_owner.py`, `tests/persistence_sqlite/core/test_prune_cleanup_progress.py`, `tests/persistence_sqlite/core/test_prune_pacing_regressions.py`, `tests/persistence_sqlite/core/test_prune_sql_deadline.py`, `tests/persistence_sqlite/core/test_prune_write_recovery.py`.

## Compaction Attribution

The existing slow-write warning retains `compaction_prepare`. For
`SessionDB.archive_and_compact`, held-summary checks, held-row CAS and coverage
proof run in an independent read-only snapshot before `BEGIN IMMEDIATE` when
held messages/CAS are supplied or more than 8 unresolved dicts need coverage.
The cheap lease path retains its original transactional preparation and SQL
content matching. Only the plain content-match branch above that width builds
the role/content index. Retired-row and merged-run resolution are unchanged.
The freshness token is captured in that same snapshot and covers only the target
session: its transcript/runtime revisions and generation, plus a streamed digest
of active row ids, timestamps, durable identities and CAS-owned columns not
covered by the transcript revision trigger. The large content/tool/reasoning
bodies are fenced by that revision instead of copied or hashed in the writer
transaction. No full payload copy survives preparation. Summary markers and
untriggered sidecars remain fenced. The revision covers UPDATEs. Inserts/deletes
are fenced by the id set, and supported writers never delete/reinsert or REPLACE
an existing id with changed bodies and identical identities. Arbitrary SQL that
does so is outside this fence. Unrelated session writes cannot invalidate the proof.
A changed token rolls back the attempt and repeats preparation outside the writer
lock. After 2 optimistic attempts, the final attempt prepares inside the writer
transaction, preserving the original compaction's progress under contention.
Each attempt refreshes the display-fold plan outside the lock as well.
A SQLite transaction retry that rolled back all mutations can reuse the session
proof. If only the writer-wide display token changed, revalidate the compact
identity and order columns of the session's old visible prefix using its
display indexes. The snapshot and its high-water row ID come from the same
reader transaction. An equal prefix keeps the affected-group path and includes
new rows above the high-water ID. Connection replacement, a changed prefix,
missing identities, unknown storage types, and read errors retain the full-fold fallback. The
`display_prefix_revalidated` counter identifies this path in lock warnings.

Independent snapshot reads use the reader pool's IOERR retry and storage-error
classification. Reader exhaustion or a persistent read failure falls back to
transactional preparation. Actual writer-side errors still propagate through the
normal transaction policy.

Lease expiry/ownership and model-config merging remain transactional. The
receipt-owned `archive_on_connection` entry point retains preparation on its
caller's transaction, sharing the same proof implementation. Its atomic receipt
contract is unchanged.

`compaction_prepare` includes the off-lock preparation duration for the accepted
snapshot plus transactional lease/config checks. It can exceed `callback_total`
and the measured write hold. Other phases retain their write-lock scope:

`archive_enumerate` (active/carried/tail selection and rewind preparation),
`archive_timestamp_carry` and the final `session_counters` update. Both the
watermark and proved-coverage paths use these buckets. Disjoint enumeration
regions accumulate into the same attempt-local bucket.

`display_reconcile` contains `display_index` and the planned or full fold. Within
`display_index`, `display_identity_enumerate` and `display_backfill_enumerate`
each include SQL execution, cursor stepping, SQLite-row materialization and
dictionary insertion. `display_materialize` covers sorting ids and building the
unique result list. Each of these 3 buckets also emits a `_cpu` duration from
`time.thread_time()`, sampled around the whole region, never per row. The optional
CPU measurement uses the existing phase map and is a no-op without an active
metric context. These are Python/SQLite region measurements, not SQL-only timings.
The identity cursor uses the identity index. The backfill cursor uses its partial
index to find candidates but reads stored identity/order fields from the table.
Neither cursor reads message payloads.

`display_identity_rows` and `display_backfill_rows` count cursor rows, including
retained active or compacted history, not just this compaction's input. A row with
a non-NULL identity and NULL order occurs in both cursors.
`display_materialized_rows` counts unique rows after dictionary deduplication. Thus
the cursor counts may sum to more than the unique count. Completed enumeration
counts in a failed transaction describe attempted work, not committed rows.

Except for the off-lock portion of `compaction_prepare`, these buckets are inside
`callback_total`, and the display buckets are
nested further. Do not sum parent and child durations. Thresholds, outer callback
thread-CPU timing, rollback behavior and metric isolation remain unchanged. No
extra diagnostic queries, SQL tracing, row payloads or per-row clocks are added.
Wall/CPU separation distinguishes elapsed time from CPU work by this thread,
not the specific reason for a gap. These measurements do not establish an I/O,
GIL, scheduling or index bottleneck, and do not claim a latency improvement.

## Nightly Pass Start and Cut-Off

The state.db maintenance chore used to run every 60 housekeeping ticks, so a nightly pass began at a random minute inside the window. On the live store in late November 2026 the passes started at 05:11, 05:18, 05:24, 05:47 and 05:53, pruned about 20 sessions a minute until 06:00, and returned without stamping anything. Some nights the tick never landed in the window. The 30-day backlog kept growing while `last_auto_prune` stayed at 2026-11-17.

- The chore is checked every 5 ticks, so a pass starts within minutes of the window opening. Outside the window each check is a cached config read.
- The pass runs on its own thread (`gateway/state_db_maintenance.py`: `StateDbMaintenancePass`, beside the `housekeeping_state_db_maintenance` chore it runs), registered with `process_ownership` as a writer, so a pass that uses the whole window never holds the tick that drains deliveries and writes heartbeats. A tick that finds the previous pass running skips it.
- Shutdown stops a running pass: the pass's cancel signal (`hermes_state_prune_budget.prune_cancel`) is the housekeeping stop event itself, so it fires the moment shutdown sets that event, whatever the housekeeping loop is doing. The prune budget checks it like its deadline between transactions and in its SQLite progress handler, and VACUUM and the completion stamp check it too. A stopped pass is partial like one the window cut off, so a restart inside the window waits for at most one transaction, not the rest of the window.
- A pass the window cuts off stamps `last_auto_prune_partial`, logs how many sessions it pruned, and leaves the 24-hour throttle unspent, so the next window resumes the backlog. A completed pass stamps `last_auto_prune` as before.
- `ProfileOwnership.start_writer` drops finished writers, so a recurring writer thread does not grow its list.

## Cron-only retention

`sessions.cron_retention_days` (unset by default) adds a second auto-prune pass after the general one: ended sessions with `source='cron'` that have an admission proving the cron owner fired them (`cron-owner`, `cron:` request ids), no other admission, and at most one distinct user message, counting archived rows and deduplicating compaction copies by `message_uid` (`prune_sessions(cron_fire_only=True)`). The admission ledger is the proof that nobody talked in it: every input into a local session, including a person's message to a read-only cron session (refused in `gateway/session_cron.py` `execute`), is admitted under the sender's principal first, so any human attempt excludes the session. The user-message bound is a second guard. A legacy cron row with no admission, and a fire with any child other than its delegate subagents (a branch someone continued), keep `retention_days`. The pass uses the same window, budget, cancellation and deletion fence, so each session's local receipt retires with it. Any other admission or a second user message (a reply, a branch, another principal) keeps the session on `retention_days`. On the default store in November 2026, 58,696 ended cron sessions had no live user message, 10,710 had one and 11 had more. Brian chose 14 days on 2026-11-28 ("Yes, 14 days"); sessions with his conversations keep the general retention.

## Source surfaces

`gateway/run.py`, `gateway/state_db_maintenance.py`, `gateway/runtime_ownership.py`, `gateway/session_prune.py`, `hermes_state_prune_budget.py`, `hermes_cli/cli_auto_maintenance.py`, `hermes_cli/maintenance_window.py`, `hermes_cli/sessions_cmd.py`, `hermes_cli/web_routers/sessions.py`, `hermes_state_prune_pacing.py`, `persistence/sqlite/conversation/_store/retirement.py`, `persistence/sqlite/authority/_local.py`, `persistence/sqlite/admin/_maintenance.py`, `hermes_state.py`, `hermes_state_transactions.py`, `persistence/sqlite/conversation/_store/messages.py`, `persistence/sqlite/conversation/_store/compaction_prepare.py`, `persistence/sqlite/conversation/_store/coverage.py`, `persistence/sqlite/conversation/_store/compression.py`, `hermes_state_write_metrics.py`, `persistence/sqlite/_state/lockowners.py`, and their focused tests.

## Focused regression

```text
scripts/run_tests.sh tests/persistence_sqlite/core/test_prune_pass_bounds.py tests/persistence_sqlite/core/test_auto_prune_window_close.py tests/persistence_sqlite/core/test_cron_only_retention.py tests/gateway/test_background_housekeeping_chore.py tests/hermes_cli/test_sessions_prune_window.py tests/gateway/test_state_db_maintenance_window.py tests/hermes_cli/test_session_vacuum_config.py tests/persistence_sqlite/core/test_hermes_state.py tests/persistence_sqlite/core/test_write_lock_owner_attribution.py tests/persistence_sqlite/core/test_compaction_write_metrics.py tests/persistence_sqlite/core/test_compaction_prepare_snapshot.py tests/persistence_sqlite/core/test_compaction_prepare_fallback.py tests/persistence_sqlite/core/test_transcript_write_diagnostics.py tests/persistence_sqlite/conversation_store/test_compression_lease_refresh_before_publish.py
```

## Retirement

Remove this patch when upstream retains the deletion-window gate (automatic and operator prune, with an explicit override), single-pass prune per store, receipt retirement without full receipt scans, bounded automatic prune transactions with guard-safe lineage handling, and cross-platform long-lock diagnostics.

## Rollback

Revert the commit carrying `Fork-Patch: state-prune-lock-batching`.
