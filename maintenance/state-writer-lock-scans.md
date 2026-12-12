# State writer-lock scans

Fork patch identity: `state-writer-lock-scans`.

## Required behavior

Statements that run while the state.db writer is held, or that hold read permits for long
periods, must not scan whole tables on a large store:

- `unbind_gateway_session_peer` finds a session key's routing rows in every scope through
  `_ROUTING_BY_KEY_SQL`. It walks the distinct scopes of the `(scope, session_key)` primary key,
  so each probe is an index seek. A bare `WHERE session_key = ?` scanned the whole table.
- Title lineage numbering (`next_title_in_lineage`, the alias collision path in
  `set_session_title`, and the worker `session.next_title` operation) matches `"<base> #..."`
  as a half-open binary range on `idx_sessions_title_unique` (`LINEAGE_TITLES_SQL`). `LIKE`
  folds ASCII case while the index is binary, so it could not use the index. The range is
  case-sensitive, like the unique index that decides what collides.
- Recall searches hold at most half of a file's read permits (`_MAX_ACTIVE_SEARCHES`). Further
  searches wait in the existing reader queue and expire with its existing "retry" error. Without
  the cap, 8 concurrent searches at their 30 s budget held every permit, so ordinary reads ran on
  the locked writer connection and every write queued behind them.
- An ordinary read that finds every pooled reader checked out waits up to `_READ_POOL_WAIT_S`
  (0.5 s) for a returned slot before it degrades to the writer connection. Returns and permit
  releases bump a process-wide slot generation, so a slot freed just before the wait is not lost.
  The gateway loop thread (it has its own loop reader) and `pooled_only` callers never wait. A
  nested `_read_ctx` on one thread reuses that thread's reader under a refcount instead of taking
  a second permit. A read that still degrades stamps `_writer_owner` with its call site, so a
  refused writer names it instead of "an untracked holder". This is a port of upstream
  NousResearch/hermes-agent#164622 and its follow-ups b49e4ff02d49 and bf161ee9773c onto the fork's
  `hermes_state.py` layout.

## Evidence

On the Mac Studio store on 2026-11-29 (117 GB, 148k routing rows holding 211 MB of JSON, 97.6k
sessions), the gateway logged writer holds of 25.8 s for an unbind and 12.6 s for
`session.next_title`. A stack sample of the 25.8 s holder had 115 of 116 samples in
`sqlite3BtreeNext` → `pread`. Read-pool exhaustion (up to 3,346 degraded reads a minute) lined up
with every multi-second writer wait in the same window, while ordinary writes held the lock for
under 10 ms. Workers then hit their 20 s persist timeout.

After #1597 and #1471 were live (2026-12-09 to 2026-12-10, 15.2 h of uptime), slow writes fell to
13/h, but "read pool at capacity" warnings stayed at about 48/h and about 2,400 reads an hour ran on
the writer. A gc snapshot of the gateway showed all 8 pooled readers idle at rest. Bursts, mostly
`get_session_admission` receipt polls, checked all 8 out at once and the 9th read went straight to
the writer. 11 post-restart writer-mutex timeouts named "an untracked holder".

Read-only query plans on that store: the routing probe went from `SCAN gateway_routing`
(1.2 s warm, 39.8 s cold for a full pass) to an index seek (3 ms). The lineage query went from
`SCAN sessions` to a covering-index search (0.24 s to 0.3 ms warm).

## Verification

Contract tests: `tests/persistence_sqlite/core/test_state_db_lock_holds.py`,
  `tests/persistence_sqlite/core/test_read_pool_slot_wait.py` and
  `tests/persistence_sqlite/core/test_read_cursor_wal_pin.py`.

`tests/persistence_sqlite/core/test_state_db_lock_holds.py` pins both query plans, unbind's multi-scope and
refusal behavior, lineage numbering with LIKE wildcards in the base, and the search slot cap and
release. Run it with the title, telegram-retire, routing-save and search suites.
`tests/persistence_sqlite/core/test_read_pool_slot_wait.py` pins the bounded slot wait, the loop-thread and
`pooled_only` no-wait paths, nested-read reuse and refcount, and the fallback reader's
`_writer_owner` stamp. `tests/persistence_sqlite/core/test_read_cursor_wal_pin.py` pins that a pooled or loop
reader closes any cursor left open when it goes idle, so no read mark holds the WAL checkpoint.

## Retirement

Retire each part when upstream ships an equivalent index-backed lookup or search admission, or
when the routing table or title lineage code is removed. Retire the slot wait when the fork moves
to upstream's `persistence/sqlite` layout, which already carries it.
