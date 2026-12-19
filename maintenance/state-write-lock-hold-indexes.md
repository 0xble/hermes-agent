# State write-lock hold indexes

Fork patch identity: `state-write-lock-hold-indexes`.

## Required behavior

Reduce state.db writer-lock holds without changing transaction boundaries or adding
caps, queues, pauses, or chunking:

- Boot handoff scans use the covering `idx_state_meta_local_policy_route` index.
  A repoint probes `idx_state_meta_local_target` for each ID from `json_each`. The full scan
  (`moved_receipts` with no owners, run at every boot by `release_handed_off_receipts`) carries the
  index's literal `GLOB` predicate. A bound `GLOB ?` cannot imply it, so the forced index raised
  "no query solution" and the fallback parsed every receipt's JSON. That was about 8 minutes of the
  2026-11-29 boot, measured with py-spy. On that store's clone the literal scan takes 24 s cold.
  `_epoch` and `hand_off_conversations` remain in the same write transaction.
- The boot restore query (`persistence/sqlite/authority/_local.py` `local_receipt_ids`)
  reads `idx_state_meta_local_policy_target`. Its literal `GLOB` is the index predicate, because a bound
  `LIKE` cannot imply it and the planner would scan every row and parse every receipt's JSON. On a
  70k-receipt clone (2026-11-28) the scan dropped from 462 s to 17.9 s cold (0.3 s warm), and the
  404-row result was identical. A missing index falls back to the unforced query.
- The local reset lookup (`hermes_state_local.local_lineage_index`), which runs on every session list
  and count and on each cache miss after a commit, reads the same covering index. A receipt has more
  than one lineage segment only when its entry no longer points at its own id, so the scan compares
  the index's parsed entry session id with the key and parses receipt JSON only for those rows. The
  old query parsed every receipt's frozen config. On the 2026-12-03 store (83k receipts, about 65 KB
  each) that took 144 to 390 s and pinned a WAL read snapshot for the whole call, while the indexed
  form took 0.09 s. Its results are the same, and a missing index falls back to the unforced query.
- Held-media collection uses the partial `idx_session_admissions_held` index. The
  exact predicate is shared by the schema DDL and production query, with no
  `json_valid` guard.
- Session-row prompt cleanup deletes only the newly stored hash when it is not
  referenced by either session prompt or tool-name column. The upsert's
  `COALESCE(sessions.system_prompt_hash, excluded.system_prompt_hash)` means an
  existing session hash is never replaced, so the targeted delete is equivalent to
  the previous unbounded cleanup for the hash this call stores. Other orphaned prompts are
  no longer reclaimed here; the maintenance pass and session deletion still sweep them.
- Route retirement (`retire_routes`, every delete and prune batch) looks routing rows up by
  target through the expression index `idx_gateway_routing_entry_session`. The expression is
  `ROUTING_ENTRY_SESSION_SQL`, shared verbatim by the DDL and `_RETIRE_ROUTES_SQL`. Without it
  each prune batch parsed every routing entry: 144k rows and 205 MB of JSON on the default store
  in November 2026. On a clone of that store, a cron prune went from 9.7 to 45.1 sessions a
  minute, and route retirement had been 34% of the pass's non-idle time.
- Prompt and tool-pin updates, including worker receipts, collect only the previous
  hash when its binding changes. Both reference columns are checked in the same
  transaction, so one binding cannot remove a prompt still shared by another.
- The gateway housekeeping tick schedules the dedicated
  `gateway.run_housekeeping_disk.housekeeping_spillover_cache`, which sweeps spillover archives on
  the session retention window. The fork's tick had kept a private copy that passed the 24h
  media age, so every hourly tick ran `referenced_spillover_names` over every message row that
  mentions a spill. On the 75 GB default store in December 2026 that read held one snapshot for
  minutes, pinned WAL checkpoints and competed with commits for the disk.
