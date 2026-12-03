# Reaction Turn Effect Policy

Fork patch identity: `reaction-turn-effect-policy`.

## Contract

A turn admitted from the `reaction-prompts` plugin through the durable session FIFO carries a committed producer identity (the plugin names each reaction by its `seen:<sha256>` dedupe key as the injection correlation id; `["plugin","reaction-prompts",<session_key>,"reaction-v1","seen:<sha256>"]`) in its admission row. Execution derives reaction origin from that row alone, never from prompt text or adapter metadata, so replay and restart keep it. Such a turn runs under `REACTION_TURN_ALLOWLIST` in `tools/hosted_tool_policy.py`: read, file, code, goal, loop, reminder, task and memory tools run, and every other tool, including unclassified, MCP, connector and plugin tools, is refused before its handler. No tool the policy names as send, spend, booking, delete or delegation runs from a reaction turn. A shell or code tool can still reach the network, so a command-level send is a residual risk the name-level policy does not close. `goal_set`, `loop_set` and `cronjob_manage` schedule later turns by design (reminders and goals); those turns carry their own producer identity and are not reaction-origin. Stale-session, duplicate and reset-session injections are refused at admission.

## Upstream Findings

No upstream equivalent: upstream plugin injection does not persist producer provenance across durable admission.

## Verification

Run `scripts/run_tests.sh tests/gateway/test_reaction_effect_policy.py tests/tools/test_hosted_deny_by_default.py tests/gateway/test_plugin_message_injection.py`.

## Rollback and Retirement

Revert as one unit. No storage migration: the identity is an admission request id. Retire when upstream persists producer provenance and gates effect tools by it.

Contract tests: `tests/gateway/test_reaction_effect_policy.py`.
