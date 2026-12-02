# Kanban MCP startup

- **Patch identity:** `kanban-mcp-startup`.
- **Behavior:** Kanban workers continue after a short MCP startup wait. They register valid schemas without connecting, then start an MCP server on first use. On a cache miss, only one worker at a time probes that server and seeds the cache. Other servers and worker startups do not wait on that server or the profile-wide discovery lock. Explicit `lazy: false` remains eager. An explicit zero TTL still expires immediately.
- **Source surfaces:** `agent/managed_worker.py`, `tools/mcp_tool_discovery.py`, `tools/mcp_tool_loop.py`, `tools/mcp_tool_registration.py`, `tools/mcp_tool.py`, `tools/mcp_schema_cache.py`.
- **Upstream tracking:** [NousResearch/hermes-agent#43273](https://github.com/NousResearch/hermes-agent/issues/43273) tracks discovery latency. Preserve explicit TTLs when evaluating [#144558](https://github.com/NousResearch/hermes-agent/pull/144558), and retain the lazy reconnect and registration fixes from [#122821](https://github.com/NousResearch/hermes-agent/pull/122821) and [#158247](https://github.com/NousResearch/hermes-agent/pull/158247).
- **Focused regression:** `scripts/run_tests.sh tests/agent/test_managed_worker_mcp.py tests/tools/test_mcp_list_pagination.py tests/tools/test_mcp_schema_cache_ttl.py tests/tools/test_mcp_lazy_start.py`.
- **Retirement:** Remove the fork patch after upstream covers partial startup, lazy dispatch, and concurrent cold cache warmup. Recheck with a scratch profile and 24 simultaneous starts. Revert the patch as a unit if worker MCP availability regresses.
