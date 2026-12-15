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
  tool arguments are replaced by a marker, keeping the call's id and name. Compressed history
  references the admitted upload, whatever its size, instead of repeating it. That row is the
  validated `current_turn_user_idx`, else the newest user row carrying the admitted image
  parts, because execution decorates the admitted text with attachment hints. The index itself
  is not stored, since capping can split or shed rows. A closing assistant message matching the
  final reply, or the model text that gateway MEDIA tags decorate, is never shortened. When
  needed, the writer reduces tool output to 4 KiB, drops the decorated user-row copy, then sheds
  older rows. Chained Responses can see a shorter transcript.
- The terminal Responses output is rebuilt from this row, so this turn's calls, results and
  reasoning are never removed under pressure. They become skeletons (id, call_id, name, an
  omitted-payload marker, a short reasoning stub), and the output keeps every item ID and index
  the stream announced. Only when the skeletons alone overrun the row does the answer and its
  recovery fields win. For compressed turns the leading user/system run and every compaction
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
- The pass must be admitted by `maintenance.deletion_window` and by the fixed
  `RESULT_STRIP_WINDOW` (00:00-01:15 America/Los_Angeles, set by Brian on 2026-12-08), both
  rechecked as each batch acquires the writer, including retries after writer contention.
  The default `deletion_window` (02:00-05:00 local) never overlaps it on a Pacific-time host,
  so expiry never drains there. Activation requires a profile whose window overlaps, such as
  `maintenance.deletion_window: 00:00-01:15`. `PrunePacer` and
  `run_prune_write` bound the batch size and yield to foreground writers.

## Reference envelopes in two steps

Every retained release decodes `reply_ref`. A release rolled back by pointer cannot decode
`api_ref` (promoted answer), `cron_ref` and `document_ref` (cron delivery and archive body) or
`model_len` (MEDIA-tagged reply), so:

1. **Decoder.** `load_result` decodes all of them. `REFERENCE_WRITES = False` keeps every
   writer on the base-readable form.
2. **Encoder.** Flip `REFERENCE_WRITES` once every retained release has `model_len` in
   `load_result` in its `hermes_state_terminal.py`. Before rolling back past one without it,
   check the same way.

Retirement of a row without `stored_at` (written before this patch) keeps the legacy encoding.

Contract tests: `tests/hermes_state/test_terminal_result_caps.py`.

Retirement: remove when upstream bounds stored turn results.

Rollback: before step 2, a pointer rollback is safe for stored results. The admitted media
anchor needs this release's Responses input restoration, and older readers replay its placeholder
text instead of the image. After step 2, flip `REFERENCE_WRITES` back and keep the decoder while
any referenced row exists. Pending expiry keys stop draining on rollback. Stripped transcript
data cannot be recovered by rollback.