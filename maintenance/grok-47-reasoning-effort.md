# Grok 4.7 support

Fork patch identity: `grok-47-reasoning-effort`.

Grok 4.7 uses its 500K context window rather than the previously cached 256K
fallback. The native xAI Responses request preserves explicit effort from low
through xhigh without applying Grok 4.6 priority routing to Grok 4.7.

The metadata is a scoped backport of [upstream `59ba55cfe`](https://github.com/NousResearch/hermes-agent/commit/59ba55cfe).
[Upstream PR #121814](https://github.com/NousResearch/hermes-agent/pull/121814)
covers the effort behavior. Retire the fork patch once a released upstream
revision includes both behaviors and passes the same regressions.

Contract tests: `tests/agent/model_metadata/test_grok_context.py`, `tests/agent/transports/codex_transport/test_grok_effort.py`.
If the model migration ran, restore the previous working model pins before
reverting the isolated changes carrying this patch identity.