- Saving an oversized tool result never runs the expiry sweep. Each fresh worker
  would otherwise scan message history before returning its first archive path.
  Gateway housekeeping checks references before reclaiming expired files.
  A separate worker keeps scheduled deliveries moving during the hourly
  archive scan. Other cleaners stay on their original tick. The worker supplies
  the stop signal and the archive scan supplies
  the prune budget needed to interrupt SQLite on shutdown. The regressions in
  `tests/gateway/test_spillover_sweep_housekeeping.py` hold the scan open
  through the next delivery drain and interrupt an active query before deletion.
  CLI-only homes without housekeeping retain orphaned files until explicit cleanup.

The declarative indexes are created on the first writable open of an existing store
(`CREATE INDEX IF NOT EXISTS`). Each missing receipt index can scan the full set of
`gateway.local_policy.v1:*` receipts, including their frozen configuration. On the first
writable open the startup watchdog receives progress from SQLite while the indexes build.
The handler runs only on the fresh writer and is cleared on success or failure. If SQLite
stops advancing, the lease expires. Maintenance and browse connections keep their own
cancellation handlers. The held-media index build scans `session_admissions` once. The
routing index is the exception: it is not in the schema DDL. A window-bound prune pass (automatic, or an operator prune without `--now`) builds it
(`_ensure_routing_session_index`, inside the deletion window) because the build parses every
routing entry: 1.2 s on a warm copy of a 205 MB table, about 100 s on a cold store under load,
which must not land on the boot path. The build goes through the prune write path, so it yields
to foreground writers and holds the writer at most the 2 s minimum-unit ceiling. A cold attempt
that hits the ceiling rolls back, warming the cache for the next pass. Until the index exists,
route retirement scans as before. If
the receipt index is missing, `moved_receipts` falls back to the unforced query, so a store
without it is slower but never fails the boot heal or an explicit repoint. No
schema-version bump is required.

## Hold measurements

The receipt path previously reached a maximum 32.6 s with zero handoffs in 16
runs. Held-media collection reached 21.2 s. The prompt-cleanup event reached 18.3
s, but that event was a Python GC pause rather than SQL work. For prompt replacement,
a disposable 10,000-row database confirmed that the old delete scanned the prompt
table and the targeted delete used its hash index. This establishes the amount of SQL
work removed. Live latency also depends on storage and process scheduling.

## Source surfaces

`hermes_state_keys.py`, `persistence/sqlite/_schema_ddl.py`, `persistence/sqlite/authority/_local.py`, `persistence/sqlite/conversation/_store/retirement.py`,
`gateway/session_ingress_media.py`, `hermes_state.py`, `persistence/sqlite/conversation/_store/sessions.py`,
`persistence/sqlite/workers/_context.py`, `persistence/sqlite/conversation/_store/worker_lifecycle.py`,
`gateway/run.py`, `tools/results.py` and the contract tests below.

## Verification

**Contract tests:** `tests/persistence_sqlite/core/test_lock_hold_indexes.py`,
  `tests/persistence_sqlite/gateway/test_local_receipt_target_lookup.py`,
  `tests/persistence_sqlite/conversation/test_local_lineage_cache.py`,
  `tests/tools/test_tool_result_storage.py`, `tests/test_session_spillover_cleanup.py`, and
  `tests/gateway/test_spillover_sweep_housekeeping.py`.

The tests record SQL and bound parameters at the production function boundary,
assert the receipt plan with and without target ids and the held-media partial
index, compare indexed results with `NOT INDEXED` references, exercise malformed
and missing receipts plus status/media transitions, verify targeted prompt
behavior, and pin the no-index falsifier plans. Run the focused file followed by
the existing receipt, media, prompt, and runtime-schema suites listed in the PR.

## Retirement and rollback

Retire when upstream retains equivalent receipt and held-media plan contracts and
equivalent targeted prompt cleanup without running archive sweeps on tool turns. Revert the commit carrying
`Fork-Patch: state-write-lock-hold-indexes`.
