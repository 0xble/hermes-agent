# Compaction off the reply path

Load this unit when changing preflight compaction admission, `compression.prepare_ahead`, or the pre-API compression gate in `agent/turn_preflight.py`.

## Required behavior

With `compression.prepare_ahead` on, a request under 60% of the model window and no ready summary skips the inline pre-API compaction and goes to the provider. The turn-end pass then writes the summary, and the next compaction splices it. The reply never waits on the summary model.

Compaction stays inline for provider-proven overflow, hard-window preflight, a request at or above 60% of the window, memory-provider context, and cron, subagent and one-shot sessions (their turn-end pass never runs). A summary that keeps failing lets the request grow past the 60% ratio, where the inline compaction resumes.

## Provenance and patches

Fork patch identity: `compaction-off-reply-path`.

Incident #7732: session 20261026_122312_92913c19 on 2026-12-12 at 15:11:54 PT compacted ~240,436 request tokens on a 1,000,000-token window inline. The claude-proxy summary call timed out at 300s, the kimi-k3.1-pro fallback ran 380s (`aux_call_duration_ms=380291`), and the reply started 6.5 minutes after the message. No upstream issue or PR covers inline preflight compaction latency on a fitting request.

## Verification

`scripts/run_tests.sh tests/agent/test_preflight_compaction_off_reply_path.py tests/agent/test_prepared_compaction.py tests/agent/test_preflight_compression_pool_saturation.py`

## Retirement and rollback

Retire when upstream compacts after the reply, or admits preflight compaction only when the request does not fit. Revert the commit carrying this identity to roll back. There is no state migration or configuration change.

Contract tests: `tests/agent/test_preflight_compaction_off_reply_path.py`.
