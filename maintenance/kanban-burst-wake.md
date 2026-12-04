# Kanban burst wake

Fork patch identity: `kanban-burst-wake`.
Contract tests: `tests/gateway/test_kanban_notifier_burst_wake.py`.

## Required behavior

- Kanban wakes bound for the same session in one notifier tick run 1 agent turn that names
  every card instead of 1 turn per card. If details exceed the transport's text budget, keep the
  card list and status lines. A self-post splits only when the compact list itself won't fit.
- While 2 or more cards across boards have unseen wake events for one topic and the newest is under
  `WAKE_QUIET_SECONDS` (8 s) old, the notifier leaves their claims for a later tick, never past
  `WAKE_MAX_HOLD_SECONDS` (30 s) after the oldest. A lone card wakes on the next tick as before.
- Each card keeps its own passive ping, ping checkpoint and cursor. A shared wake that fails
  rewinds or counts a failure for every card it carried, so none is lost or advanced early.
- A platform with warning notifications off keeps diagnostic notices and results in separate
  turns. The single-card wake text is unchanged.

## Why

The state.db lock storm of 2026-12-03 crashed 22 cards within seconds. Each crash and give-up woke
its owner topic with its own turn, and in one topic a person's message waited about 11 minutes
behind those turns.

## Scope and retirement

Fork-only. Upstream NousResearch/hermes-agent main still wakes once per subscription. Retire when
upstream coalesces notifier wakes per destination. Rollback is a source revert, with no schema
change.
