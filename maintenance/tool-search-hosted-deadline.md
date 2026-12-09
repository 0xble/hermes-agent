# Tool search hosted deadline

Load when changing how `tool_search` waits on the hosted connector search.

Fork patch identity: `tool-search-hosted-deadline`.

## Required behavior

`dispatch_tool_search` starts the hosted connector leg on a daemon worker before it builds the local catalog, then waits at most `HOSTED_LEG_DEADLINE_SECONDS` (1.5 s) from the start of the search. When the leg is slower, the search returns the local catalog hits plus the connectors-unavailable hint instead of waiting for the 30 s client timeout. A healthy hosted search measured 0.6-1.3 s round trip on 2026-12-03, so a tighter cap would drop real results.

`tools/connectors/search_gate.py` skips the real gateway leg in 2 cases:

1. No hosted app is connected. The count comes from the connector list, is kept per profile for 5 min, and is refreshed by any `manage_connections` status read. Any hosted `manage_connections` action, and any app that finishes connecting, forgets it, so the next search reads it again. An unknown count never skips.
2. The last real search returned `unreachable` or ran past the deadline. The search is skipped for 5 min and reports the unavailable hint. The first search after the cooldown probes again.

Each search logs `tool_search stages_ms: catalog=.. hosted=.. rank=.. total_ms=.. hosted_failure=.. hosted_skip=..`. `hosted` is the extra wait after the local catalog was built.

## Verification and retirement

Run `scripts/run_tests.sh tests/tools/test_tool_search_hosted_gate.py tests/tools/test_tool_search_hosted_deadline.py tests/tools/test_connector_bridge_wiring.py tests/tools/test_tool_search.py`.

Upstream has no deadline or gate on this leg (checked 2026-12-03, `SEARCH_TIMEOUT_SECONDS = 30.0`, `tools/deferral.py` calls `connector_entries_by_group` inline). Retire this patch when upstream bounds the hosted leg or skips it for accounts with no connected app.

Contract tests: `tests/tools/test_tool_search_hosted_deadline.py`, `tests/tools/test_tool_search_hosted_gate.py`.
