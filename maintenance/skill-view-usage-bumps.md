# Skill view usage bumps

Fork patch identity: `skill-view-usage-bumps`.
Contract tests: `tests/tools/test_skill_usage.py`, `tests/tools/test_skills_tool.py`.

## Current contract

`skill_view` returns the skill text without waiting on `.usage.json`. The view and use bumps
(`bump_view`, `bump_use`) are queued by `record_view_async` and applied in order by one daemon
worker, under the same cross-process flock as before. The caller's context is copied so incognito
scoping still gates the write. Sidecar readers (`get_record`, `curated_report`, `usage_report`,
`unmanaged_report`) and process exit call `flush_pending_bumps`, so curator counts stay exact.
Bumps slower than 2 s and `skill_view` read stages slower than 2 s log a warning with the stage
name, so stalls can be attributed from `agent.log`.

## Provenance

Upstream NousResearch/hermes-agent has no async or fire-and-forget design. Open PR #89740 bounds
the lock wait but still blocks the return path, and is complementary.

## Retirement

Remove when upstream records skill usage off the tool return path.

## Rollback

Revert the commit carrying `Fork-Patch: skill-view-usage-bumps`.
