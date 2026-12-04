# Reaction Turn Effect Policy

Fork patch identity: `reaction-turn-effect-policy`.

## Contract

A turn admitted from the `reaction-prompts` plugin through the durable session FIFO carries a committed producer identity in its admission row. The plugin names each reaction by its `seen:<sha256>` dedupe key as the injection correlation id, stored as `["plugin","reaction-prompts",<session_key>,"reaction-v1","seen:<sha256>"]`. Execution derives reaction origin from that row alone, never from prompt text or adapter metadata, so replay and restart keep it. Any row the reaction producer committed counts, including the older `["plugin","reaction-prompts",<session_key>,<uuid>]` shape queued before this policy. The managed-worker path refuses such a row because the worker process does not apply the policy.

Such a turn runs under `REACTION_TURN_ALLOWLIST` in `tools/hosted_tool_policy.py`: read, file, code, goal, loop, reminder, task and memory tools run. Every other tool, including unclassified, MCP, connector and plugin tools, and `skill_manage` (it deletes skill directories), is refused before its handler. `patch` in V4A mode may edit but never delete or move a file. The policy applies at dispatch only, so the cached tool list and cached agents stay whole for the next human turn. `ToolRegistry.dispatch` also refuses an allowlisted name unless a shipped `tools.*` module registered it, so an operator-approved plugin override is never trusted by name, even one reusing a shipped handler. The agent loop refuses a name a memory provider or context engine serves, since that runs instead of the classified built-in. `memory` may only add: a remove or patch, alone or in a batch, is refused before anything commits. `cronjob_manage` may only create or list a job whose output stays in this chat (`deliver` and `failure_deliver` omitted, `origin` or `local`), with no `script`, `no_agent` or monitor, since those run host code on every fire. A shell or code tool can still reach the network, so a command-level send is a residual risk the name-level policy does not close. `goal_set`, `loop_set` and a reminder schedule later turns by design; those turns carry their own producer identity and are not reaction-origin.

A `reaction-prompts` injection is accepted only from that plugin's own `PluginContext.inject_message` on the keyed gateway route, which pins the session the key names when the reaction is scheduled. The CLI queue, the TUI host, the origin route and the keyless route all refuse it, because none of them commits a reaction identity and the turn would otherwise run as ordinary input. `injecting_as("reaction-prompts")` raises unless that plugin's own `inject_message` is running, so another plugin cannot be attributed to it. A `/new` or `/resume` before dispatch refuses the turn, and a reset after admission cancels the queued reaction instead of moving it onto the fresh transcript. At admission a reaction is refused without a valid dedupe key, without a session authority, or when the same key was already admitted for that chat key (reason `duplicate`), including after the key was rebound to a new conversation. The duplicate check is decided inside the admission transaction, so 2 concurrent deliveries of the same reaction admit 1 row and report the other as `duplicate`. A restored reaction turn has gateway commands forced off, so slash text never reaches command handling.

## Upstream Findings

No upstream equivalent: upstream plugin injection does not persist producer provenance across durable admission.

## Verification

Run `scripts/run_tests.sh tests/gateway/test_reaction_effect_policy.py tests/tools/test_hosted_deny_by_default.py tests/gateway/test_plugin_message_injection.py`.

## Rollback and Retirement

Revert as one unit. No storage migration: the identity is an admission request id. Retire when upstream persists producer provenance and gates effect tools by it.

Contract tests: `tests/gateway/test_reaction_effect_policy.py`.
