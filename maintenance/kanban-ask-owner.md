# Kanban ask owner

Fork patch identity: `kanban-ask-owner`.
Contract tests: `tests/gateway/test_kanban_ask_owner.py`.

## Required behavior

- Each ticket has 1 asker: the oldest `kanban_notify_subs` row whose delivery mode wakes an agent
  (`kanban_db_notify.ask_owner_key`). That is the creating topic, since it subscribes at creation.
  No table or column records it, so when the asker unsubscribes the next-oldest row becomes asker.
- Only the asker's wake carries the text that tells the topic to say what is blocked
  (`gateway.kanban.wake.quiet_guidance`). Every other subscriber's wake carries
  `gateway.kanban.wake.not_asker_guidance`: another topic owns any question to the user, so reply
  `NO_REPLY` to blocked, needs-input, triage, failure and retraction events, and post a result only
  if this topic was waiting on the completion.
- Non-askers keep receiving every event and cursor, and a completion reaches every subscriber.
- The wake wording lives in `locales/*.yaml`. The Hermes workflow in `0xble/agents`
  (`sources/skills/hermes/targets/hermes/references/workflow.md.tmpl`, "The topic hears 2 things")
  states the rule and points here.

- Inheritance (`_inherit_notify_subs`) copies each source row's `created_at`, and the creating topic's
  own subscription is moved ahead of inherited rows (`claim_ask_owner`), so a child's asker is its
  creating topic, not the smallest key.
- Known limit: ownership counts every waking row, including one whose adapter is down. Such a ticket
  has no live asker until that row is removed.

## Why

On 2026-12-11 a blocked ticket with 7 subscribed topics was asked about by 5 of them within 40
seconds, and 6 later posted corrections. The same happened on 2026-12-10 with 4 topics.

## Scope and retirement

Fork-only. Upstream wakes every subscriber alike. Retire when upstream names a single asker per
card. Rollback is a source revert, with no schema change.
