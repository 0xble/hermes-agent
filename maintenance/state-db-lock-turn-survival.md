# Busy state.db does not kill turns or mask persistence failures

Load this unit when changing session turn-lease refresh (`agent/turn_facade_lease.py`,
`SessionDB.refresh_session_turn_lease`, `session_turn_lease_expires_at`) or the
silent-tool-tail branch of `agent/turn_finalizer.py`, or native admission's write retry
(`_patient_write` in `gateway/session_authority.py`).

Fork patch identity: `state-db-lock-turn-survival`.

## Required behavior

- A turn-lease refresh that hits a SQLite lock is a missed tick, not a lost lease. Before
  the row's committed expiry the turn simply retries. Past it, each locked tick reads the
  row (WAL reads never wait on the writer). The turn keeps running while the row still
  names its holder, and it stops only when another holder has taken the row. The renewal
  that finally lands is holder-qualified, so a successor that claimed the row in between
  fails that renewal and stops the turn. This post-expiry tolerance is a fork change
  (`gateway-loop-statedb-guard`, 2026-10-11). Upstream #134577 stops at expiry, which
  killed about 10 resumed 9-35 minute turns at once under the restart herd.
- When the post-tool flush fails and the tool round exits `session_persistence_failed`,
  the finalizer keeps that reason and its cause (`session_persistence_failed:locked`).
  The silent-tool-tail close must not overwrite it with `pending_tool_result`.
- A native admission whose route reservation or admission write is refused by a held writer
  (`WriterMutexTimeout`, or SQLite busy past its patience) is retried, not failed. The refusal
  comes before BEGIN, and a lock at COMMIT rolls back, so nothing committed. `_patient_write`
  reruns only the write itself (same request id, same media capture) inside its worker thread,
  with capped backoff (0.5 s to 5 s) for up to `_ADMIT_LOCK_PATIENCE_S` (300 s), and starts no
  attempt once that window has passed. Post-commit callbacks (`_on_commit`, the /retry rewrite's
  `on_commit`, publication, drain scheduling) run once, outside the retry, and a lock while
  publishing the queue to viewers after the commit is logged, never reported as a refusal. The
  route's FIFO lock stays held, so a later message from the same chat cannot overtake. Before each
  rerun, drain, retirement and a later /stop or /new of the chat end the wait through their own
  refusals.
- The messaging caller (`admit_message`) waits at most `_ADMIT_CALLER_PATIENCE_S` (60 s), because
  a serial-reader adapter (IRC, Matrix, Signal and others) does not read its next frame, including
  a lifecycle command or an IRC `PING`, until it returns. Past that, the admission finishes in its
  own task: a commit registers no delivery waiter, so the drain sends the reply when the turn
  settles (`deliver_settled`), and a refusal is sent as the caller would have sent it. Internal
  inputs (wakes, restart replays) always wait for the outcome, since they decide whether to retire
  their own durable copy from it.
- The person's chat gets 1 `gateway.busy.storage_wait` notice, sent by a tracked task that never
  gates the retry. It is deleted once the reply lands, unless the caller stopped waiting, in which
  case it stays. A /retry re-send waits silently, because its event does not own the reply's notice
  cleanup. Only when the writer is still held after the whole retry window does the chat get
  `gateway.busy.storage_unsaved` (nothing was saved, send it again), once per message, never
  `gateway.notify.turn_error`. A refused admission whose media cleanup hits the same held writer
  keeps its original refusal. The storage interface reports a held writer as `StoreContention`,
  while the routing `SessionStore` still raises the raw SQLite lock error, and both are retried.
  Contract test: `tests/gateway/test_native_admission_writer_lock.py`.
- A lease release refused by a busy state.db is retried on the shared scheduler until the
  holder-qualified DELETE lands or the row no longer names this holder. A still-matching row is
  retried regardless of its expiry: expiry only makes the row reclaimable, and a late flush renews
  it for another TTL, so stopping on a stale expiry read would strand the next turn. Only a
  non-lock error logs `Failed to release session turn lease`.
- The gateway finalizer releases the running-agent state and the transcript lease token even if
  wait-spool retirement is cancelled, and before it awaits durable active-turn marker cleanup.
  The marker clear keeps its compare-and-swap token.
