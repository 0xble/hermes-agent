# Photo-burst vision pre-analysis

Load when changing gateway auto-image enrichment concurrency, or when auxiliary
`call_llm`/`async_call_llm` decide whether to contact a primary route another
caller has marked unhealthy. Fork patch identity: `photo-burst-vision`.

## Required Divergence

Gateway pre-analysis describes the images of one message concurrently, bounded
by `_VISION_PREANALYSIS_CONCURRENCY`, and keeps the descriptions in send order.
An auxiliary call whose resolved primary route (provider, endpoint and model)
carries an active unhealthy mark skips that route and starts at the recovery
ladder's fallback rung, for every task including async vision and `stream=True`
callers, which receive the fallback answer as stream chunks. The check repeats
before each same-provider transient retry, so a mark a sibling request writes
during backoff stops the retry. A named custom endpoint has 1 health identity
(`custom:<key>`) whether a task names it bare or prefixed. A skipped route is not
re-marked, so its window still ends. After it ends, exactly 1 request, the one
whose scope claimed the recovery probe, reaches the route.

## Provenance and Adoption

Read-only searches of `NousResearch/hermes-agent` pull requests and issues for
concurrent vision pre-analysis and unhealthy-route skipping found no equivalent
work. Evidence: one 6-photo Telegram message paid 2 transient retries per image
against a route marked unhealthy 40 s earlier, one image at a time, before the
agent started. Retire when upstream provides both behaviors. Rollback is a source
revert. Runtime deployment remains separately authorized.

Contract tests: `tests/gateway/test_vision_preprocess.py`, `tests/agent/test_auxiliary_custom_proxy_fallback.py`.
