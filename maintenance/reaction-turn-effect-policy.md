# Reaction Turn Effect Policy

Fork patch identity: `reaction-turn-effect-policy`.

## Contract

A turn admitted from the `reaction-prompts` plugin through the durable session FIFO carries a committed producer identity in its admission row. The plugin names each reaction by its `seen:<sha256>` dedupe key as the injection correlation id, stored as `["plugin","reaction-prompts",<session_key>,"reaction-v1","seen:<sha256>"]`. Execution derives reaction origin from that row alone, never from prompt text or adapter metadata, so replay and restart keep it.

Any row the reaction producer committed counts, including the older `["plugin","reaction-prompts",<session_key>,<uuid>]` shape queued before this policy. The managed-worker path refuses such a row because the worker process does not apply the policy.

Such a turn runs under `REACTION_TURN_ALLOWLIST` in `tools/context.py`: read, file, code, goal, loop, reminder, task and memory tools run. Every other tool, including unclassified, MCP, connector and plugin tools, and `skill_manage` (it deletes skill directories), is refused before its handler. `patch` in V4A mode may edit but never delete or move a file.

The policy applies at dispatch only, so the cached tool list and cached agents stay whole for the next human turn. `ToolRegistry.dispatch` also refuses an allowlisted name unless a shipped `tools.*` module registered it, so an operator-approved plugin override is never trusted by name, even one reusing a shipped handler.

The agent loop refuses a name a memory provider or context engine serves, since that runs instead of the classified built-in. `memory` may only add: a remove or patch, alone or in a batch, is refused before anything commits.

`cronjob_manage` may only create or list a job whose output stays in this chat (`deliver` and `failure_deliver` omitted, `origin` or `local`), with no `script`, `no_agent` or monitor, since those run host code on every fire.

A shell or code tool can still reach the network, so a command-level send is a residual risk the name-level policy does not close. `goal_set`, `loop_set` and a reminder schedule later turns by design; those turns carry their own producer identity and are not reaction-origin.

The `goal-lifecycle` and `loop-lifecycle` plugins provide `goal_set` and `loop_set`. Their own registered handlers may set or query this session's goal or loop. A different plugin registering the same name, a remote target, or a quoted approval does not qualify.

A `reaction-prompts` injection is accepted only through the loaded plugin's registered `PluginContext` on the keyed gateway route. The scheduler checks the caller and profile, then pins the conversation. A fresh context with the same manifest does not inherit that grant. This is API attribution, not a sandbox for arbitrary in-process Python. The CLI queue, the TUI host, the origin route and the keyless route refuse reactions because those routes do not commit the reaction identity.

A caller that resolved the conversation itself (the reaction consumer's anchor lookup) passes `expected_session_id` with the key. The scheduler refuses a key that already holds another session, and dispatch and the authority's admission refuse one that moves later, each with reason `session_mismatch` and no turn started. Omitting it pins the key's session at scheduling, as before.

A `/new` or `/resume` before dispatch refuses the turn. A reset withdraws queued reactions instead of moving them onto the new transcript. The admission transaction rejects a duplicate key for the same chat, even across a rebind while the original admission is retained. A restored reaction turn has gateway commands forced off, so slash text never reaches command handling.

## Upstream Findings

No upstream equivalent: upstream plugin injection does not persist producer provenance across durable admission.

## Verification

Run `scripts/run_tests.sh tests/gateway/test_reaction_effect_policy.py tests/tools/test_hosted_deny_by_default.py tests/gateway/test_plugin_message_injection.py tests/gateway/test_plugin_session_pin.py tests/agent/test_plugin_dependency_startup_warning.py`. The fork adds a context to `LoadedPlugin`. After a sync, exercise the first turn with a user plugin enabled so the dependency check reads the merged plugin state before deployment.

## Rollback and Retirement

Revert as one unit. No storage migration: the identity is an admission request id. Retire when upstream persists producer provenance and gates effect tools by it.

Contract tests: `tests/gateway/test_reaction_effect_policy.py`, `tests/gateway/test_plugin_session_pin.py`, `tests/agent/test_plugin_dependency_startup_warning.py`.
