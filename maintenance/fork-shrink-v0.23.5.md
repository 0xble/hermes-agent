# Fork shrink at the v0.23.5 sync

This record owns the disposition of every fork unit the 2026-11-29 fork review classified as not plain Keep. Brian approved the classification that day in the "Review Hermes fork" topic, with one change: `gateway-silence-reprompt` moved from Obsolete to Keep, because upstream #111624 is not the same gateway-only one-retry contract. The source list is `final-verdicts.json` in the fork-sync working notes (278 units: 172 Keep, 63 Obsolete, 26 Movable, 15 Upstreamed, 2 already retired).

## Verdicts

- **Upstreamed:** upstream v0.23.5 carries the contract. Retire the fork code. Where a small fork residual remains, the residual alone was judged not worth carrying.
- **Obsolete:** the live runtime does not use the behavior. Delete it.
- **Movable:** keep the behavior, but move it out of core into a plugin, script or config setting.
- **Retired already:** retired before the review. Listed for completeness.

## Rules for applying them

- A retired unit keeps its `maintenance/<unit>.md` as a retirement record, so published `Fork-Patch` trailers keep an owner. Its MAINTENANCE.md row is renamed `Retired ...`, and the record carries `Contract tests: none` with the reason.
- Slack-only units: Slack is off in the personal runtime, but LPG and Meridian run Slack on older pinned SHAs. Before deleting a Slack unit, confirm neither company overlay still depends on it. If one does, keep the unit and record why here.
- Retire a patch only after its regression passes on the selected upstream release without the local implementation (MAINTENANCE.md, Update).
- Deletions land in small PRs grouped by area, each with exact-head review and green CI, and update the row here to name the retiring PR. The v0.23.5 sync carried only the retirements already landed in #1425 and #1429 plus the `cron_no_agent` end, so its merge did not also delete behavior.

## Dispositions

