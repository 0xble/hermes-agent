# Seamless Restart Phase 1 Implementation Plan

Patch identity: `seamless-restart`, `relv0232-process-registry`, `bounded-terminal-shutdown`.

Restart and reconnect replay admission shares the existing recovery owner and
bounded priority scheduler. Its ordering, long-turn opening window, profile scope
and shutdown-source durability contract live in
[Shared Replay Admission](restart-continuation.md#shared-replay-admission).

## Process shutdown exit boundary

Signal stops use the same short cleanup/finalization deadlines as explicit
restarts, independently of how the stop is classified. Preserve the configured
drain (including zero), pending-input spool, transcript flush, session-DB
quiesce, receipts and lifecycle writes before exit. The shutdown watchdog stays
armed as a backstop; it is not the normal exit timer.

Once the watchdog's leash expires, nothing may keep the process alive. Its snapshot
runs in a helper thread bounded by `WATCHDOG_SNAPSHOT_TIMEOUT_S`, and a separate
thread calls `os._exit` after `WATCHDOG_EXIT_CEILING_S` whatever the dump, ledger,
status or foreground-kill steps still wait on. The exit function is bound when the
ceiling is armed. On 2026-11-29 at 15:27 a 58s leash expired with no dump and no
exit, after "cron interrupt notices done". The snapshot reads counters under locks
a wedged stop can hold, such as cron `_running_lock`. The old gateway refused all
work for 5 minutes until an operator SIGKILLed it.

The root cause that day was a `TypeError` in settlement:
`request_hard_interrupt` handed its message to `ManagedWorker.interrupt()`, which takes
none. The old `finally` then disarmed the watchdog. Now a phase error leaves it armed,
and `request_hard_interrupt` passes a message only to callables that accept one.

Both process entrypoints call the existing flushed hard-exit path **inside**
their main coroutine, after `start_gateway` completes all teardown/finally blocks.
Calling it after `asyncio.run` is too late: `Runner.close` first cancels tasks
and joins the default executor, whose abandoned network/cleanup jobs may never
return. Embedded coroutine callers retain their existing lifecycle.

A cancelled process exits successfully only for recorded stop intent, not merely
because teardown set `_shutdown_event`. Stray runtime cancellation exits 1 so the
service manager revives the gateway. A cancelled restart with no explicit exit
code uses 75 only for a service restart; detached/in-place restarts retain code 0.
The interrupted-cron mark and tool sweep share the existing shutdown bound;
bounded stops reserve up to 0.5 seconds (half a smaller bound) for the sweep so a
held cron fire fence cannot detach it immediately with a zero timeout.

The stop task carries `tools.environments.local.process_exit_cleanup` into its
workers. Local cleanup unlinks its known snapshot/cwd files without scanning
the shared temp directory for orphan atomic snapshots; ordinary session teardown
still removes those immediately. The managed default terminal cache is pruned by
housekeeping, while an explicitly configured `TMPDIR` remains caller-owned.
Verify `tests/gateway/test_process_exit_after_stop.py`, gateway process-exit,
bounded-adapter and shutdown-kill tests, plus `tests/tools/test_local_temp_dir.py`.

Pre-drain and post-drain resume writes, completed-marker clears, and interruption
note store access must leave the settlement tail of that same leash intact.
The existing housekeeping executor tracks a save that was already in flight so
DB close does not race it. Queued writes recheck the deadline and the captured
turn or marker under the SessionStore lock. An unfinished cut retains its
active-turn token for boot recovery, including after a native FIFO turn hands
its marker to the adapter event that sends the reply; a claim requeued unstarted
waives that recovery. An expired store phase cannot write a clean-shutdown
receipt. Shutdown notices read the already-loaded session index in place, so a
fallback notice never queues on the store lock. A note with a durable `sending`
claim remains ambiguous and is not retried. Follow [upstream off-loop work](https://github.com/NousResearch/hermes-agent/pull/116711)
for guidance, but retain this fence until upstream also bounds these waits and
preserves the same recovery contract. Regression coverage lives in
`tests/gateway/test_shutdown_resume_marker_batch.py`,
`tests/gateway/test_shutdown_recovery_marker_handoff.py`,
`tests/gateway/test_restart_interrupted_note/test_store_cutoff.py` and
`tests/gateway/test_clean_shutdown_marker.py`.

## Shutdown Notice Routing

Use upstream's `_delivery_target_key` for active chats, served home channels,
restart requesters, and already delivered update notices. Derive its profile
from the resolved adapter's native `_owning_profile`, including shared-bot
satellites. Positive Telegram IDs remain separate conversations for separate
bots. Shared groups receive one notice, and private-topic parent suppression
remains bound to the actual adapter. Native routing invariants live in
`tests/gateway/test_multiplex_notice_egress_profile_adapter.py`.

## FIFO Execution Outbox Identity

A claimed session FIFO row uses `admission:<admission_id>:<generation>` as its
durable outbox identity. Its transport envelope was already admitted before the FIFO snapshot,
and restoring that snapshot creates a new event without the process-local
admission scope. Reusing the provider update ID would suppress the claimed turn
as a redelivery of its own ingress. Keep transport redelivery dedup unchanged,
and never let caller metadata select or bypass the claimed identity.

Verify `tests/gateway/test_native_fifo_outbox_identity.py` alongside the durable
outbox and native messaging FIFO suites. Distinct maintenance wakes sharing a
task must execute once each, while a repeated provider update remains suppressed.

The generation is part of the identity because a claim can run twice: a native
turn that the owner's own restart or shutdown interrupted before its first model
call goes back to its FIFO place (`requeue_unstarted_claim`), the stopping owner
sends nothing for it, and the successor runs it under a new generation. Without
the generation the replay is dropped as a duplicate of the first claim. A turn
that made a model call, or any API, LOCAL or managed claim, still settles
`interrupted` and is never replayed. Verify
`tests/gateway/test_shutdown_unstarted_turn_replay.py`.

## Resume Marker Freshness

Startup resume admission and pending follow-up recovery use upstream's
`_is_fresh_gateway_interruption` helper. Its epoch comparison handles local
markers across DST and timezone-aware markers without changing the configured
freshness window. Keep the existing DST invariants in
`tests/gateway/test_restart_resume_pending.py` and queued-replay coverage in
`tests/gateway/test_resume_queued_followup.py`.

> **Status (2026-09-28):** S1–S3, H1, S4.1 durable outbox and G1 guardian shipped on fork `main`; the live gateway still restarts drain-first. The S4.2 router/executor split stopped after two failed spikes and was not built. The overlap and forward-only handover design was later withdrawn; see the withdrawal note below. Later changes follow repository policy, verification, review and separate runtime-activation authority.

**Goal:** Promote a new Hermes gateway release without interrupting active cron executions or in-flight conversations, while making failure and rollback observable.

**Architecture:** First detach macOS cron workers from the launchd gateway job and pin their code, then install immutable releases behind an atomic `current` pointer. Add bounded worker termination and truthful ledger reconciliation while retaining the legacy single-gateway, drain-first restart path.

**Tech Stack:** Python, macOS launchd/process groups, SQLite cron and session stores, Unix gateway control socket, Telegram polling/token locks, existing `scripts/run_tests.sh` and `./bin/ci` gates.

---

## Baseline and contract

This was written as a **fork plan** before implementation; [Shipped Status](#shipped-status) records what landed. The maintained fork `0xble/hermes-agent` `main` is the implementation base; the runtime installation and source checkout are distinct ([runtime ownership](runtime-ownership.md)). Before S1, `cron/scheduler.py::_launch_external_cron_worker` used `restart_safe_gateway_child_argv`; on non-Linux that resolver returns `in_process` (`tools/process_registry.py`), so a macOS launchd gateway does not get an external restart-safe cron worker. Linux's systemd transient-scope model cannot be copied to macOS: `launchctl bootout` terminates the job process group, but a `start_new_session` child and double-forked `setsid` grandchild can survive outside that group. Design the macOS worker boundary and explicit kill semantics around that topology, without claiming bootout alone reaps all descendants.

The profile-local `cron/executions.py` ledger records attempt owner PID/start fingerprint and immutable terminal states; it is **not a retry queue**. The current cron inactivity watchdog is idle-based, not a hard wall-clock cap. Scheduler tick locking, `pending_slot`/`scheduled_instant` deduplication, profile scope, and delivery ownership remain authoritative ([cron contract](../cron/AGENTS.md)). Current restart/delegation policy can wait or offer explicit parent-driven recovery, but does not provide uninterrupted overlapping execution ([delegation restart](delegation-restart.md)). The gateway's control socket presently supports identity/status/pause-for-update; it is a candidate coordination seam, not yet a handoff protocol. POSIX update pause/replay excludes finite client-owned gateways; their explicit refusal and lease boundary are maintained in [Disposable one-shot gateway lifetime](disposable-home-gateway-lifetime.md#contract). Upstream's open [structured safe restart PR #71876](https://github.com/NousResearch/hermes-agent/pull/71876) addresses agent-request coordination, not evidence that release pinning or two-generation handoff already exists. Recheck upstream and fork source before each implementation slice.

**Global invariants:** Never automatically retry an interrupted execution, chat turn, or delegation. Preserve one admitted owner per event/occurrence and one active Telegram poller per token; require a receipt from the owning process before acknowledging forwarded input. Preserve both gateway busy-message guards, identity/authorization and per-profile secret scope, prompt-cache stability, turn alternation, and existing durable delivery semantics. Shared databases and `~/.hermes/plugins` must remain readable and writable by both `current` and `previous` during rollback; use additive/backward-compatible migrations and dual-version contract tests, never a destructive migration during promotion. Do not infer a live runtime revision from source `HEAD`.

## S1 — macOS cron run survives gateway restart

**Dependency:** None. **Observable result:** A launchd-managed gateway can stop/restart while its active cron run continues, with its one scheduled occurrence still owned by that run. Extend the existing dispatch and handoff path in `tools/process_registry.py`, `cron/scheduler.py`, `cron/scheduler_detached_worker.py`, and relevant `tests/cron/` and macOS-marked process tests. Spawn a session-detached worker outside the launchd job's process group, with pinned profile scope, explicit startup acknowledgement, owner PID/start fingerprint, and durable state before gateway release. Do not equate detachment with an unlimited lifetime or use a bare PID as authority. A separate supervised termination strategy must reach descendants that escape through `setsid`; verify the actual macOS process topology, including double fork, rather than faking `sys.platform`.

**Acceptance:** On macOS, an actual launchd bootout/re-bootstrap during a long active cron worker leaves it running exactly once and able to finish and deliver; no second tick dispatches the occurrence. A failed launch/ack does not silently mark success or lose the claimed slot. Prove profile A→B→A scoping and Linux systemd behavior remain unchanged. Run focused tests with `scripts/run_tests.sh` and a disposable-profile launchd integration test. **Containment:** If a restart-safe worker cannot be established, fail visibly before claiming seamless behavior; keep the current restart/drain path available. This slice does not change installation layout or chat handoff.

## S2 — immutable code and reversible promotion

**Dependency:** S1. **Observable result:** A running worker continues importing the code it started with while a new gateway boots from another release. Install complete releases under `releases/<sha>/`, building each virtual environment at its final release path with a warm dependency cache. Changed dependencies require an isolated compatible environment, never mutation of an environment still used by a live release. Point `current` atomically at the candidate only after staging and verification; retain `previous` and three rollback-capable releases (do not prune a release referenced by a live gateway/worker or recovery receipt). Pin executable, working directory, import path, and release SHA at worker launch so a pointer flip cannot change its imports mid-run. Keep profile state and `~/.hermes/plugins` shared, not duplicated into releases.

Likely surfaces: `hermes_cli/update_cmd*.py`, `hermes_cli/gateway_launchd.py`, install/rollback scripts, runtime receipt tests under `tests/hermes_cli/` and `tests/scripts/`. Reconcile existing updater/snapshot and launchd service contracts rather than adding an independent updater. **Acceptance:** Promote release B while an A worker runs, verify A's actual loaded code SHA and B's gateway SHA separately; flip back to A on a staged candidate failure. Test unchanged/changed dependency paths, atomic-pointer crash points, three-release retention, live pin protection, and a consistent-copy schema rehearsal against both versions. **Containment:** No pointer flip on failed staging; retain the previously healthy release and receipts. No gateway activation follows merely from publishing this plan.

## S3 — bounded workers, delivery, and honest recovery

**Dependency:** S2. **Observable result:** A detached cron run has a hard wall-clock limit and its terminal outcome is recorded correctly whether or not a gateway is up. Introduce a configurable finite hard timeout distinct from the existing inactivity and script limits; terminate the verified worker's whole owned process tree/session, including escaped descendants, then record the observed timeout once. Extend `cron/executions.db` additively with immutable code SHA and execution identity; record delivery independently from model/run completion. The worker must enqueue durable outbound delivery when adapters are unavailable, and the next eligible gateway must deliver through the owning profile without inventing a new run. Reconcile startup ledger rows with live detached workers by verified identity and handoff state: a **live** detached worker stays `running`, never `unknown` merely because its gateway died; a proved-dead owner can transition according to existing immutable terminal rules. Do not replay external side effects, retry the occurrence, or turn ambiguous status into success.

Likely surfaces: `cron/executions.py`, `cron/scheduler.py`, `cron/delivery_queue.py`, worker termination and matching process tests. **Acceptance:** Gateway-down completion queues exactly the eligible delivery and drains it after restart; duplicate drain is suppressed by durable receipt. Live owner survives restart reconciliation without `unknown`; PID reuse and unreadable start-time fingerprint fail closed. Hard timeout kills a `setsid` grandchild and records one failure; a past terminal row stays immutable. Exercise real SQLite/profile boundaries with `scripts/run_tests.sh tests/cron/`, plus macOS detached-process integration. **Containment:** Missing reliable process identity or delivery receipt blocks destructive reconciliation, retains inspectable state, and never triggers automatic rerun.

### S2 settled decisions (implementation contract)

- **Virtual environments are per release and built in place.** Each `releases/<sha>/` owns `.venv`, built at its final path from that release's lockfile (`uv sync --frozen`). Do not physically clone or relocate a venv: shebangs, activation scripts, and metadata can retain the old absolute path. A warm-cache build on this Mac in a disposable source export took 1.60s (`/usr/bin/time -p mise x uv@0.12.13 -- uv sync --frozen --python <base-interpreter>`); this is a measurement, not a service-activation result.
- **Plugins remain shared.** `HERMES_HOME/plugins` is owned and changed independently by agentkit. Promotion does not modify it. Staging copies the relevant plugin tree and config into a disposable profile and imports enabled plugins with the candidate interpreter (without calling `register()`); an import failure aborts before the `current` pointer changes. Agentkit must keep plugin releases compatible with both current and previous Hermes releases; that compatibility contract is outside S2.
- **Promotion order is transactional.** Stage the fetched source, private venv, and plugin smoke; write `previous` to the old target; atomically replace `current`; then retain `current`, `previous`, three rollback-capable releases, and every release pinned by a live process or receipt. A failed stage leaves the old pointer untouched.
- **Runtime pinning.** launchd definitions resolve program, cwd, venv, and import path through `current`; a detached cron worker resolves `current` once at launch and pins the resulting release path for its executable, cwd, and `PYTHONPATH`. `~/.hermes/hermes-agent` remains the git source checkout and is not replaced by a release.
- **Migration and rollback.** The first promotion creates the current-HEAD release and updates the existing launchd plist through `hermes_cli/gateway_launchd.py`; `hermes update --rollback` atomically points `current` at `previous` and uses the existing restart/report/receipt path. A migration rollback points the plist back to the source checkout. Do not activate this migration on the live install without the parent owner's separate authorization.

### G1 Guardian (Opt-In, macOS launchd)

`gateway.guardian.enabled: true` enables the independent one-shot launchd guardian; it is off by default and is not installed or loaded merely by setting the key. On an immutable release with an installed gateway plist, `hermes gateway guardian install` installs its separate launchd job; `hermes gateway guardian status` reports the enable flag, installation and stopped intent; `hermes gateway guardian uninstall` removes the guardian job. Run these only for the intended profile, not as a consequence of landing source code.

A deliberate gateway stop writes `<HERMES_HOME>/gateway-guardian-stopped`; a start clears it before dispatch so failed start attempts do not leave false stopped intent. While the marker exists the guardian does not repair an unloaded gateway. It waits through `updates.release_acknowledgement_timeout_seconds` (default 180 seconds) before judging an unacknowledged release switch, and rejects stale runtime status. With an intact `current` release and matching launchd plist, it can bootstrap an unloaded gateway or roll back a failed switch to a verified `previous` release. It never repairs a corrupt pointer from the source checkout. A nonblocking lock and a cap of three bootstrap/rollback attempts per hour prevent a repair loop; loaded but unhealthy services are left to launchd or operator inspection rather than force-repaired.

Inspect `<HERMES_HOME>/logs/guardian/` for JSON attempt, result, capped and alert receipts, plus `stdout.log` and `stderr.log`. Identical recent alerts are deduplicated and receipts older than an hour are pruned. The guardian does not retry interrupted work.

The guardian job's program is `/usr/bin/osascript`, through the same `launchd_program_arguments` wrapper as the gateway, which runs `current/.venv/bin/python -m hermes_cli.gateway_guardian run` as its child. launchd records a launch constraint (LWCR) for the program binary, and the release interpreter changes under `current` with interpreter bumps, `hermes update --rollback` and the guardian's own rollback. When the guardian ran the venv Python directly, release `d32adcc2` moved it from Python 3.14.7 to 3.14.9 on 2026-10-29. From then on every spawn failed with `Unable to get updated LWCR ... error 0x3` (`job state = spawn failed`, exit 78), and the promotion's kickstart did not refresh the constraint. A guardian installed before this change keeps its old definition, because `install` refuses a differing plist. To rewrite and re-bootstrap it, run `hermes gateway guardian uninstall` and then `install` with the release CLI. Regressions: `test_gateway_guardian.py::test_guardian_program_survives_a_release_interpreter_change`, plus `test_gateway_guardian_launchd_real.py`, which runs the installer's own definition under real launchd.

## Blocking state.db work stays off the event loop

Patch identity: `seamless-restart; keep gateway startup and loop off blocking state.db I/O`
(the #345 lineage). This is core-owned: gateway admission, manager construction,
profile scoping and platform batching cannot be repaired by a presentation plugin.

The watchdog's main-thread-first dumps from 2026-10-10 showed per-turn goal
metadata reads, completion route loading, Telegram topic-recovery lazy database
opens and persisted model-override reads waiting behind SessionDB/SessionStore
locks on the asyncio thread. Warming a database handle does not make subsequent
reads nonblocking. Keep the entire sync operation (including handle acquisition,
manager construction and metadata reads/writes) in a context-preserving worker.
Keep profile scope entry, admission fences and adapter queue/timer mutation on
asyncio; Telegram topic recovery must finish before batching derives its key.
Model-override hydration and runtime-resolution commits stay on-loop, with a
monotonic override-epoch compare-and-set so /model and conversation boundaries win.
A loop-owned per-session async lock spans hydration's check/read/commit and every
async model-override memory edit plus durable write (including /resume, /new and
login clears); retain the epoch for synchronous boundaries and one-turn restores.
Reasoning and service-tier resolvers stay synchronous on-loop: no watchdog dump
implicated them, and offloading their live-session mutations races newer pickers.
/stop captures and interrupts its target before the storage await; the captured
run generation fences the delayed marker handling and cleanup from successors.

Proof surface: `tests/gateway/test_turn_state_db_off_loop.py` uses an independent
storage-controller thread and an asyncio heartbeat to pin goal/loop construction,
user-turn revival, completion scope, model rehydration and Telegram ingress.
A broken implementation is released after a two-second heartbeat bound, rather
than hanging its own asyncio timeout. Retain semantic regression coverage in
`test_goal_continuation_drain.py`, `test_goal_resume_restart.py`,
`test_goal_parked_idle_wake.py`, `test_telegram_topic_mode.py`,
`test_active_session_text_merge.py` and `tests/plugins/test_telegram_update_admission.py`.
Do not weaken the liveness watchdog, bypass SQLite/FTS locks, or change typed-turn
progress, cleanup, live status or ten-second bubble-edit behavior.

## Terminal media cleanup stays off the FIFO path

Patch identity: `seamless-restart; FIFO never waits on terminal media cleanup`.
`release_admission_media` checked transcript ownership by reading every `messages`
row (`_history_mentions`): 786 seconds for one digest on a clone of the 86 GB live
store. Run inline at settlement it held a chat's FIFO, and the settled reply, after
every photo or voice turn on every platform (2026-10-29, Telegram topic 139328).

- Settlement, `/discard` resolution, cancellation (each queued row of a `/stop` or
  `/new`) and queued-edit replacement queue the release through
  `release_admission_media_later`: one tracked worker per owner, in order, warning
  when a release takes over 30 seconds. Deferral only retains bytes longer; a
  stopping owner leaves the rest for `sweep_settled_media`.
- An admission's release reads only its `_mention_scope`: the sessions any admission
  naming the digest targeted, with their `parent_session_id` family, through
  `idx_messages_session_id`. Retired and orphaned bytes have no admission to scope
  by, so `collect_retired_media` and `collect_unheld_api_images` keep the store-wide
  pass (off the FIFO path; a follow-up should bound them too).

Proof: `tests/gateway/test_fifo_media_settlement_no_stall.py` and
`test_native_media_history_retention.py::test_the_history_owner_check_reads_only_the_admitting_conversations`.

Patch identity: `seamless-restart; /new after a restart cancels the route's queued rows`.
A `/stop` or `/new` that arrives before startup recovery mounts the route's durable
FIFO mounts it first (`_hm_mounted_owner`), so its queued rows are cancelled instead
of stranded behind the fresh session. A superseded session stays read-only, except
for its own receipts and cancelling its own queued rows (`authorize(superseded_ok=True)`):
those rows can never run, and cancelling them is what lets the session be deleted.
Proof: `tests/gateway/test_superseded_queued_rows.py`.

## Progress cards survive a restart only as a record

Patch identity: `seamless-restart; boot deletes progress cards a restart stranded`.
End-of-turn deletion of temporary progress cards is a post-delivery callback held
in process memory, so a restart mid-turn, or between the final send and the
callback, stranded every card the turn posted (about 215 deleted by hand on
2026-10-29).

- `TurnContext.track_cleanup_id` is the one tracking site. With
  `cleanup_progress` on it also records `{chat_id, message_id, pid}` on the
  session's routing entry (`SessionEntry.progress_cards`, single-entry fast save,
  off the loop). Only ids the in-memory cleanup would delete are recorded, so the
  final reply never is.
- The cleanup callback forgets its ids after one attempt; a cancelled cleanup
  keeps them. A failed run forgets them too, because failed runs keep their cards.
  A forget waits for the record writes already spawned and marks its ids on the
  turn first, so a worker-thread record still queued for the loop is dropped
  instead of landing after the forget.
- Boot (`_start_finish_wiring`, after adapters connect) deletes, in the
  background, every recorded card whose recording pid is dead, one
  `delete_messages` batch per chat. It forgets the cards that were deleted and
  keeps the rest with a failed-attempt count, forgetting a card after 3 failed
  boots. A False can be final (Telegram: already gone or past its 48h window)
  or a flood refusal, which reports every id False so a later boot retries.
  A live pid (a zero-cut predecessor finishing its turn) keeps its own cards.

Proof: `tests/gateway/test_progress_card_restart_cleanup.py`.

## Bounded terminal shutdown

Patch identity: `seamless-restart; bounded restart shutdown` (the same lineage as
`441dcf7470e` and `384dfd2e51d`). This is a core fix: terminal-tree ownership and
shutdown ordering cannot be enforced by an entry-point plugin.

- An unreadable start-time fingerprint is not exit evidence. Bounded sweeps keep
  detached roots and previously fingerprinted descendants tracked as survivors,
  without signalling an unverifiable identity or publishing `killed`.
- Active targets receive their bounded TERM/KILL sweep before synchronous cleanup
  of gone/reused detached scopes can consume the remaining shutdown budget.
  A sync that introduces finished-session `_scope_stop_pending` retries must put
  those retries after active TERM, or in the asynchronous scope-stop phase.
- Before escalation, refresh descendants while the root is alive and identifiable,
  and merge them with the pre-TERM snapshot. The old snapshot preserves already
  reparented children; the refresh captures new `setsid` children from TERM handlers.
- No drain, shutdown, grace, or settle default is increased. Unbounded callers keep
  their existing parent-first termination route. Launchd handling, upstream's
  completion-race contract, and empty-tick heartbeat skipping are not changed.

Regression: `scripts/run_tests.sh tests/tools/test_process_registry_shutdown_survivors.py`.
The tests acknowledge real worker startup through pipes, simulate scope teardown
spending the shared deadline with an Event, and deterministically clean up only
spawned processes. Retire this divergence when upstream preserves all three
ownership/ordering rules under the same finite shutdown deadline.

## Withdrawn: Overlap and Forward-Only Handover (2026-10-06)

The overlap and forward-only gateway handover feature was removed from this fork. In live use on 2026-10-05 it parked the gateway three times: consumed-scope `SystemExit(0)` followed forced or crashed exits, and the startup gate failed under load. No live handover ever completed. The feature also created unnecessary divergence from upstream.

The legacy single-gateway launchd `KeepAlive` path is canonical. Restarts remain drain-first; the gateway uses the existing launchd service and recovery behavior. Existing coordinator database files such as `~/.hermes/gateway-coordinator.db` are ignored.

The former overlap design, generation coordinator, polling transfer, owned routing/admission, startup gate, and forward-only updater are withdrawn rather than partially supported. The shipped Phase 0, S1–S3, durable outbox, immutable-release, and G1 guardian behavior remains subject to the legacy single-gateway path.

The Telegram review findings about losing the durable `getUpdates` journal and releasing the token lock before `updater.stop()` apply only to the flag-on controlled poller. That poller created `_controlled_journal` and used token-lock fencing only when `overlap_handover_enabled(...)` was true. With the flag off—the shipped default—the legacy PTB updater path is unchanged: its offset-confirmation window is pre-existing upstream behavior, and the legacy updater releases the token lock early for bounded teardown. No live legacy-path behavior was removed here.

### Leftovers after withdrawal

Profiles where forward-only handover ran may retain `gateway-coordinator.db`, `ai.hermes.gateway.g-<uuid>` LaunchAgents/labels, `forward-update.json`, `gateway_runtime.<gen>.json`, and per-PID heartbeat files. Check for generation labels manually with:

```sh
launchctl list | grep ai.hermes.gateway.g-
```

`HERMES_GENERATION_SCOPE` in an existing plist is inert after withdrawal and disappears the next time `hermes gateway install` rewrites the plist. No automatic cleanup is performed.

## Shipped Status

Every row merged with an independent `review_candidate` approval on its exact head and a green exact-SHA `qualification` check, using normal merges.

| Slice | PR | Merge |
|---|---|---|
| Phase 0: Telegram status per topic/turn | [#186](https://github.com/0xble/hermes-agent/pull/186) | `ec3bac417f` |
| Phase 0: restart follow-ups, bounded notices | [#188](https://github.com/0xble/hermes-agent/pull/188) | `396382f4ac` |
| S1: macOS cron survives gateway restart | [#187](https://github.com/0xble/hermes-agent/pull/187) | `8649c8e7ef` |
| S3: bounded workers, durable delivery | [#194](https://github.com/0xble/hermes-agent/pull/194) | `a79fbaa6d8` |
| Synthetic reply anchors (restart replay) | [#202](https://github.com/0xble/hermes-agent/pull/202) | `ceabe38a5a` |
| S2: immutable releases and rollback | [#192](https://github.com/0xble/hermes-agent/pull/192) | `d64abc4778` |
| S2: one reload per release switch | [#211](https://github.com/0xble/hermes-agent/pull/211) | `784396c5ec` |
| S4 design and 7-day baseline | [#213](https://github.com/0xble/hermes-agent/pull/213) | `2748219c1e` |
| H1: update receipt order, pointer, config | [#217](https://github.com/0xble/hermes-agent/pull/217) | `6e7f26c95c` |
| H1: manual cron outcome and delivery | [#216](https://github.com/0xble/hermes-agent/pull/216) | `24bb7b9256` |
| H1: bounded manual-run recovery | [#221](https://github.com/0xble/hermes-agent/pull/221) | `f368d1e772` |
| S4.1: durable outbox and admissions | [#218](https://github.com/0xble/hermes-agent/pull/218) | `6b2138ed2e` |
| G1: guardian launchd job | [#219](https://github.com/0xble/hermes-agent/pull/219) | `d6e1738b37` |
| G1: grace from config, stale status | [#225](https://github.com/0xble/hermes-agent/pull/225) | `c3ab78c94d` |
| S4.1: egress off loop, retention | [#226](https://github.com/0xble/hermes-agent/pull/226) | `fbef2e6be3` |
| H1: update config errors | [#220](https://github.com/0xble/hermes-agent/pull/220) | `b633a3532c` |
| H1: resumed turn reply attribution | [#214](https://github.com/0xble/hermes-agent/pull/214) | `96f6a8eb2f` |
| Part 2 review follow-ups | [#228](https://github.com/0xble/hermes-agent/pull/228) | `f7d27da20d` |
| Forward-only amendment | [#269](https://github.com/0xble/hermes-agent/pull/269) | `4f40197eba` (withdrawn 2026-10-06) |
| Forward-only cold start | [#275](https://github.com/0xble/hermes-agent/pull/275) | `8841a62478` (withdrawn 2026-10-06) |
| Forward-only promotion, rollback | [#276](https://github.com/0xble/hermes-agent/pull/276) | `942ffd6f28` (withdrawn 2026-10-06) |
| Native forward-only acceptance | [#282](https://github.com/0xble/hermes-agent/pull/282) | `60d389afb3` (withdrawn 2026-10-06) |

Drafts [#215](https://github.com/0xble/hermes-agent/pull/215) (S4.2 spike) and [#224](https://github.com/0xble/hermes-agent/pull/224) (S4.2 rerun spike) were closed unmerged.

S3 landed before S2 (its code-SHA ledger column works without releases). S2 is **opt-in** with `updates.immutable_releases: true` and macOS launchd only; its runbook, state table and qualification contract live in [seamless-restart-s2.md](seamless-restart-s2.md). One shared observe-only wait (`wait_for_release_acknowledgement`, `updates.release_acknowledgement_timeout_seconds`, default 180) completes every switch, rollback, pending-switch finish and service repair only after the new gateway acknowledges from the intended release. Each switch reloads launchd exactly once: the fleet step credits the acknowledged gateway instead of relaunching it. Disposable rehearsals with real launchd jobs and every `launchctl` call captured proved first migration, release→release, rollback, first-migration rollback, timeout recovery, repeated rollback and repair.

**Live on this Mac (2026-09-27).** Config: `platforms.telegram.extra.drop_pending_on_cold_boot: false`, `platforms.telegram.gateway_restart_notification: false`, `updates.immutable_releases: true`. Promotion took two updates: the pre-S2 updater pulled `784396c5ec` into the source checkout, then the S2 updater's no-pull reconciliation performed the first migration (receipt `update_20260927_151424_22786.json`): `current` → `releases/784396c5…`, `previous` → the source checkout, launchd `ProgramArguments`/`WorkingDirectory` through `current`, one reload, gateway acknowledgement recorded in `release-last-txn.json`. A controlled restart afterwards showed: a 240 s cron probe started before the restart kept running under its pinned release interpreter and completed once with `code_sha` and one delivery; a Telegram message sent while the old gateway was down was answered after boot; a follow-up queued behind an active turn was preserved and replayed; per-chat and home-channel notices were suppressed; teardown took 2.3 s against `ExitTimeOut` 60 with the pending-message flush recovered on boot.

**Part 2 live on this Mac (2026-09-27/28).**
- **Promotion to `96f6a8eb2f`:** ran `hermes update` from 23:53 to 23:55 PT.
  - The receipt is `update_20260927_235526_59534.json`.
  - Its steps, in order: `pre_update_backup`, `immutable_maintenance`, `immutable_release`, `immutable_activation`, `release_retention`, and outcome `success`.
  - `current` points to `releases/96f6a8eb…` and `previous` to `releases/ed54722316…`. The gateway acknowledged from the new release.
  - A pinned cron worker started under `ed54722` kept running through the reload and completed once.
  - One session interrupted by the reload was auto-resumed, and its answer was delivered to its original topic.
- **Outbox:** `gateway.durable_outbox.enabled: true` has been live since 23:57. `gateway-outbox.db` records inbound admissions and outbound sends. The first reply recorded one attempt, the Telegram message id, `delivered`, and no duplicate idempotency key.
- **Second promotion, to `f7d27da20d` (#228):** ran 00:51–00:53 PT on 2026-09-28. `current` points to `releases/f7d27da…` and `previous` to `releases/96f6a8eb…`, so both retained releases contain G1.
- **Guardian:** `gateway.guardian.enabled: true`. Installed with the release CLI (`~/.hermes/current/.venv/bin/hermes gateway guardian install`), not the source-checkout `hermes` shim, which predates G1.
  - `ai.hermes.gateway-guardian` is loaded in `gui/501` with `StartInterval` 30 and `RunAtLoad`, and pins `current/.venv/bin/python`.
  - Its first seven runs each printed `healthy`, exited 0, and wrote no stderr and no repair receipts.
  - The item-7 E2E ran at `f7d27da20d` against real launchd with disposable labels (`test_gateway_guardian_launchd_real.py`, 36 passed together with the guardian unit tests):
    - an unloaded service was re-bootstrapped within 60 s;
    - the stop marker was honoured;
    - an unacknowledged switch rolled back to the verified `previous` release;
    - no labels were left behind.
  - The production gateway was not deliberately unloaded, because doing that would cut every in-flight turn to prove a path the disposable run already covers.
- **H1 evidence:**
  - Receipt ordering and resumed-reply attribution were observed live.
  - The pointer and config validation were reproduced in a disposable `HERMES_HOME` with the release interpreter.
  - The error-surface, manual-cron, double-fork and commit/enqueue-gap items are covered by named regression tests: 30 passed at `96f6a8eb2f`. No live trigger occurred for them.

**Remaining risks.**

- **Restarts stay drain-first.** An in-flight chat turn or background delegation running during a restart or update is still cut, because `restart_drain_timeout: 0`.
  - A cut chat turn auto-resumes with a restart note, and its answer lands in the original topic. The interrupted tool call is not retried.
  - Detached cron workers are not cut, because they are pinned to their release.
  - The withdrawn overlap/forward-only handover is not a supported path.
- **Send outcome is uncertain after a crash.** The outbox holds any send whose outcome is unknown and never resends it. A crash between the platform accepting a message and the receipt commit can therefore leave a reply unconfirmed in the outbox while the user did receive it. A refused connection is treated as definitely unsent. Missing platform ids get random ids, and a multi-part send shares one record.
  - An adapter refusal made before any request (Telegram `Not connected` or `send_path_degraded`) carries `SendResult.pre_send` and records `failed_unsent`, so the same payload may be dispatched again. A final refused this way is handed to the delivery ledger, whose reconnect sweep redelivers it.
  - An outbox hold carries `SendResult.held`. `_send_with_retry` returns it as final: it never retries and never sends the "Response formatting failed" plain-text copy, which would get past the duplicate guard as a new payload.
- **The guardian never force-repairs.** It leaves a loaded-but-unhealthy gateway alone, stops after three repairs per hour, and treats a wedged heartbeat older than 120 s as unhealthy. It never repairs a corrupt `current` pointer from the source checkout.
- **Some hardening paths have only test evidence.** The manual-run kill, double-fork sweep and commit/enqueue-gap paths have regression tests but no live trigger yet.
- **The full unscoped update path can only be proven live.** Disposable rehearsals cover it with throwaway launchd labels.

Contract tests: `tests/gateway/test_process_exit_after_stop.py`, `tests/gateway/test_shutdown_settlement_budget.py`, `tests/tools/test_local_temp_dir.py`, `tests/gateway/test_multiplex_notice_egress_profile_adapter.py`, `tests/gateway/test_native_fifo_outbox_identity.py`, `tests/gateway/test_shutdown_unstarted_turn_replay.py`, `tests/gateway/test_restart_resume_pending.py`, `tests/gateway/test_resume_queued_followup.py`, `tests/gateway/test_turn_state_db_off_loop.py`, `tests/plugins/test_telegram_update_admission.py`, `tests/gateway/test_fifo_media_settlement_no_stall.py`, `tests/gateway/test_superseded_queued_rows.py`, `tests/tools/test_process_registry_shutdown_survivors.py`,
  `tests/gateway/test_progress_card_restart_cleanup.py`.

## Restart reasons

Brian, 2026-11-29: `hermes gateway restart` and `hermes update` say why. `hermes_cli/restart_reason.py`
owns it.

- **Who must give a reason:** `--reason`, else `HERMES_RESTART_REASON`, else the shell-guard
  `HERMES_RESTART_EMERGENCY` value. A terminal is asked. An agent session (`HERMES_SESSION_*`,
  `CLAUDECODE`) is refused with exit 2. Scripts and Hermes's own spawns record "no reason given"
  with their process.
- **Update exemptions:** update modes that never restart need none. `update --gateway` takes the
  pending `/update` record's reason. The reason reaches the fleet restart through the environment,
  and the post-swap argv drops `--reason` so an older target parser never sees it.
- **The reason file:** `<root>/state/gateway.restart-reason.json`, fresh for 5 minutes, written
  before any signal, kickstart, bootout or pause-for-update. `update` writes it again at the fleet
  restart. A failed or refused command removes the file it wrote. "No reason given" never
  replaces a fresh real reason, and that check runs under a sidecar lock.
- **Programmatic restarts:** `request_restart` without a reason (`/restart`, an update pause, an
  idle restart, a zero-cut handover) takes the recorded reason, else "no reason given". A refused
  handover clears it, since that owner keeps serving.
- **What the gateway does with it:** the shutdown signal handler sets `_restart_reason` from it.
  Without it, a planned restart records "no reason given", and a marker-less signal (kill,
  kickstart, crash relaunch) records "unplanned restart, no reason given". SIGUSR1 passes the
  reason to `request_restart`. The card shows it, `mark_exited` stores `restart_reason`, and the
  next boot's `record_startup` stores `prior_restart_reason` and removes the file.
