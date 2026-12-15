# Terminal result caps and expiry

**Patch identity:** `terminal-result-caps`.

Each terminal turn stores one `gateway.admission.result.v1.<admission_id>` row in
`state_meta`. Before this patch the row held the whole `result.messages` array. In
December 2026 that was about 240k rows and 11 GB, with a 20 MB largest row, growing
about 170 MB a day. Admission, exact retry and recovery read `final_response`, `usage`
and `persisted_turn`, not the transcript.

## Preserve

- Both settlement writers call `write_result` on the settlement transaction. The stored copy
  budgets 32 KiB per replay message and targets 256 KiB for the serialized row. Oversized
  tool arguments cost the whole call group. Compressed history can reference the admitted
  upload instead of repeating it. A promoted answer, cron delivery and the matching archive
  body reference the final reply, preserving the archive’s newline convention. A closing
  assistant message matching the final reply references the exact reply instead of repeating it,
  and is never shortened. When needed, the writer reduces tool output to 4 KiB, drops the
  decorated user-row copy, then drops older tool-call groups together. Chained Responses can see
  a shorter transcript. For compressed turns the leading user/system run and every compaction
  summary row (wherever the compressor placed it, with its call group) are retained, in bounded
  text form if necessary.
- When replay cannot fit, shed optional reasoning and transcript data. Recovery fields stay
  whole, including `final_response`, `cron_result`, `cron_job_flags` and `interrupt_message`,
  which cron delivery, detached recovery and owner-stop matching read.
- The writer records `stored_at` and inserts a small, time-ordered expiry key in `state_meta`.
  The existing primary-key index finds due entries. A late or abandoned admission cannot stall
  other sessions, and legacy results have no expiry entry to find or rewrite. No backfill runs.
- After the 7-day retry horizon, the nightly prune strips the transcript, reasoning and decorated
  user row, but retains the result and its recovery fields. Removing the temporary expiry entry
  in the same transaction makes interruption safe. Retired results keep their own tombstone clock.
- The pass must be admitted by `maintenance.deletion_window`, rechecked as each batch acquires
  the writer, including retries after writer contention. `PrunePacer` and
  `run_prune_write` bound the batch size and yield to foreground writers.

Contract tests: `tests/hermes_state/test_terminal_result_caps.py`.

Retirement: remove when upstream bounds stored turn results.

Rollback: disable the capped writers and expiry pass together. Keep `load_result`,
`encode_result`, their retirement callers and Responses input restoration. Older readers
cannot resolve promoted replies, cron references or the admitted media anchor. Pending
expiry keys stop draining. Stripped transcript data cannot be recovered by rollback.