- Every wait behind another turn lease logs a start line and an end line with the waited seconds
  and outcome (`acquired`, `aborted`, `timed_out`, `error`). SQLite takes the holder identity (pid,
  turn, platform) from the claim itself, not a second read that could wait on the writer mutex.
  The storage interface's claim (`coordination.try_acquire_turn_lease`) returns only a boolean, so
  its wait log says `unknown`. The user-facing notice says the
  previous turn is finishing, since the holder is usually this process's own prior turn.

## 2026-12-03 dropped messages (#6594)

At 8:48 AM, 9:25 AM and 12:55 PM PT, Telegram messages hit the in-process writer mutex past its
20 s patience during state.db lock storms. `_process_message_background` logged
`Error handling message: database is locked (in-process state.db writer mutex exceeded write
patience)` and sent "Sorry, I encountered an error." The message was never run or retried.
Upstream main (`823f78ec86f`) has the same unretried `tracked_write` admission, so this is a
fork patch. Retire it when upstream retries a lock-refused native admission, or when writes no
longer wait on an in-process mutex past the ingress's tolerance. Roll back by reverting the
commit carrying `Fork-Patch: state-db-lock-turn-survival; retry lock-refused native admission`.

## 2026-10-09 incident

Cron `d8ddc06f5259` (brief-lpg-priorities) failed at 07:04 PDT with "No reply: the turn
stopped while a tool result was still pending". A bulk delete of 1,906 sessions on the
38 GB `state.db` held the write lock for 20-80 s per transaction. At 07:04:31 the lease
refresher hit `database is locked` and hard-interrupted the turn, as it did about 15
other live sessions. At 07:04:49 the post-tool flush failed with the same lock, and the
finalizer replaced `session_persistence_failed` with `pending_tool_result`.

## Patch

This unit is an exact upstream backport. Commits were cherry-picked with `-x` and
applied without conflicts on fork `main` `d2fa237e7078`.

- **A.** [NousResearch/hermes-agent#134577](https://github.com/NousResearch/hermes-agent/pull/134577),
  merged upstream 2026-10-07 as `c538ec5f402e`. Commits `9ba015eafa5c`, `96e2fef9a745`,
  `064baef6471f`, `2d89e0fd781e`. Source surfaces: `agent/turn_facade_lease.py` and
  `persistence/sqlite/conversation/_store/compression.py`. Proof surface: `tests/agent/test_turn_facade_lease.py`
  (`test_refresh_tick_sqlite_lock_keeps_the_turn`,
  `test_lock_tolerance_never_outlives_the_committed_row_expiry`).
- **B.** [NousResearch/hermes-agent#132559](https://github.com/NousResearch/hermes-agent/pull/132559),
  open upstream (author shanelic). Commits `cd2444653bde`, `857365582a8d`. Source
  surface: one guard in `agent/turn_finalizer.py`. Proof surface:
  `tests/agent/test_turn_finalizer_interrupt_alternation.py`
  (`test_tool_tail_preserves_incremental_persistence_failure`).

All three regressions fail on the fork base and pass with the backport.

**Retire A** when fork sync PR #396 (`candidate/fork-sync-v0.21.6-20261008`) or a later
sync lands, because it already contains #134577. Because these are the same upstream
commits, the sync should merge cleanly. **Retire B** when upstream merges #132559 and a
fork sync includes it. If upstream changes B before merging, take upstream's version.

**Rollback:** revert the six backport commits. Each touches only the files above.

- **C.** Fork change (2026-12-03, state.db writer-starvation incident). Live logs showed
  `Failed to release session turn lease` from `WriterMutexTimeout`, then 92 s+ "still waiting"
  notices on the next turn. Release retry and wait logging live in
  `agent/turn_facade_lease.py`. SQLite captures the holder in the existing lease claim.
  The finalizer reorder in `gateway/run_inbound.py` ports open upstream
  [NousResearch/hermes-agent#130341](https://github.com/NousResearch/hermes-agent/pull/130341)
  with its cancellation test. Proof surfaces: `tests/agent/test_turn_facade_lease.py`
  (`test_release_refused_by_a_busy_db_retries_until_the_row_is_gone`,
  `test_lease_wait_is_logged_with_holder_and_outcome`) and `tests/gateway/test_turn_lease.py`
  (`test_cleanup_cancellation_releases_turn_ownership`). **Retire** the marker-cleanup change
  when upstream merges #130341 and a fork sync includes it. Offer the release retry upstream.

Contract tests: `tests/agent/test_turn_facade_lease.py`, `tests/agent/test_turn_finalizer_interrupt_alternation.py`,
  `tests/gateway/test_native_admission_writer_lock.py`.
