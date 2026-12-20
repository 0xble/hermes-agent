# Fork reconciliation for v1.0.7

This record covers the first merge of [v1.0.7](https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.7) into [the fork base](https://github.com/0xble/hermes-agent/tree/0ee025766816150871647786eedd0911c7c60740).
For each path, compare the added lines in `git diff --no-renames -U0`
from v1.0.6 to that base with the added lines from v1.0.7 to the merge.
Match exact text within the same path, consuming each occurrence once in
source order. The ranges below identify every unmatched occurrence by
**line in the fork base**, including blank lines. The dispositions cover
the behavior represented by the old text. Later changes on fork main are
separate parents.

## Upstream equivalents in code and tests

Dropped local lint exceptions, alternate wrapping and obsolete comments. For formatting and lint-only changes the Python syntax trees including type comments match. In `message_agent_tool` the release replaces the earlier import with a Bot Chat membership check. The queued-controls return statement gained a final newline. The checker compares the code on each line independently of comments.

- `agent/conversation_compression_image_shrink.py` 343, 409, 440, 454
- `agent/conversation_compression_store.py` 152
- `bots/delivery_status.py` 95, 156
- `bots/desktop/placement.py` 52
- `bots/desktop/sandbox_host.py` 60
- `bots/dm_delivery.py` 807
- `bots/live_delivery.py` 34, 50
- `gateway/session_queued_controls.py` 274
- `hermes_cli/left_core_migration/migrate.py` 314
- `hermes_cli/web_routers/oauth.py` 395
- `terminal_backends/local_secret_handoff.py` 39–40
- `terminal_backends/modal.py` 172
- `tests/gateway/test_retry_replacement.py` 126
- `tests/hermes_cli/test_default_plugins_ensure.py` 399–400
- `tests/hermes_cli/test_gpt6_tiers_registration.py` 13, 26, 33, 97–100
- `tests/persistence_sqlite/conversation/test_resume_summary_carrier_once.py` 50–51
- `tests/terminal_backends/test_local_shell_init.py` 102–103
- `tests/tools/test_terminal_foreground_timeout_cap.py` 143
- `tools/connectors/mcp.py` 106
- `tools/image_source.py` 320
- `tools/mcp/elicitation.py` 707–708
- `tools/mcp/policy.py` 253
- `tools/message_agent_tool.py` 223
- `tools/project_tools.py` 89, 117
- `tools/tool_backend_helpers.py` 68
- `tui_gateway/methods_browser.py` 127

## Build and release checks

Use the upstream workflow fixtures in place of older copies. Keep publishing disabled in the fork. Docker checks moved to the cache-scope tests. The released WhatsApp lock includes the prior backport. Keep the separate Hindsight filelock constraint and use the released version for other environments.

- `.github/workflows/README.md` 851
- `scripts/whatsapp-bridge/package-lock.json` 1871–1873
- `tests/ci/test_gha_expr.py` 6, 8
- `tests/fixtures/upstream_release_workflows/README.md` 1, 3
- `tests/fixtures/upstream_release_workflows/docker-preview.yml` 140, 179, 511
- `tests/fixtures/upstream_release_workflows/docker.yml` 228–231, 237–240
- `tests/fixtures/upstream_release_workflows/install-e2e.yml` 531, 601, 610, 698–699
- `tests/fixtures/upstream_release_workflows/js-tests.yml` 82, 84, 95–98
- `uv.lock` 3812, 8956

## Moved retry handling

The upstream interrupt module owns cancellation and backoff. Move primary-probe settlement, preemption stamps and test patches there. Use the shared missing-model matcher for both classification and delivery. Bot Chat ownership replaces the title lookup.

- `agent/attended_reset_wait.py` 248
- `agent/completion_notices/rendering.py` 149, 158, 169
- `agent/conversation_loop.py` 733–734
- `agent/error_classifier.py` 19
- `agent/error_classifier_rules.py` 25, 123–130, 171–172, 174, 183–184, 302
- `agent/turn_api_error.py` 249–251, 256, 524–525
- `agent/turn_recovery.py` 1338–1341, 1346–1347
- `tests/agent/test_attended_reset_wait.py` 102
- `tests/agent/test_error_class_retry_waits.py` 223
- `tests/agent/test_noninteractive_fallback_retry.py` 207
- `tests/agent/test_provider_outage_turn_bound.py` 128, 331
- `tests/agent/test_quota_wall_past_retry_cap.py` 90
- `tests/agent/test_retry_wait_cap.py` 55
- `tests/agent/test_system_machine_preemption.py` 9

## Desktop queue

The release distinguishes a queued submission from a rejected submission. Carry that result through slash commands and preserve model selections across retries. Refuse incompatible attachments before dispatch.

- `apps/desktop/src/app/session/hooks/use-prompt-actions/index.ts` 798–800, 804
- `apps/desktop/src/app/session/hooks/use-prompt-actions/queue-if-busy.ts` 56
- `apps/desktop/src/app/session/hooks/use-prompt-actions/slash-session-commands.ts` 279, 351–355, 357, 380, 403, 413, 420, 440
- `apps/desktop/src/app/session/hooks/use-prompt-actions/slash.ts` 454, 1517, 1602
- `apps/desktop/src/app/session/hooks/use-prompt-actions/utils.ts` 935

## Goal controls

The released owed-result check replaces inferred delegation waits. Keep explicit waits and their acknowledgements. Validate the current goal instance, round, stop state and latest dispatch at admission, execution and shutdown. The old tests for repeated queued rows and elapsed-time guesses now exercise coalescing, user priority and recovery.

- `gateway/run_busy.py` 1404–1407, 1409–1413, 1535, 1622
- `gateway/run_goals.py` 590, 715, 741, 743, 773, 777, 797, 803, 815, 841, 1047, 1629, 1632, 1636, 1880
- `gateway/run_inbound.py` 985, 2284
- `gateway/session_automation.py` 888–889, 1237, 1247
- `gateway/session_route_wake.py` 14, 50
- `gateway/session_viewer_automation.py` 103
- `gateway/shutdown_goal_wakes.py` 64, 77, 84, 236
- `hermes_cli/cli_loops_mixin.py` 816, 1056, 1064
- `hermes_cli/goals/judge.py` 14, 106–112, 115–118, 129, 143–144, 429–435, 871–872, 904, 908–909
- `hermes_cli/goals/manager.py` 1307–1308, 1498–1504, 1506–1507, 1509–1516, 1733, 1826, 1889, 1893–1900, 1903, 1906, 1933
- `hermes_cli/goals/state.py` 231
- `hermes_cli/session_controls.py` 856
- `tests/gateway/test_goal_continuation_identity.py` 92, 702, 1293
- `tests/gateway/test_goal_continuation_notice_dedupe.py` 198, 201
- `tests/gateway/test_telegram_goal_human_priority.py` 271–273, 277–281, 286, 291–292
- `tests/hermes_cli/test_goal_external_wait_backoff.py` 132–133, 137, 140, 143–145, 149–150, 152–156, 159, 163–167, 169–173, 175–177, 221, 223, 230, 264, 268–269, 275, 277, 279–280, 283–285
- `tests/hermes_cli/test_goal_external_wait_backoff_real_path.py` 294, 297, 301–303, 305–306, 721, 724, 741, 744–747, 751–754, 763–764, 770–771, 779, 783
- `tests/hermes_cli/test_goal_notice_surfaces.py` 69, 78
- `tui_gateway/prompt_turn.py` 487

## Gateway and worker claims

Use the released batch claim with the existing priority and hold checks. Move validation into batch preflight. Handle media, idle retirement, user input and settlement per admission. The terminal reply controls silence. Forward the survivor notification callback through the new dispatcher. The scheduler reads managed defaults while preserving explicit opt-in.

- `cron/scheduler.py` 1721–1722
- `gateway/run_turn/__init__.py` 169–173, 181, 184–185, 187
- `gateway/run_turn/run_turn_execution.py` 705
- `gateway/run_turn_persistence.py` 170
- `gateway/session_authority.py` 79–80, 714, 719, 1605, 1608, 1612, 1637, 1641–1643, 1645, 1647–1648, 1670, 1721
- `gateway/session_authority_drain.py` 384–385
- `gateway/session_busy_controls.py` 220, 238
- `gateway/session_ingress.py` 831–832
- `gateway/session_managed_worker.py` 983
- `gateway/session_settlement_recovery.py` 523
- `persistence/authority/admissions.py` 300, 304
- `persistence/sqlite/authority/_admission_store.py` 174, 181–182, 188, 203–204
- `persistence/sqlite/authority/admissions.py` 92, 96
- `persistence/workers/executions.py` 181
- `tests/contracts/_reference/authority/admissions_writes.py` 27–28
- `tests/tui_gateway/test_tui_gateway_queue_on_busy.py` 633, 639
- `tui_gateway/session_notifications.py` 938, 956

## Compaction and display

Apply upstream text and identity handling to the existing paged insert and fold paths. Restore whitespace only at bind time. Suppress historical copies when showing a filtered legacy transcript.

- `persistence/sqlite/conversation/_store/compression.py` 446–447
- `persistence/sqlite/conversation/_store/message_insert.py` 54, 86
- `persistence/sqlite/conversation/_store/messages.py` 643, 866, 896, 1033, 1064, 1369, 1392

## Startup and shutdown

The command registry owns the observations parser. Read versions by reachable release ancestry. Keep client leases finite and avoid a duplicate restart helper. Use verified socket retirement for explicit CUA stops and retain the macOS parent-death watcher.

- `gateway/run_shutdown.py` 1861–1862
- `hermes_cli/main.py` 321, 3152
- `hermes_cli/version_info.py` 141, 245–246, 275, 291–292, 294–296, 298, 301, 393–394
- `tools/computer_use/cua_backend_daemon.py` 222, 247–250, 252–254, 256–257, 265, 268

## Retired instructions

Replace obsolete restart, review and goal instructions with the current contracts. The former goal analysis remains linked in the maintenance record.

- `MAINTENANCE.md` 9–10, 16–18, 126, 793, 797–806
- `maintenance/cua-driver-lifetime.md` 11, 13, 23–24, 26
- `maintenance/goal-external-wait-backoff.md` 11–17, 19–22, 24, 26–32, 34–39, 41–46, 48–61, 63, 65–437, 439, 444–445
- `maintenance/runtime-ownership.md` 14, 100–103
