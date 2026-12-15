# Kanban timed wait

Fork patch identity: `kanban-timed-wait`.
Contract tests: `tests/hermes_cli/test_kanban_db_schedule.py`, `tests/tools/test_kanban_tools.py`, `tests/hermes_cli/test_kanban_cli.py`, `tests/hermes_cli/test_kanban_block_kinds.py`, `tests/gateway/test_kanban_notifier.py`.

## Required behavior

- `kanban_schedule` and `hermes kanban schedule` accept an `until` ISO8601 wake time (a
  `SCHEDULED_UNTIL=<ISO8601>` marker in the reason also works, and `until` wins). The deadline is
  stored on the task, so it survives a restart, and the dispatcher tick wakes a due park to
  `ready` (or `todo` when a parent is still open) with an `unblocked` event. A park never wakes
  early. A parked ticket shows as `scheduled`, not as waiting on a person.
- A `goal_mode` ticket may park only with a future `until`. An open-ended park, a marker-only
  deadline and a deadline already past stay refused. The same card re-runs at the deadline and can
  finish only through `kanban_complete`, so the completion judge still applies. `kanban_block` kinds
  for goal tickets are unchanged.
- A park without a deadline keeps today's behavior: only an explicit unblock wakes it.
- `kanban_block(kind="dependency")` with no open parent (a worker waiting on its own PR, CI,
  review or merge queue) parks `scheduled` with a timed wake, not `needs_input`. The first wait is
  30 min, doubling per consecutive re-block to a 2 h cap. A chain continues only while the card
  re-blocks within 4 h of the last wake, and after 24 h of continuous waiting the card goes to
  `triage` as `needs_input`. The tool reply states the wake time. A goal-mode card re-runs at the
  wake and still finishes only through `kanban_complete`, so the judge applies. A dependency block
  with an open parent, and every other kind, are unchanged.
- `kanban_schedule` takes an optional `result`: a verified, user-facing result that is usable
  while review, CI or merge is still pending. It rides the `scheduled` event and the notifier
  delivers it to the card's subscribers, waking the owning topic once with wording that says the
  card is not done. Delivery is tracked per subscription (`last_result_event_id`), so a topic that
  subscribes later still receives it, and a park without `result`, or repeating the result that
  topic already has (whitespace-insensitive), stays silent. The park `reason` is continuation
  context and is never delivered. When the card later completes or enters review, a handoff that
  repeats the delivered result drops its passive preview and the wake tells the owner it was
  already sent. A result park and a later handoff claimed in one tick report the handoff status
  and still carry the unsent result. A plain park still counts as the card's newest status, so a
  card that left review and parked again is never reported as in review. Each status ping that
  actually went out is checkpointed (`last_shown_event_id`), so a refused wake retries without
  re-pinging what that ping showed, and an unrelated ping never counts as showing it.

## Scope and retirement

Applies the contents of NousResearch/hermes-agent#137650 (kernel timer for the `scheduled` column)
and relaxes the goal-mode refusal from #38696 for timed parks. Retire the first bullet when
upstream ships #137650 and the second when upstream allows timed goal parks. Retire the
parentless-dependency bullet when upstream parks a parentless `dependency` block on a timer.
Retire the `result` bullet when upstream delivers a pending-review result to the origin with the
same once-only, reason-free contract; NousResearch/hermes-agent#156666 notifies on every
`scheduled` event with its raw reason, so it does not cover this.
Rollback is a source revert. The nullable `scheduled_until` column stays harmless if reverted.
