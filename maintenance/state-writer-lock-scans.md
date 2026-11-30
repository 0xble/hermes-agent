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

## Evidence

On the Mac Studio store on 2026-11-29 (117 GB, 148k routing rows holding 211 MB of JSON, 97.6k
sessions), the gateway logged writer holds of 25.8 s for an unbind and 12.6 s for
`session.next_title`. A stack sample of the 25.8 s holder had 115 of 116 samples in
`sqlite3BtreeNext` → `pread`. Read-pool exhaustion (up to 3,346 degraded reads a minute) lined up
with every multi-second writer wait in the same window, while ordinary writes held the lock for
under 10 ms. Workers then hit their 20 s persist timeout.

Read-only query plans on that store: the routing probe went from `SCAN gateway_routing`
(1.2 s warm, 39.8 s cold for a full pass) to an index seek (3 ms). The lineage query went from
`SCAN sessions` to a covering-index search (0.24 s to 0.3 ms warm).

## Verification

Contract tests: `tests/persistence_sqlite/core/test_state_db_lock_holds.py`.

`tests/persistence_sqlite/core/test_state_db_lock_holds.py` pins both query plans, unbind's multi-scope and
refusal behavior, lineage numbering with LIKE wildcards in the base, and the search slot cap and
release. Run it with the title, telegram-retire, routing-save and search suites.

## Retirement

Retire each part when upstream ships an equivalent index-backed lookup or search admission, or
when the routing table or title lineage code is removed.
