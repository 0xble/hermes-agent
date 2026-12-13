# Compaction off the reply path

Load this unit when changing preflight compaction admission, `compression.prepare_ahead`, or the pre-API compression gate in `agent/turn_preflight.py`.

## Required behavior

With `compression.prepare_ahead` on, a request under 60% of the model window skips the inline pre-API, turn-start and post-tool compaction and goes to the provider while a summary is being written or the turn's end will start one (`PreparedCompaction.will_prepare`, which applies the same gates as `maybe_prepare`, read at the request's size). The turn-end pass then writes the summary and the next compaction splices it. The reply never waits on the summary model.

Compaction stays inline for provider-proven overflow, hard-window preflight, a request at or above 60% of the window, a ready summary (it splices at once), any state where no background pass would start (fallback streak, awaiting real usage, failure cooldown, micro-compact, codex native compaction, memory-provider context), and cron, subagent and one-shot sessions. The turn-end pass reads the size the request deferred at when the provider's usage is missing or stale. A deferral whose turn-end pass does not start, for any reason including an error, returns the next compaction to inline for the failed-pass backoff. A summary that keeps failing lets the request grow past 60%, where inline compaction resumes. With `prepare_ahead` off (the default) nothing changes.

## Provenance and patches

Fork patch identity: `compaction-off-reply-path`.

Incident #7732: session 20261026_122312_92913c19 on 2026-12-12 at 15:11:54 PT compacted ~240,436 request tokens on a 1,000,000-token window inline. The claude-proxy summary call timed out at 300s, the kimi-k3.1-pro fallback ran 380s (`aux_call_duration_ms=380291`), and the reply started 6.5 minutes after the message. No upstream issue or PR covers inline preflight compaction latency on a fitting request.

## Verification

`scripts/run_tests.sh tests/agent/test_preflight_compaction_off_reply_path.py tests/agent/test_prepared_compaction.py tests/agent/test_preflight_compression_pool_saturation.py`

## Retirement and rollback

Retire when upstream compacts after the reply, or admits preflight compaction only when the request does not fit. Revert the commit carrying this identity to roll back. There is no state migration. The behavior needs `compression.prepare_ahead: true`.

Contract tests: `tests/agent/test_preflight_compaction_off_reply_path.py`.