| Unit | Verdict | Evidence | Disposition |
|---|---|---|---|
| [`commandcode-key-alias`](commandcode-key-alias.md) | Upstreamed | upstream/main and v0.23.2 hermes_cli/providers.py:69-72 commandcode overlay extra_env_vars=COMMANDCODE_API_KEY; | Retired by #1425, carried through this sync. |
| [`cron-agent-failure-metadata`](cron-agent-failure-metadata.md) | Upstreamed | upstream cron/scheduler.py lacks scheduler_failure_copy.cron_failure_marker_error / agent_failure_type Fork residual: scheduler_failure_copy.py (~100 lines) and its 3 call sites in cron/scheduler.py. | Retire. |
| [`desktop-checkout-source-fixture`](desktop-checkout-source-fixture.md) | Upstreamed | upstream checkout-source.test.ts:399-401 already writes HERMES_UPDATE_STARTED_AT into the legacy claim | Retire. |
| [`launchd-account-home`](launchd-account-home.md) | Upstreamed | v0.23.4 hermes_constants.account_default_hermes_home() (commit 9248d847d09) used by hermes_cli/gateway.py _native_service_homes(): account home via pwd, not process HOME | Retired by #1425, carried through this sync. |
| [`long-request-turn-split`](long-request-turn-split.md) | Upstreamed | upstream main and v0.23.2 context_compressor.py carry the identical token-ceiling-only gate (41c67294217, comment 'The token ceiling is the only size guard') | Retired by #1425, carried through this sync. |
| [`oneshot-plugin-hook-discovery`](oneshot-plugin-hook-discovery.md) | Upstreamed | upstream plugins.py:_delivery_manager joins background discovery once (_delivery_join_abandoned), but a hung scan then proceeds half-loaded; Fork residual: readiness flag/PluginDiscoveryIncomplete refusal, async sweep-lock probe in plugins_dispatch.py (+316). | Retire. |
| [`progress-overflow-flood-defer`](progress-overflow-flood-defer.md) | Upstreamed | upstream gateway/run_turn_progress.py (in v0.23.2, commit 6a83bc534f3) has _note_flood/flood_until/_in_flood_window and owed-edit handling; Fork residual: fork delta in gateway/run_turn_progress.py + run_turn_runner.py (~236 lines incl tests). | Retire. |
| [`security-guidance`](security-guidance.md) | Upstreamed | plugin itself is upstream (present in v0.23.2, v0.23.4, upstream/main); Fork residual: 6 filter lines in patterns.py. | Retire. |
| [`skill-view-dedup`](skill-view-dedup.md) | Upstreamed | upstream tools/skills_tool_dedup.py (digest-based per-task stub, reset_skill_view_dedup on compression, setup_needed excluded, 200-entry cap) exists at v0.23.2 and main | Retire. |
| [`slack-seed-off-loop`](slack-seed-off-loop.md) | Upstreamed | upstream _seed_dm_session uses asyncio.to_thread(session_store.get_or_create_session) (commit 6b8c6e46752 2026-11-04, in v0.23.2 and v0.23.4) | Retire. |
| [`state-db-holder-scan`](state-db-holder-scan.md) | Upstreamed | upstream persistence/sqlite/_state/dbfile.py (v0.23.4) has 5s fail-open scan only, no cooldown or F_GETPATH Fork residual: cooldown + F_GETPATH (~1000 lines, must be re-ported). | Retire. |
| [`telegram-inbound-rich-messages`](telegram-inbound-rich-messages.md) | Upstreamed | upstream telegram_entities.rich_message_text flattens to plain text (ceeeec8374fd); Fork residual: rich_messages.py (411 lines) Markdown conversion. | Retire. |
| [`telegram-media-download`](telegram-media-download.md) | Upstreamed | upstream 946e1d4a83f (in v0.23.4) telegram_media_fetch.fetch_telegram_file retries getFile at 2s/5s; Fork residual: plugins/platforms/telegram/telegram_media_download.py + adapter call sites (~456 lines incl tests). | Retire. |
| [`telegram-typing-refresh`](telegram-typing-refresh.md) | Upstreamed | upstream has typing_retrigger_min_interval_seconds and telegram_typing_gate.py; Fork residual: typing_refresh_interval_seconds 4.5s cadence + tick retry in telegram adapter/base.py. | Retire. |
| [`tts-discovery-no-install`](tts-discovery-no-install.md) | Upstreamed | v0.23.4 tools/tts_tool.py:559-607: _BUILTIN_REQUIREMENTS 'PASSIVE ONLY' + _pm_extra_available + _ready_after_first_use_install, check_tts_requirements never installs | Retired by #1425, carried through this sync. |
| [`delegation-routes-by-parent`](delegation-routes-by-parent.md) | Retired already | config uses delegation.backends.model_map; Doc says Retired in v0.23.1; | Already retired before this review. |
| [`model-presets`](model-presets.md) | Retired already | config has no model_preset; Doc says retired in v0.23.1. | Already retired before this review. |
| [`auxiliary-fallback-config`](auxiliary-fallback-config.md) | Obsolete | Runtime (auxiliary_client._fallback_chain_entry in v0.23.4) already reads auxiliary.<task>.fallback_chain; | Retire. |
| [`background-topic-recovery`](background-topic-recovery.md) | Obsolete | 0 /bg, /background, /btw inbound in logs (1.5d); | Retire. |
| [`browser-vault-alias-authorization`](browser-vault-alias-authorization.md) | Obsolete | vault.confirm_alias_fills: false in main + isolated + reviewv0231 configs and 0/10 bak configs set true; | Retire. |
| [`cli-interrupt-repaint-affinity`](cli-interrupt-repaint-affinity.md) | Obsolete | state.db sessions: source=cli total 5, latest 2026-10-22; | Retire. |
| [`cli-stream-preview`](cli-stream-preview.md) | Obsolete | state.db sessions: source=cli only 5 rows, last 2026-10-22; | Retire. |
| [`codex-native-images`](codex-native-images.md) | Obsolete | no image_generation hits in logs; 0 image_generation hits in logs; | Retire. |
| [`compaction-upstream-proposal`](compaction-upstream-proposal.md) | Obsolete | doc-only proposal, no code of its own Proposal doc for an upstream PR; | Retire. |
| [`copilot-acp-usage`](copilot-acp-usage.md) | Obsolete | no copilot provider in config; One-line usage=None; | Retire. |
| [`cron-jobs-lock-hold`](cron-jobs-lock-hold.md) | Obsolete | macOS host; 1-line encoding change; | Retire. |
| [`cron-session-persistence`](cron-session-persistence.md) | Obsolete | 0 hits for 'SessionDB init attempt' or 'session store unavailable' across all logs (466 cron jobs, 4.5 days). | Partly retired: the fork `cron_no_agent` end gave way to upstream `cron_suppressed`. Retire the remaining session-store acquisition guard. |
| [`deferred-local-batch`](deferred-local-batch.md) | Obsolete | Upstream v0.23.4/main dispatch.py:36 still rejects via local_batch_error; | Retire. |
| [`delegation-mode-convergence`](delegation-mode-convergence.md) | Obsolete | delegation.gateway_mode=background in live config and all 12 backups (never flipped since 2026-11-13); | Retire. |
| [`desktop-core-completion-recovery`](desktop-core-completion-recovery.md) | Obsolete | Desktop unused: state.db source=desktop 3 sessions, latest 2026-10-10; | Retire. |
| [`desktop-idle-cpu`](desktop-idle-cpu.md) | Obsolete | desktop app builds present; perf-only; | Retire. |
| [`disposable-home-gateway-lifetime`](disposable-home-gateway-lifetime.md) | Obsolete | No distinctive log line (0 hits client-owned/lifetime pipe) and 0 --client-owned processes now. | Retire. |
| [`file-tool-recovery`](file-tool-recovery.md) | Obsolete | Diagnostics-only plus 1 fixed-string retry; | Retire. |
| [`fork-sync-code-health`](fork-sync-code-health.md) | Obsolete | Behavior-preserving extractions only (5 files, ~1981 lines) to satisfy the fork code-health ratchet caps; | Retire. |
| [`gateway-scan-poll`](gateway-scan-poll.md) | Obsolete | perf fix for live gateway stat storms on external skills tree No incident cited in doc; | Retire. |
| [`gitlock-tmp-pack-holder-scope`](gitlock-tmp-pack-holder-scope.md) | Obsolete | Linux-only refinement; Only changes Linux behavior. | Retire. |
| [`goal-notice-flood-retry`](goal-notice-flood-retry.md) | Obsolete | Notices are hidden in live config, so flood-retry and outcome classification for visible cards are mostly moot. | Retire. |
| [`honest-compression-notices`](honest-compression-notices.md) | Obsolete | 0 hits for deferred_dropped / 'scheduled after the current turn' in all logs; | Retire. |
| [`hygiene-deferred-adoption`](hygiene-deferred-adoption.md) | Obsolete | 0 'Session hygiene' lines in gateway.log/agent.log/errors.log (~1.5d); | Retire. |
| [`kanban-submit-registration`](kanban-submit-registration.md) | Obsolete | ~/.hermes/kanban.db last task event 2026-09-27 (7 tasks, all done); Kanban unused for ~2 months. | Retire. |
| [`kittentts-wheel-integrity`](kittentts-wheel-integrity.md) | Obsolete | Hash pin on an optional extra that is unused. | Retire. |
| [`mcp-process-shutdown`](mcp-process-shutdown.md) | Obsolete | 0 hits for 'cannot schedule new futures' in gateway/agent/errors/mcp-stderr/exit-diag logs; | Retire. |
| [`mcp-reaper-live-grace`](mcp-reaper-live-grace.md) | Obsolete | Doc: removes a blind 2s shutdown/reconnect delay only; | Retire. |
| [`mcp-reload-guidance`](mcp-reload-guidance.md) | Obsolete | Docs fix to a bundled skill the live profile does not load. | Retire. |
| [`meeting-lane`](meeting-lane.md) | Obsolete | 0 meeting_lane log lines (3 hits are agent grep output); | Retire. |
| [`missed-inbound-recovery`](missed-inbound-recovery.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`nightly-upgrade-e2e`](nightly-upgrade-e2e.md) | Obsolete | Fixtures and legacy-tar bridge for upgrading from old releases. | Retire. |
| [`oneshot-task-governing-skill-loading`](oneshot-task-governing-skill-loading.md) | Obsolete | HERMES_SINGLE_QUERY_SESSION oneshot path (hermes -z) exists; 0 oneshot lines in gateway/agent logs; | Retire. |
| [`plugin-injection-result`](plugin-injection-result.md) | Obsolete | no plugin in ~/.hermes/plugins or agents/sources/plugins references await_dispatch; Opt-in API with no live consumer found. | Retire. |
| [`profile-authority-pending-open`](profile-authority-pending-open.md) | Obsolete | 0 log hits for profile_parked / 'SessionStore SQLite handle unavailable'. | Retire. |
| [`provider-reported-cost`](provider-reported-cost.md) | Obsolete | Only Nous/OpenRouter-style cost fields feed it and the live routes never return them. | Retire. |
| [`queued-metrics-consent`](queued-metrics-consent.md) | Obsolete | telemetry.shared_metrics enabled=false, send=false in all profiles Collection disabled everywhere; | Retired by #1429, carried through this sync. |
| [`queued-voice-stt`](queued-voice-stt.md) | Obsolete | 0 'Transcribing user voice' / 'Queued voice prefetch' / 'transcription failed' log lines in 4.5d; | Retire. |
| [`react-tool-name`](react-tool-name.md) | Obsolete | 0 react calls in logs; Naming preference only. | Retire. |
| [`release-corrections-910`](release-corrections-910.md) | Obsolete | runtime_health.py only emits on failure. | Retire. |
| [`remote-computer-use`](remote-computer-use.md) | Obsolete | Named SSH computer-use nodes unconfigured. | Retire. |
| [`reviewed-cron-delivery`](reviewed-cron-delivery.md) | Obsolete | Feature opt-in per job and no job uses it. | Retired by #1429, carried through this sync. |
| [`session-fast-expiry`](session-fast-expiry.md) | Obsolete | Config sets fast_expiry_seconds equal to default. | Retire. |
| [`slack-api-human-users-stamped`](slack-api-human-users-stamped.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-context-notices`](slack-context-notices.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-ephemeral-task-cards`](slack-ephemeral-task-cards.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-generated-thread-titles`](slack-generated-thread-titles.md) | Obsolete | 0 slack inbound messages in gateway.log* (4.5 days) vs 9066 telegram; | Retire. |
| [`slack-heic-bold-code`](slack-heic-bold-code.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-native-stop`](slack-native-stop.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-ordered-list-numbering`](slack-ordered-list-numbering.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-progress-card-recovery`](slack-progress-card-recovery.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-rich-presentation`](slack-rich-presentation.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-status-legacy`](slack-status-legacy.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-thread-cascade-delete`](slack-thread-cascade-delete.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-thread-root-redelivery`](slack-thread-root-redelivery.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-top-level-file-share`](slack-top-level-file-share.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`slack-transcript-cards`](slack-transcript-cards.md) | Obsolete | Slack is off in the personal runtime. LPG and Meridian run Slack on older pinned SHAs, so check them before removal. | Retire. |
| [`state-write-stall-attribution`](state-write-stall-attribution.md) | Obsolete | Diagnostic-only (no behavior change), never fired in current logs, and targets files v0.23.4 removes. | Retire. |
| [`steer-delivery-observer`](steer-delivery-observer.md) | Obsolete | only consumer was the ask-tracking plugin, retired in agents repo (commit 52103b9b6 #1893); Hook has no consumer. | Retire. |
| [`supervisor-checkins`](supervisor-checkins.md) | Obsolete | config checkins.enabled: false in default and both profiles and every config.yaml backup Feature disabled everywhere. | Retired by #1429, carried through this sync. |
| [`title-link-context`](title-link-context.md) | Obsolete | title_generation configured; Cosmetic title upgrade; | Retire. |
| [`ui-preferences-store-lock`](ui-preferences-store-lock.md) | Obsolete | Desktop app last wrote window-state 2026-10-11; | Retire. |
| [`windows-plugin-uninstall-gateway`](windows-plugin-uninstall-gateway.md) | Obsolete | 0 PluginDiscoveryIncomplete hits in all logs. | Retire. |
| [`worker-outbox-capacity`](worker-outbox-capacity.md) | Obsolete | 0 outbox_full in any log since the single 2026-11-04 incident (no hits in gateway/agent/errors/managed-worker logs; | Retire. |
| [`auxiliary-overload-fallback`](auxiliary-overload-fallback.md) | Movable | Classification could ride the upstream transform_api_error_classification hook (exists since v0.23.2) from a plugin, but the 'auth unavailable'/'connection error' labels in auxiliary_error_policy stay | Move out of core, then retire the core patch. |
| [`auxiliary-retry-bounds`](auxiliary-retry-bounds.md) | Movable | upstream has auxiliary.transient_retries (#56889, config_defaults.py). | Move out of core, then retire the core patch. |
| [`backup-and-tooling`](backup-and-tooling.md) | Movable | Candidate/sync/check scripts belong in a separate maintenance repo. | Move out of core, then retire the core patch. |
| [`camofox-navigation-titles`](camofox-navigation-titles.md) | Movable | Whole 1.5k-line Camofox backend is bundled in the fork but upstream moved it to an official plugin; | Move out of core, then retire the core patch. |
| [`camofox-tab-reuse`](camofox-tab-reuse.md) | Movable | Port to a private plugin forked from official camofox catalog plugin (tools + on_session_end hooks). | Move out of core, then retire the core patch. |
| [`ci-toolchain-pin`](ci-toolchain-pin.md) | Movable | Local-only mise resolver for the CI gate. | Move out of core, then retire the core patch. |
| [`code-health-batch-blobs`](code-health-batch-blobs.md) | Movable | Only the fork's blob:none clones need it; | Move out of core, then retire the core patch. |
| [`cron-prompt-update-guard`](cron-prompt-update-guard.md) | Movable | Real code is ~70 lines (51 prompt_guard + call sites). | Move out of core, then retire the core patch. |
| [`cron-tool-requirements`](cron-tool-requirements.md) | Movable | Read-only lint of jobs.json/skills vs enabled_toolsets. | Move out of core, then retire the core patch. |
| [`documents-extra`](documents-extra.md) | Movable | no pm environment documents usage seen in logs Superset of upstream's extra. | Move out of core, then retire the core patch. |
| [`external-skill-guidance`](external-skill-guidance.md) | Movable | skills.external_dirs set to agentkit skills dir Guard is upstreamed; | Move out of core, then retire the core patch. |
| [`fts-writer-automerge`](fts-writer-automerge.md) | Movable | FTS5 automerge=0 persists in the index config row. | Move out of core, then retire the core patch. |
| [`go-write-lint`](go-write-lint.md) | Movable | Add worktree roots to lsp.trusted_workspaces so gopls supersedes shell linter, then drop patch. | Move out of core, then retire the core patch. |
| [`hindsight-memory`](hindsight-memory.md) | Movable | Move the vendored provider to an external plugin (catalog entry or ~/.hermes/plugins). | Move out of core, then retire the core patch. |
| [`hygiene-prompt-not-reused`](hygiene-prompt-not-reused.md) | Movable | Run upstream 'hermes sessions repair-prompts' once, then drop the guard. | Move out of core, then retire the core patch. |
| [`io-safe-provider-probe`](io-safe-provider-probe.md) | Movable | one-off Io integrity diagnostic; Standalone script; | Move out of core, then retire the core patch. |
| [`plugin-tool-deadline`](plugin-tool-deadline.md) | Movable | Plugin can call tools.registry.register(execution_timeout=...) directly; | Move out of core, then retire the core patch. |
| [`proactive-tool-result-prune`](proactive-tool-result-prune.md) | Movable | Set compression.proactive_prune_tokens: 48000 in ~/.hermes/config.yaml and drop the default override. | Move out of core, then retire the core patch. |
| [`request-usage-ledger`](request-usage-ledger.md) | Movable | Could be a plugin on api_request hooks plus a script for reading. | Move out of core, then retire the core patch. |
| [`session-link-rendering`](session-link-rendering.md) | Movable | The link-stripping part (_shape_session_links) fits a transform_tool_result plugin hook (exists since v0.23.2, resolves platform via session_id). | Move out of core, then retire the core patch. |
| [`session-state-inspection`](session-state-inspection.md) | Movable | Tool can be plugin-registered (read-only state.db reads). | Move out of core, then retire the core patch. |
| [`skill-observation-files`](skill-observation-files.md) | Movable | 745 files in ~/.hermes/observations written by source-guard plugin Already a script; | Move out of core, then retire the core patch. |
| [`speed-tier-audit`](speed-tier-audit.md) | Movable | Audit log fits a post_api_request plugin hook; | Move out of core, then retire the core patch. |
| [`terminal-semaphore`](terminal-semaphore.md) | Movable | Live: terminal tool errors "semaphore: waiting in FIFO/priority slot lanes (queue position 52 of 52)" 2026-11-27 10:56. | Move out of core, then retire the core patch. |
| [`unicode-tag-strip`](unicode-tag-strip.md) | Movable | Hook transform_tool_result exists in upstream hermes_cli/plugins.py; | Move out of core, then retire the core patch. |
| [`web-extract-direct`](web-extract-direct.md) | Movable | A plugin could override web_extract (allow_tool_override) with a direct-fetch front. | Move out of core, then retire the core patch. |
| [`gateway-silence-reprompt`](gateway-silence-reprompt.md) | Keep | Classified Obsolete because the recovery never fired in the log window. The review kept it: upstream #111624 is not the same gateway-only one-retry contract. | Kept. |

Contract tests: none, this is a decision record. Each listed unit's own record pins its tests.
