# Compaction off the reply path

Load this unit when changing preflight compaction admission, `compression.prepare_ahead`, or the pre-API compression gate in `agent/turn_preflight.py`.

## Required behavior

With `compression.prepare_ahead` enabled, a request below 60% of the model window can proceed without waiting for a summary. Hermes first checks that the summarizer can handle the context. Until that check succeeds, compaction runs inline so Hermes can report a stalled summarizer before the provider lowers the available window.

Hermes defers compaction at turn start, before an API call and after tool use only if a summary is in progress or the turn-end pass can start one. `PreparedCompaction.will_prepare` applies the same checks as `maybe_prepare` at the size of the request. The next compaction uses the completed summary.

Provider overflow, hard window limits, a request at or above 60%, a ready summary and any condition that prevents background preparation keep compaction inline. These include fallback streaks, missing usage, failure cooldowns, micro-compaction, native Codex compaction and memory-provider context. Cron, subagent and one-shot sessions also compact inline.

If the provider reports missing or stale usage, the turn-end pass uses the request size recorded at deferral. If that pass cannot start, the next compaction runs inline during the failure backoff. With `prepare_ahead` disabled, the default, behavior is unchanged.

## Provenance and patches

Fork patch identity: `compaction-off-reply-path`.

Incident #7732: session 20261026_122312_92913c19 on 2026-12-12 at 15:11:54 PT compacted ~240,436 request tokens on a 1,000,000-token window inline. That compaction held API dispatch until 402.6 s after the message (startup 401.4 s), and the first reply arrived at 456.2 s. No upstream issue or PR covers inline preflight compaction latency on a fitting request.

## Verification

`scripts/run_tests.sh tests/agent/test_preflight_compaction_off_reply_path.py tests/agent/test_prepared_compaction.py tests/agent/test_preflight_compression_pool_saturation.py`

## Retirement and rollback

Retire when upstream compacts after the reply, or admits preflight compaction only when the request does not fit. Revert the commit carrying this identity to roll back. There is no state migration. The behavior needs `compression.prepare_ahead: true`.

Contract tests: `tests/agent/test_preflight_compaction_off_reply_path.py`.
