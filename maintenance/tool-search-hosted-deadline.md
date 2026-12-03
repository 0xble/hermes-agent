# Tool search hosted deadline

Load when changing how `tool_search` waits on the hosted connector search.

Fork patch identity: `tool-search-hosted-deadline`.

## Required behavior

`dispatch_tool_search` runs the hosted connector leg under `HOSTED_LEG_DEADLINE_SECONDS` (2.5 s). When the leg is slower, the search returns the local catalog hits plus the connectors-unavailable hint instead of waiting for the 30 s client timeout. Each search logs `tool_search stages_ms: catalog=.. hosted=.. rank=.. total_ms=..` so slow calls can be attributed to a stage.

## Verification and retirement

Run `scripts/run_tests.sh tests/tools/test_tool_search_hosted_deadline.py tests/tools/test_tool_search.py tests/tools/test_tool_search_multiquery.py`.

Upstream has no deadline on this leg (checked 2026-12-02, `SEARCH_TIMEOUT_SECONDS = 30.0`). Retire this patch when upstream bounds the hosted leg or splits it from local results.

Contract tests: `tests/tools/test_tool_search_hosted_deadline.py`.
