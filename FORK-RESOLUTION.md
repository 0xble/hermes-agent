# Fork reconciliation for v1.0.8

This record covers the merge of [v1.0.8](https://github.com/NousResearch/hermes-agent/tree/a6a705983d77be85fa50121eb5f7768f4f6c321d)
into the [fork base](https://github.com/0xble/hermes-agent/tree/cefa66417be33d28f669f10babe154ae793d97d9).
The [previous reconciliation](https://github.com/0xble/hermes-agent/blob/cefa66417be33d28f669f10babe154ae793d97d9/FORK-RESOLUTION.md)
remains with that base.

For each path, compare added lines in `git diff --no-renames -U0` from v1.0.7 to the fork
base with added lines from v1.0.8 to the integration. Include follow-up commits.
Match exact text in the same path,
consuming each occurrence once in source order. The ranges identify unmatched lines
in the fork base, including blank lines. This record replaces its predecessor and
excludes itself. The explanations describe what happened to the behavior behind
those lines. A moved helper, a changed test fixture and a retired path all appear
in the comparison.

## Release, packaging and CI

Use the published tag and its dependency versions, keeping the fork's document extras and
platform markers. Preserve the Hindsight dependency constraint. The desktop release and
language pack workflows stay in test fixtures. The fork does not publish those artifacts.
Carry the source checks, package and launcher adaptations forward. Exclude the generated CI
interpreter from source walks. Keep explicit path checks intact. Cache both metadata and parse
results for immutable bundled manifests in the plugin identity test. Read every generated user
tree afresh. Copy the split test runner package into the CI scratch checkouts and the shell
runner's cache fixture. Model the config destination and use a marked scratch home for the
macOS removal test. Refresh the reflection inventory for the upstream module moves and keep
the test guard isolated from real profiles.

- `MAINTENANCE.md` 9–12, 176, 623–624
- `hermes_cli/inventory.py` 160
- `hermes_cli/runtime_state.py` 17
- `hermes_cli/update_cmd_windows.py` 899, 957–960
- `pm/packages.py` 875
- `pyproject.toml` 242–243, 251
- `scripts/boundary_lint_baseline.json` 709, 721, 723, 728
- `scripts/ci/tests/test_python_scratch.py` 106–110, 145–149
- `tests/_fixtures/live_system_guard.py` 942
- `tests/fixtures/upstream_release_workflows/README.md` 1, 3
- `tests/fixtures/upstream_release_workflows/desktop-release-linux.yml` 160, 176
- `tests/hermes_cli/serve_handler_ledger.json` 10
- `tests/hermes_cli/test_gateway_migrate_backends_host_writes.py` 518
- `tests/hermes_cli/test_immutable_releases.py` 1580
- `tests/hermes_cli/test_plugin_identity_property.py` 201–202, 204–206, 208
- `tests/hermes_cli/test_update_client_owned_fleet.py` 116, 118, 120, 123–125, 141
- `tests/scripts/test_run_tests_shell.py` 23
- `uv.lock` 72, 77, 79, 328, 330, 453, 459, 461, 690, 692, 694, 699, 701, 703–729, 999, 1007, 1009–1013, 1054, 1066, 1068, 1404, 1412, 1414, 2036, 2050, 2052, 2216, 2221, 2223, 2228, 2233, 2239, 2241, 2340–2341, 2347, 2349, 2733–2735, 2789–2790, 3403, 3424, 3442, 3560, 3642, 3648, 3650, 3811–3812, 4142, 4147, 4149, 4367, 4383, 4385, 4434, 4440, 4452, 4454, 4484, 4491, 4507, 4509–4515, 5048, 5054–5101, 5124, 5127–5130, 5437, 5439, 5441, 5902, 5909, 5911, 5947, 5956, 5958, 5963, 5972, 5974, 6410, 6412, 6414, 6552, 6554, 8100, 8109, 8111–8140, 8292, 8298, 8300, 8510, 8512, 8514, 8955–8956, 9200, 9202, 9204, 9236, 9238, 9240–9281, 10061, 10065, 10127

## Model routing, request context and retries

Keep the fork's selected routes, provider cooldowns, preemption and bounded recovery across
the release's request and error handling. Check recovery against the suspend-aware clock and
isolate manual accounts from host discovery. Bind auxiliary requests and token counts to the
turn. Preserve the alias migration at step 58. At step 59, preserve chained voice for existing
profiles before removing the deprecated voice default. Explicit voice selections survive.

- `agent/auxiliary_client.py` 3675, 3678, 3685, 7498, 7500–7502
- `agent/auxiliary_wire.py` 22
- `agent/chat_completion_helpers.py` 2463, 2483, 2487, 2539
- `agent/conversation_loop.py` 1917
- `agent/delegation_provider.py` 53
- `agent/error_classifier.py` 20, 1386
- `agent/error_classifier_rules.py` 6, 199, 251–262, 293–294
- `agent/interrupt_control.py` 464
- `agent/retry_utils.py` 7
- `agent/turn_finalizer.py` 466, 474
- `agent/turn_interrupt_exit.py` 49
- `agent/turn_preflight.py` 155
- `agent/turn_recovery_autorecover.py` 32, 139, 142, 174, 179, 188
- `agent/turn_usage.py` 241–245, 340
- `hermes_cli/config_migrations.py` 1272
- `hermes_cli/model_switch_providers.py` 518, 993–994, 1081, 1386–1387
- `tests/agent/test_chat_sdk_transform_bypass.py` 140
- `tests/agent/test_turn_finalizer_interrupt_alternation.py` 37, 261–262, 264–279, 281–286, 309–310, 319

## Transcript storage and compaction

Use upstream identities for carried and concurrently appended rows. Reject stale replacements,
keep original timestamps and preserve archived history. Fold display rows incrementally with
the same slot rules as a full pass. Distinct message IDs keep distinct slots even when text
and timestamps match. Keep the bounded reader pool, WAL checks, pruning and indexed lookups.
Move WAL file checks beside the other holder file helpers. Test edited and historical
duplicate rows separately. Save prepared summaries through the bounded session writer. Reject
them in archive and prune patches. Inject stale-index read failures into the actual fallback
query during interrupted deletion tests.

- `agent/conversation_compression.py` 1247, 3473
- `agent/conversation_compression_archive.py` 97, 99–106, 108, 138
- `agent/memory_manager.py` 30–31
- `agent/memory_provider.py` 16
- `agent/message_metadata.py` 49–50, 56
- `agent/prepared_compaction.py` 65, 94
- `persistence/sqlite/_holder.py` 33, 75, 733–735, 1743–1744, 1747–1755
- `persistence/sqlite/conversation/_store/compression.py` 14–15, 389, 460–462
- `persistence/sqlite/conversation/_store/coverage.py` 211–215, 275
- `persistence/sqlite/conversation/_store/display_fold.py` 37, 216–224, 280–281, 297, 369, 381–385, 408, 417, 428, 430, 439, 441–444, 446–448, 493, 528
- `persistence/sqlite/conversation/_store/identity.py` 11, 19
- `persistence/sqlite/conversation/_store/message_insert.py` 20
- `persistence/sqlite/conversation/_store/messages.py` 13, 41, 618, 867, 875, 879, 885, 888, 896, 899–900, 933, 988, 1036, 1046, 1066, 1069–1070, 1373, 1395–1396, 1770–1771, 1776
- `persistence/sqlite/conversation/_store/search.py` 246–247
- `persistence/sqlite/gateway/hosted_rooms.py` 35, 906
- `persistence/sqlite/housekeeping/state_meta.py` 95
- `tests/contracts/conversation/test_compaction_carried_tail_contract.py` 126–128
- `tests/persistence_sqlite/conversation/test_compaction_carried_tail.py` 129–131
- `tests/persistence_sqlite/conversation_store/test_compaction_carried_tail_not_cloned.py` 219–220, 225–227, 292
- `tests/persistence_sqlite/core/test_display_fold_incremental.py` 13, 111, 145
- `tests/persistence_sqlite/core/test_session_delete_batches.py` 288–290
- `tests/test_state_meta_prefix_index.py` 8, 10–19, 21–25, 27–28, 32

## Managed workers and durable writes

Adopt the upstream reservation, handoff and replay paths and the split detach package. Keep
macOS peer checks, process birth checks, bounded reattachment and a durable Stop tied to the
reservation. A handed-off owner refuses further controls. Keep reading the original pipe after
the finish acknowledgement until the result is durable or a successor takes over. Verify a
child inherits the Stop reader using a real parent store. Keep the test worker’s private
socket directory through reattachment to the next daemon. Use the release's 64 MiB receipt
limit and a bounded journal and transport. Drop the staged writer and the 1,000-row refusal.
Keep the consumer for older staged receipts. Optional archive refusal must leave mandatory
writes usable. See [worker handoff](maintenance/managed-worker-restart-survival.md) and
[outbox capacity](maintenance/worker-outbox-capacity.md).

- `agent/managed_worker.py` 150, 269, 279–281, 311–312, 314–316, 318–326, 328–332, 334, 336–337, 342–351, 353–359, 362, 366–373, 445, 539–542, 570, 633, 649–655, 682, 692–693, 739–741, 751–753
- `agent/managed_worker_detach.py` 1–254
- `agent/runtime_session_child.py` 65–68
- `agent/runtime_session_compression.py` 38–45, 48–50, 53–65, 74, 77, 80–99, 101–147, 229–234, 241–242, 251, 255, 260, 278, 284, 289, 292–293
- `agent/runtime_session_journal.py` 14–16, 51, 55
- `agent/runtime_session_store.py` 90, 158–159, 241, 291, 334, 337–342, 345–350, 355–356, 363, 368, 561, 568, 570–571, 579, 584, 595, 597–599, 613–614
- `gateway/session_detached_workers.py` 1, 3–7, 9–72, 74–142, 144–215, 219, 224–225, 227–402
- `gateway/session_managed_worker.py` 9, 37, 51–53, 83–90, 109, 111, 143, 218, 244–249, 328, 374–400, 402–413, 451–474, 510–513, 735–736, 753–766, 777, 807, 809–812, 867–870, 885, 901–903, 908, 912–913, 916–918, 920, 922–924, 927–961, 963–972, 977–1011, 1015, 1018–1022, 1024, 1026–1029, 1034–1036, 1039–1051
- `gateway/session_runtime_workers.py` 190, 382
- `gateway/session_worker.py` 112
- `gateway/session_worker_reservation.py` 63–64, 75–77, 84
- `maintenance/managed-worker-restart-survival.md` 6, 10–15, 19, 21, 23
- `maintenance/worker-outbox-capacity.md` 5, 7–13, 15–23, 25–27, 31–33, 35–39, 41–48, 50–56, 60–65, 162, 164–168, 170–190
- `persistence/sqlite/workers/_compression.py` 21, 261, 324–325
- `persistence/sqlite/workers/_gateway.py` 19, 50, 92–94
- `persistence/sqlite/workers/_receipt.py` 221–224, 226, 228, 230
- `persistence/sqlite/workers/_runtime_workers.py` 51–69, 119
- `persistence/sqlite/workers/executions.py` 122–123, 128
- `persistence/workers/executions.py` 181
- `persistence/workers/vocabulary.py` 17, 20, 42–44, 87–88
- `tests/agent/test_worker_archive_followups.py` 44
- `tests/agent/test_worker_outbox_capacity.py` 30–31, 74
- `tests/agent/test_worker_persist_answer_retry.py` 399–406
- `tests/agent/test_worker_prune_capacity.py` 16
- `tests/contracts/_reference/workers/sessions.py` 34
- `tests/gateway/fixtures/local_recovery_probe.py` 57–59, 68, 111–112
- `tests/gateway/test_managed_worker_detach_survival.py` 26, 117, 171, 174, 181, 201, 203–204, 219, 222, 224–226, 228–229
- `tests/persistence_sqlite/core/test_detached_worker_readopt.py` 57, 59, 119–121, 123, 126, 138, 147–150, 154, 163–167, 171, 177, 180–185, 187–190, 192–193, 201–203, 206, 208–209, 211–213, 215, 218–221, 249, 251, 256, 287–291, 293, 295, 301, 306, 309–313, 315–316, 338, 352, 363–364, 392–397, 406–414, 416–425, 430, 437, 439, 447, 460, 463–465, 471–473, 475–492, 495
- `tests/persistence_sqlite/core/test_runtime_worker_compression_staging.py` 1, 15, 28, 32, 41, 54, 61, 71, 75, 117, 239–241, 244–246, 249, 252–254, 257, 262–264, 285–286, 288–289, 294–309, 311, 315–316, 318, 322–340

## Delegation and report delivery

Reserve report capacity for every unit in one transaction before starting a split call. Use
the native registration and withdrawal sequence with the fork's retry lineage, origin routing
and delivery claims. Keep worker dispatch on owner receipts. Load the SQLite report limit and
protected route rules only for the local ledger. Remove the unused background database opener
and its access exception. Share retry cancellation and move registration tests alongside their
helpers. Respect the parent when a completion competes with an existing reply.

- `agent/subagent_lifecycle.py` 296, 299–300
- `agent/subagents/background.py` 20, 258–270, 272–276, 420–421, 827, 829–831, 846, 862, 864, 868–871, 873, 875–882, 884–891, 893–895, 897–898, 901–904, 906–909, 911–917, 919–928, 930–933, 935–944, 965, 969, 1022, 1121, 1308, 1323, 1391, 1583, 1722, 1802–1812, 1829, 1841, 1861, 1906, 1914–1915
- `agent/subagents/batch.py` 19, 433, 500, 542, 548, 611, 634–637, 650–653, 655–659, 662–704, 706, 709–715
- `agent/subagents/child_run.py` 740, 742–747, 749–751, 756–764, 774
- `agent/subagents/config.py` 568
- `agent/subagents/registry.py` 161, 165, 168–170
- `agent/subagents/results.py` 208
- `agent/subagents/routes.py` 373
- `agent/subagents/worker_ledger.py` 53–54
- `gateway/run_notifications_delegation.py` 22, 25, 31–32, 203
- `gateway/run_notifications_sources.py` 57, 107, 140
- `persistence/authority/coordination.py` 104
- `persistence/sqlite/authority/subagents.py` 55, 58
- `tests/contracts/_reference/authority/coordination_delegations.py` 111
- `tests/gateway/test_worker_delegation_receipts.py` 106
- `tests/hermes_cli/test_finite_chat_delegation.py` 218–219
- `tests/tools/test_async_delegation.py` 25, 28, 31–34, 37–39, 45, 49, 54, 62–63, 69, 72, 74–80, 2052, 2078, 2084, 2087, 2090, 2101, 2107–2108, 2150, 2177–2178, 2208–2209
- `tests/tools/test_delegate_capacity_interrupt.py` 511
- `tests/tools/test_delegation_recovery_admission.py` 130
- `tools/async_delegation_ledger.py` 131–132, 134–137, 143, 146–147, 149, 152, 163–164, 167–168, 180, 182–183, 186, 188, 280, 540, 543, 674, 676
- `tools/async_delegation_recovery.py` 75–85, 90
- `tui_gateway/methods_subagents.py` 7–15, 76–172

## Tools, shell hooks and process results

Use the release's shell hook package and ordered batch publication. Keep the TTY prompt
exception scoped to the consent function in its new module. Keep the executor package,
dispatch checks and result environment for spills. Deliver plugin notices with the next user
input instead of modifying a tool response. Retain browser entry, embedded computer control
and remote sessions alongside the released driver diagnostics. Preserve host and container
path mapping, skill mounts and process handoff routing.

- `agent/shell_hooks.py` 48–59, 161–163, 166–228, 377, 436, 440–441, 530–549, 654–661, 664–666
- `agent/tool_dispatch_helpers.py` 461, 465, 509, 517
- `agent/tool_executor/__init__.py` 23, 37–38, 53, 56–57, 60–61, 207–209, 214, 218, 267–268, 270–272, 274, 276, 321, 340, 348–349, 354–355, 357–358, 480–481, 653–659, 662–667, 669–673, 727–734, 737, 745–747, 761–765, 770, 826, 888–892, 957, 971, 1025, 1064, 1110–1111, 1116–1117, 1123, 1132–1133, 1155–1159, 1162–1164, 1172–1176, 1178, 1180–1183, 1199–1201, 1255, 1290–1291, 1344, 1347, 1353–1354, 1390–1391, 1409, 1414, 1434, 1437, 1466, 1485–1486, 1495, 1499, 1503, 1505, 1534, 1548, 1553, 1556, 1565–1568, 1572–1573, 1576–1579, 1582, 1587–1597, 1599–1608, 1610–1612, 1614–1618, 1620, 1626, 1638, 1660, 1666, 1762, 1785, 1810, 1837, 1850, 1885, 1894, 1913, 1945, 1968, 1997–2000, 2009, 2013–2014
- `apps/docs/content/en/user-guide/features/hooks.md` 2182
- `gateway/run_process_exit.py` 118
- `hermes_cli/cli_process_notifications.py` 48
- `terminal_backends/credential_files.py` 437–438
- `terminal_backends/docker.py` 747
- `terminal_backends/process_registry_results.py` 302, 347
- `tests/agent/test_agent_stdout_privacy_lint.py` 107
- `tests/agent/test_run_agent_tool_execution.py` 10, 57–68, 75
- `tests/agent/test_shell_hooks.py` 300, 308–309
- `tests/agent/test_tool_dispatch_helpers.py` 190
- `tests/hermes_cli/test_kanban_lifecycle_hooks.py` 88
- `tests/hermes_cli/test_plugin_shell_hook_dispatch.py` 7, 71, 89, 105, 132, 185, 198, 217, 237, 255, 274, 288
- `tests/tools/test_docker_auto_mount_host_state.py` 82, 94–96, 143–145, 150, 152
- `tests/tools/test_file_recovery_diagnostics.py` 108
- `tests/tools/test_node_process.py` 290, 306–308
- `tests/tools/test_process_handoff_routing.py` 132, 134
- `tools/browser_vault_tool.py` 46, 1755, 1759
- `tools/builtin/files/lint.py` 54–55
- `tools/builtin/files/tool.py` 869
- `tools/computer_use/cua_backend_session.py` 236, 267, 277, 285
- `tools/computer_use/ssh_backend.py` 44, 47
- `tools/web_tools_truncate.py` 106

## Scheduled work

Use the release's pre-admission checks so a script or monitor runs once. Require the session
store before consuming an agent job's check. Keep script failure reporting, execution
identity, deadline, priority and local delivery fields. Carry the release's jitter setting and
release unstarted manual claims without overwriting a newer job.

- `cron/detached_authority.py` 350
- `cron/job_definition.py` 25
- `cron/jobs.py` 2177–2181, 3711
- `cron/scheduler.py` 2524
- `cron/scheduler_authority.py` 214
- `cron/scheduler_prompt.py` 521–523, 526–529, 531–533, 535–539, 541–547, 549–561, 563, 585, 592–593
- `hermes_cli/cron.py` 854
- `maintenance/cron-session-persistence.md` 11
- `tests/cron/test_script_failure_status.py` 37
- `tests/cron/test_session_store_required.py` 57
- `tools/cronjob_tools.py` 712–713, 770, 859, 1475

## Startup, interruptions and queue ownership

Use native admission recovery and the owner settlement transaction. For opt-in chat recovery,
recheck the sender, route, grouped input and Stop state before resolving a lost turn. Preserve
the pause for ambiguous input. Keep restart loop prevention and delivery of a recovered answer
without repeating the task. Exercise opt-in recovery with one lost-turn notice to the original
chat and no pause. Track deferred authorization during startup. Give overlapping first
contacts a bounded retry window. Discard each stale read and stop on explicit profile
invalidation. Carry queue holds, automation provenance and cancellation by input ID through
the gateway, ACP and terminal clients. Test the session generation, hold count, ACP session
selection and restart counters that these paths use.

- `acp_adapter/gateway_server.py` 92, 454, 671, 676–677, 899, 907–908
- `apps/docs/content/en/developer-guide/gateway-internals.md` 147–155
- `gateway/control_socket.py` 631–633, 659–660
- `gateway/run.py` 45, 1089, 1143, 1149, 1163, 2972–2973
- `gateway/run_adapters.py` 1951
- `gateway/run_adapters_auth.py` 9, 33, 58–63, 70
- `gateway/run_adapters_recovery.py` 568–569
- `gateway/run_bootstrap.py` 358, 425, 433
- `gateway/run_busy.py` 10
- `gateway/run_inbound.py` 46–47, 2426–2430, 2432–2440, 2442, 2847, 2849–2854, 2857–2862, 2864–2884, 2886–2888, 2890–2903, 2905–2911, 2913–2933, 2976, 2980, 2987, 2989–2995, 2997–3017, 3019–3041, 3043–3045, 3047–3058, 3069, 3084, 3086–3095, 3097–3105, 3112, 3115, 3119, 3128, 3130, 3137, 3143, 3158, 3160, 3172, 3176, 3189, 3202–3224
- `gateway/run_interrupted_notes.py` 24, 40
- `gateway/run_restart_recovery.py` 164, 168, 230, 254, 256, 623–630, 651–652, 664, 666, 681–683, 685–687, 689–691, 693–696, 703, 708–739, 741–744, 746–764
- `gateway/run_runtime.py` 401–405
- `gateway/run_shutdown.py` 1681–1682, 1684–1692, 1694, 2678, 2807, 2817–2818
- `gateway/run_startup.py` 693–695, 697–711, 713–719, 721–731, 733–734, 736–738, 766, 785, 788, 1581, 1599, 1678, 1933, 2184
- `gateway/session_authority.py` 1006–1007, 1050–1051, 1106, 1292, 1362, 1399, 1401, 1436, 1457, 1485, 1641, 1811–1812, 1814, 1819, 1861, 1869, 1962–1966, 1997–1999
- `gateway/session_authority_drain.py` 298, 392–430, 432–438
- `gateway/session_automation.py` 994–995, 1008–1009, 1074
- `gateway/session_busy_controls.py` 280–281, 298, 302
- `gateway/session_cli_turn.py` 15
- `gateway/session_contract.py` 108
- `gateway/session_controls.py` 1068, 1173–1175, 1177–1178, 1180
- `gateway/session_ingress.py` 206, 208, 499–501, 586, 589–590, 595–608, 653, 919–920
- `gateway/session_local_recovery.py` 689, 691
- `gateway/session_lost_chat.py` 1–2, 7, 11–13, 42–44, 46–53, 64–106
- `gateway/session_queue_hold.py` 42
- `gateway/session_queued_controls.py` 147, 243, 248
- `gateway/session_unattended_unknown.py` 7–10, 211–212, 223
- `gateway/slash_commands_session.py` 1490
- `hermes_cli/gateway_automation.py` 234, 236
- `hermes_cli/gateway_client.py` 309, 313
- `hermes_cli/gateway_runtime.py` 497, 555, 560, 564
- `hermes_cli/session_controls.py` 1066
- `maintenance/restart-continuation.md` 13
- `persistence/authority/admissions.py` 310, 324, 344, 408
- `persistence/authority/runtime.py` 616
- `persistence/sqlite/authority/_admission_store.py` 74, 174–175, 177, 210, 570, 582
- `persistence/sqlite/authority/_runtime_ends.py` 66
- `persistence/sqlite/authority/admissions.py` 82–83, 88–89, 198, 202–203
- `tests/contracts/_reference/authority/admissions_admit.py` 76–77
- `tests/contracts/_reference/authority/admissions_writes.py` 52, 266, 272
- `tests/gateway/fixtures/native_ingress_media_peer.py` 149, 170–172
- `tests/gateway/fixtures/shared_authority_recovery.py` 117, 130–133, 136–140
- `tests/gateway/test_automation_retry.py` 46, 52
- `tests/gateway/test_drain_silent_recovery.py` 196, 220
- `tests/gateway/test_exhaustion_replay_order.py` 145
- `tests/gateway/test_provider_exhausted_automation.py` 466
- `tests/gateway/test_relay_yields_to_person.py` 432
- `tests/gateway/test_restart_loop_guard.py` 98
- `tests/gateway/test_restart_resume_admission_identity.py` 30
- `tests/gateway/test_restart_resume_policy.py` 149–151, 186
- `tests/gateway/test_resume_queued_followup.py` 160
- `tests/gateway/test_run_runtime_hot_serve_cleanup.py` 175, 182
- `tests/gateway/test_startup_resume_admission.py` 55, 72, 95, 100
- `tests/gateway/test_unknown_chat_settles.py` 36–39, 41, 89–90, 126–130
- `tui_gateway/compute_host_bridge.py` 354
- `tui_gateway/methods_prompt.py` 725–726, 967, 997–998

## Replies, notices and adapter behavior

Keep receipt timing tied to a confirmed delivery. Respect the original Slack destination and
avoid replaying an interrupted fragment as a complete answer. Preserve the fork's visible
progress and delivery controls when using the release's adapter, turn and notification paths.
Keep the exposure of programmatic methods consistent with the handler inventory. Exercise
Telegram retirement with the active session generation.

- `apps/docs/content/en/developer-guide/programmatic-integration.md` 103
- `gateway/delivery_recovery.py` 134
- `gateway/platforms/base.py` 4810
- `gateway/reply_delivery.py` 74, 77
- `gateway/reply_latency_sink.py` 1
- `gateway/response_filters.py` 238, 240
- `gateway/run_notifications.py` 1812
- `gateway/run_notifications_completion.py` 187, 190–193, 577–588
- `gateway/run_turn/__init__.py` 25
- `gateway/run_turn/run_turn_execution.py` 908–911, 976
- `gateway/run_turn_runner.py` 1242–1243, 1262
- `gateway/run_turn_setup_guard.py` 180–181
- `maintenance/reply-latency-metrics.md` 53–54
- `plugins/platforms/slack/adapter.py` 2979, 2988–2990, 3009–3010
- `plugins/platforms/telegram/adapter.py` 6173, 6175–6177, 6185
- `tests/gateway/test_post_turn_delivery_latency.py` 72
- `tests/gateway/test_reply_latency_consumers.py` 1, 4, 7, 10, 18–30, 41, 63–64, 89–96, 99, 102, 121, 123, 127, 165, 210, 215, 230–231, 233, 236, 248–253
- `tests/gateway/test_telegram_retire_finalize.py` 727, 750–751, 753–755, 757, 770
- `tui_gateway/session_notifications.py` 848–849, 864–866

## Goals and recurring loops

Carry the native wait, reply, loop and turn-origin data through the fork's goal controls.
Preserve explicit waits, evidence checks, quiet wakes and Stop. Check that a user turn
continues and an automatic recheck without new evidence backs off. Put the prompt constants in
the prompt module. Compact the generator's scanned commit list while retaining its order,
formatter rows, names and counts. The tests read the silence marker from its owner.

- `gateway/run_goal_wait.py` 26–31, 63–64, 396–397
- `gateway/run_goals.py` 707, 1025–1026, 1073–1077, 1908
- `gateway/slash_commands_goals.py` 80
- `hermes_cli/cli_loops_mixin.py` 42–44, 47, 146, 826–827, 855, 984, 1009, 1021, 1027, 1040, 1065, 1071
- `hermes_cli/goals/judge.py` 13, 59, 66, 90, 94–95, 113–115, 197, 263, 266, 397, 810, 865
- `hermes_cli/goals/manager.py` 58, 112, 122–126, 169–174, 178–196, 200–204, 208–209, 214, 217–218, 220–234, 240, 243–244, 263, 277–281, 456–457, 478–479, 484–485, 487, 491, 506, 520, 540–541, 543, 549, 706, 850, 853, 874, 892, 894, 901, 917, 1049, 1073, 1633, 1635, 1639, 1687, 1689, 1711, 1721, 1811, 1820, 1836–1837, 1857, 1882, 1893, 1899, 1929, 1932
- `hermes_cli/goals/state.py` 217, 286
- `hermes_cli/goals_contract_commands.py` 208
- `hermes_cli/goals_evaluation.py` 143, 146–147, 209–210, 218–219
- `hermes_cli/goals_prompt_registry.py` 45, 52, 76, 142, 155, 195, 220, 479, 490, 509, 584, 600, 608, 673, 676, 679, 682, 686, 690, 702, 706, 716, 734, 738–1951
- `hermes_cli/goals_revisions.py` 361
- `hermes_cli/lifecycle_wakes.py` 44–45, 47, 79–80, 91–92, 94
- `hermes_cli/loops.py` 487–488, 540–541, 638–639
- `hermes_cli/loops_snapshot.py` 38–41
- `scripts/dev/snapshot_goal_prompt_history.py` 264
- `tests/gateway/test_stuck_loop.py` 80–83, 86
- `tests/hermes_cli/test_goal_adaptive.py` 107
- `tests/hermes_cli/test_goal_external_wait_backoff_real_path.py` 661
- `tests/hermes_cli/test_goal_judge_evidence.py` 139–142, 155, 159, 200, 205, 238, 242, 257, 260–261, 281
- `tests/hermes_cli/test_goal_notice_surfaces.py` 71
- `tests/hermes_cli/test_goals.py` 509, 512, 516, 522, 533, 535
- `tests/hermes_cli/test_loops.py` 800, 839
- `tests/tui_gateway/test_goal_notice_surfaces.py` 20
- `tests/tui_gateway/test_quiet_wakeup_silence.py` 16
- `tui_gateway/prompt_turn.py` 450–451, 476, 478–480, 858, 949, 1382, 1439, 1454, 1463–1464
- `tui_gateway/session_auto_continue.py` 161–162, 175, 177–179, 181, 210–211, 426, 476–477, 482, 523–524

## Desktop prompts and shared contract

Preserve the one-shot token when queuing or resubmitting a prompt. Combine it with the
release's attachment, reply and goal metadata. Only eligible plain text can steer an active
turn. Carry forward the gateway submit states in the shared contract. Keep the terminal
auth-error test’s inline thread local to its surface so the macOS file scan still uses a real
worker.

- `apps/desktop/src/app/chat/session-tile-actions.ts` 347
- `apps/desktop/src/app/session/hooks/use-prompt-actions/index.ts` 801, 811–816
- `apps/desktop/src/app/session/hooks/use-prompt-actions/queue-if-busy.ts` 20, 60–62
- `apps/desktop/src/store/composer-queue.test.ts` 14
- `apps/desktop/src/store/composer-queue.ts` 188, 191, 206
- `apps/shared/src/gateway-contract.generated.ts` 3148
- `apps/shared/src/gateway-contract.openrpc.json` 37618–37619
- `apps/shared/src/slash.ts` 112, 160–163, 166–167
