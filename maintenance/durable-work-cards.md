# Durable work routes to Kanban cards

Fork patch identity: `durable-work-cards`.

Background delegates can disappear with the gateway. Keep the tool descriptions consistent
with How Work Flows: a slow command does not by itself need a new owner. A queued ticket
provides independent recovery but may wait for capacity.

## Required behavior

- Both descriptions keep bounded changes and their verification with the current owner.
  A slow check can run as a background process without handing off the outcome.
- Any session can use `kanban_create` for an independent owner and durable recovery. Check
  for an existing card first. For new work, use `goal_mode=true` and a stable `card:<key>`.
  Reuse the key on retries to get the same non-archived card.
  Keep disposable parallel work with delegates and scheduled jobs with `cronjob`.
- The `kanban_create` description also asks for `Done when:` and `Proof:` lines in the body, which
  the card's claim requires. The CLI and scripts bypass tool hooks, so `kanban_task_pre_create`
  lets the kanban-policy and projects plugins veto invalid bodies at both inserts, including triage
  fan-out. Keep the policy in the plugins. Retire this extension when upstream provides an
  equivalent pre-insert veto. Verify with `tests/hermes_cli/test_kanban_lifecycle_hooks.py`.
- Children cannot create, edit or close Kanban cards or send a relay that needs a card ID, so the
  `delegate_task` description says the parent does those itself. A goal or context that tells a
  child to create a card (`kanban create`, `kanban_create`, "create a Kanban card") adds a
  `warning` to the dispatch result and still dispatches.
- Guidance changes must reach running sessions. `tool_pin_version()` keys each session's tools[] pin
  by the running commit from `hermes_cli.version_info`, so the first turn after a deploy of new code
  takes current tool definitions once. It previously read the frozen `hermes_cli.build_info` shim,
  which has no identity, so every deploy of one release reused old pinned descriptions forever.

## Source surfaces

`tools/delegate_task_tool.py` (`_build_top_level_description`), `tools/delegate_tool_tasks.py` (`kanban_create_warning`), `tools/kanban_tools_schemas.py`
(`KANBAN_CREATE_SCHEMA`), `agent/tool_snapshot.py` (`tool_pin_version`), and the stock tool snapshots in `tests/fixtures/prompt_surface/tools/`.

## Retirement

Retire when upstream's delegate guidance names Kanban cards for durable work, or when the fork
stops using Kanban cards for durable work.

Contract tests: `tests/tools/test_durable_work_cards.py`, `tests/tools/test_delegate_kanban_create_warning.py`.
