# Reaction Turn Effect Policy

Fork patch identity: `reaction-turn-effect-policy`.

## Contract

A turn admitted from the `reaction-prompts` plugin through the durable session FIFO carries a committed producer identity in its admission row. The plugin names each reaction by its `seen:<sha256>` dedupe key as the injection correlation id, stored as `["plugin","reaction-prompts",<session_key>,"reaction-v1","seen:<sha256>"]`. Execution derives reaction origin from that row alone, never from prompt text or adapter metadata, so replay and restart keep it. Any row the reaction producer committed counts, including the older `["plugin","reaction-prompts",<session_key>,<uuid>]` shape queued before this policy. The managed-worker path refuses such a row because the worker process does not apply the policy.

Such a turn runs under `REACTION_TURN_ALLOWLIST` in `tools/hosted_tool_policy.py`: read, file, code, goal, loop, reminder, task and memory tools run. Every other tool, including unclassified, MCP, connector and plugin tools, and `skill_manage` (it deletes skill directories), is refused before its handler. `ToolRegistry.dispatch` also refuses an allowlisted name whose registered handler is not the built-in one, so an operator-approved plugin override is never trusted by name. `cronjob_manage` may only create or list a job whose output stays in this chat (`deliver` and `failure_deliver` omitted, `origin` or `local`). A shell or code tool can still reach the network, so a command-level send is a residual risk the name-level policy does not close. `goal_set`, `loop_set` and a reminder schedule later turns by design; those turns carry their own producer identity and are not reaction-origin.

At admission a reaction is refused without a valid dedupe key, without a session authority, or when the same key was already admitted for that session (reason `duplicate`). The keyed route pins the session the key names when the reaction is scheduled, so a `/new` or `/resume` before dispatch refuses it. The origin route checks for the authority inside the target profile's scope.

## Upstream Findings

No upstream equivalent: upstream plugin injection does not persist producer provenance across durable admission.

## Verification

Run `scripts/run_tests.sh tests/gateway/test_reaction_effect_policy.py tests/tools/test_hosted_deny_by_default.py tests/gateway/test_plugin_message_injection.py`.

## Rollback and Retirement

Revert as one unit. No storage migration: the identity is an admission request id. Retire when upstream persists producer provenance and gates effect tools by it.

Contract tests: `tests/gateway/test_reaction_effect_policy.py`.
