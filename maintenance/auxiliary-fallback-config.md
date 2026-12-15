# Auxiliary Fallback Configuration

Fork patch identity: `auxiliary-fallback-config`

## Contract

The runtime already consumes `auxiliary.<task>.fallback_chain`. Declare an
inert empty-list default for shared side-LLM tasks, maintenance, and title
generation so the config CLI recognizes their valid paths. `auxiliary.review`
is a delegation subagent, not an auxiliary side-LLM consumer. It passes an
explicit `fallback_chain` (including `[]`) to delegation as `fallback_providers`.
Background review binds its own chain to its agent, not to other cache-parity
forks. MoA never takes part in either configured review chain: a MoA review primary
keeps no chain, and MoA entries are dropped, because advisor spend is billed
outside the usage-bearing response and the review budget could admit a spare
too early. Same-model background review keeps the parent's reasoning for cache
parity. Native Responses and Messages adapters translate the custom profile's
`reasoning_effort` when no native reasoning configuration takes precedence.

Run `scripts/run_tests.sh tests/agent/test_review_failover.py tests/agent/test_auxiliary_proxy_effort.py`
to verify provider switching, empty chains, credential isolation and native effort.
Retire these bindings when upstream passes both tests without the patch.

For a review policy without its own primary, omitting `fallback_chain` preserves
the delegation route’s chain. An explicit `[]` disables it. Config check and
migration must not backfill these fields into a sparse current-version file.
Unrelated config saves preserve authored `model_aliases` and bare alias references.
The old preset reference-restoration path and its exclusive tests are retired
with [model presets](model-presets.md). Current consumers use upstream configuration.

## Verification And Retirement

Run `tests/hermes_cli/test_auxiliary_fallback_config.py`, the config CLI suites,
`tests/agent/test_auxiliary_client.py`, and
`tests/hermes_cli/test_model_alias_migration.py`. Exercise actual config
set/readback without unknown-key warnings and sparse-config preservation.

Upstream proposal: NousResearch/hermes-agent#122364. Retire when upstream
registers these runtime-read keys with equivalent sparse-config and authored-alias
round-trip behavior. Revert commits carrying this patch identity to roll back.

Contract tests: `tests/hermes_cli/test_auxiliary_fallback_config.py`, `tests/agent/test_auxiliary_client.py`, `tests/hermes_cli/test_model_alias_migration.py`.
