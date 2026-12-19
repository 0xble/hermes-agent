# State writer pressure

Fork patch identity: `state-writer-pressure`.

## Required behavior

Internal `state_meta` lookups use an exact key range and the binary primary-key index. The public `state_meta.list_prefix` API folds ASCII case, treats wildcard characters literally and returns rows in insertion order. It uses `idx_state_meta_prefix_nocase` for the prefix and orders matches by `rowid`. Both paths must avoid scanning the table. The extra index is additive and can remain in place after rollback.

The original full scans on a store with about 390,000 rows filled the 8-connection read pool. Overflow reads then used the writer connection and writes waited about 8 s. `tests/test_state_meta_prefix_index.py` checks both query plans.

- A write that waited at least `WRITER_PRESSURE_WAIT_S` (10 s) for the in-process state.db writer
  marks the writer convoyed, whether it acquired the mutex or timed out.
  A short-budget retention or activity write yielding early does not count as a convoy.
  The kanban dispatcher spawns no new workers until the mark is `WRITER_PRESSURE_HOLD_S` (120 s) old
  (`_tick_spawn_budget`, `DispatchResult.writer_pressure`). Ready cards stay queued. Extra workers
  cannot drain a convoy on one writer, and each waiter past its patience exits unsaved.
- The periodic PASSIVE checkpoint no longer drops its turn when another maintenance pass (an FTS
  merge, which runs for seconds on a large store) holds the maintenance connection. The holder runs
  the deferred checkpoint when it releases the connection.
- A checkpoint that leaves `persistence.sqlite._holder._CHECKPOINT_LAG_WARN_PAGES` (262144, about 1 GiB at 4 KiB pages) frames
  behind logs one WARNING per minute with the read pool and search slots. PASSIVE can leave frames
  behind under an open read snapshot or concurrent writes. Pool occupancy alone does not prove a pin.
- Gateway hot paths that run on the event loop or per worker stay in-process and cheap, because
  every GIL holder delays the thread that holds the writer mutex. A runtime-status write that
  changes no gateway or platform state skips the profile and version lookup
  (`gateway_health.emit_runtime_status_transition`) and stamps its pid fields without resolving
  HERMES_HOME (`gateway.status._prepare_runtime_status_update`). The kanban dispatcher's `_pid_alive`
  reads zombie state through `gateway.status._pid_exists` (psutil) and spawns `ps` only without psutil.

## Alerts

`monitor-hermes-release-reliability` (0xble/scripts `src/hermes/monitor-release-reliability.py`)
prints `state-db-wal-over-2gb` when `state.db-wal` exceeds 2 GiB, and `state-db-writer-wait-<N>s`
when `gateway.error.log` shows a measured writer acquisition of 10 s or more in the last 20 minutes.

## Evidence

On 2026-11-29 about 10 concurrent kanban workers plus cron queued on one writer. Callbacks held it
0.1 s while waits reached 31 s, and 25 `WriterMutexTimeout` errors killed workers between 4:25 PM and
4:46 PM PT. `state.db-wal` grew from 2.2 GB to 4.36 GB over the same period.

On 2026-12-03 a 15 s py-spy GIL sample of the live gateway held the GIL 72% of the time. The
event-loop status writes spent 34 of the loop's 73 samples in the profile lookup, and the kanban
`ps` probe was 5% of samples. State.db writes waited a 3.76 s median for the writer mutex.
- A slow-write line (`held the write lock`) names the receipt group-commit members that took 1 s or
  more (`member[<operation>]=` wall, `_cpu=` thread CPU) and the garbage-collector pause inside the hold
  (`gc_pause=`, shown from 50 ms). Held seconds with near-zero CPU mean the holder was starved of the GIL,
  not busy. On 2026-12-11 two holds of 56 s and 149.8 s ran at 0.2 s CPU, and neither member nor
  collector time was logged. Proof: `tests/persistence_sqlite/core/test_write_hold_attribution.py`.

## Verification

Contract tests: `tests/hermes_cli/test_writer_pressure.py`,
  `tests/persistence_sqlite/core/test_write_hold_attribution.py`,
  `tests/monitoring/test_gateway_health_transitions.py`,
  `tests/hermes_cli/test_kanban_core_functionality.py::test_pid_alive_detects_macos_zombie_in_process`.
