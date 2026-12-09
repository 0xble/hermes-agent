# Terminal result caps and expiry

**Patch identity:** `terminal-result-caps`.

Each terminal turn stores one `gateway.admission.result.v1.<admission_id>` row in
`state_meta`. Before this patch the row held the whole `result.messages` array. In
December 2026 that was about 240k rows and 11 GB, with a 20 MB largest row, growing
about 170 MB a day. Admission, exact retry and recovery read `final_response`, `usage`
and `persisted_turn`, not the transcript.

## Preserve

- **Cap at write.** `hermes_state_terminal.stored_result` is the one writer path
  (`settle_session_input` and `resolve_unknown_session_input`). It shortens each message's
  `content` and `last_reasoning` to `MESSAGE_CONTENT_CAP` (32 KB, with a `...[truncated]`
  marker). If the row still exceeds `RESULT_ROW_CAP` (256 KB), tool outputs shrink to
  `TOOL_CONTENT_FLOOR` (4 KB), and only then are the oldest messages dropped, in whole
  tool-call groups (never leaving a tool result without its call) and never from a
  `_compressed` snapshot, whose first messages are the only record of the rewritten prefix.
  The API chain path (`previous_response_id`) replays this stored transcript, so the cap
  shortens payloads rather than removing calls. `compact_result` skips its own suffix trim
  whenever `_messages_are_turn_suffix` is set, and it sets that flag itself, so the cap must
  not sit behind that check.
- **Never cap the reply.** `final_response`, `usage` and `persisted_turn` are kept whole. A
  reply larger than the row cap is stored whole, because exact retry serves it byte-exactly.
- **`stored_at`.** Each new row carries its write time at the row's top level. It is
  store-internal: `gateway.session_results.admission_result` removes it, and retirement
  removes it because a tombstone ages by `retired_at`.
- **Strip, never delete.** `strip_expired_results` clears `messages`, `last_reasoning`,
  `tools` and `_turn_user_row` from a terminal row whose `stored_at` is older than
  `RETRY_HORIZON_S` (7 days), live sessions included. It keeps `final_response`, usage and
  `persisted_turn`. Deleting results is a separate decision.
- **Window and pacing.** The sweep runs only from a window-bound prune pass
  (`prune_sessions(within_deletion_window=True)`), after its session deletes, and stops as
  soon as `maintenance.deletion_window` closes. Each batch is its own transaction, sized by
  `PrunePacer` and run through `run_prune_write`, so a foreground writer wins and the prune
  budget applies. A persisted cursor (`gateway.admission.result_strip_cursor.v1`, an
  admission `seq`) means each row is read once per sweep. The walk stops at the first row
  still inside the horizon and before the oldest `started`/`unknown` admission, so a turn
  that settles late is still visited. A corrupt cursor restarts the walk.
- **Old rows.** A row without `stored_at`, or larger than `RESULT_STRIP_READ_LIMIT` (2 MB,
  measured without loading the value), is passed over unread. A new row over the write cap
  (a reply kept whole) is stripped like any other. Backfilling `stored_at` and rewriting old rows belongs to the held one-time
  migration, which also owns VACUUM. Old rows keep reading as before.

Contract tests: `tests/hermes_state/test_terminal_result_caps.py`.

Retirement: remove when upstream bounds stored turn results.

Rollback: revert the commit carrying `Fork-Patch: terminal-result-caps`. Rows already
stripped or capped stay that way and read normally, since readers never needed the
dropped fields.
