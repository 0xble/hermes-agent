# Skill view dedup

- **Patch identity:** `skill-view-dedupe`
- **Contract tests:** `tests/tools/test_skill_view_dedup.py`
- **Behavior:** A repeat `skill_view` of the same skill file in the same task returns a short pointer instead of the full body when the earlier view is still in context. The digest covers the full view except the absolute install path, so a change to the body, linked files, dependency note or readiness returns the full view. `mark_context_loss_boundary` (compaction and committed pruning) forgets the task's served views, so the next view reloads in full. SKILL.md and each linked file are tracked separately, setup-needed views are never deduplicated, and tracked tasks and per-task entries are both bounded.
- **Surfaces:** `tools/skills_tool.py`, `tools/skills_tool_dedup.py`, and `agent/conversation_compression_boundary.py`.
- **Retirement:** Remove this patch and its focused tests when upstream deduplicates repeated skill views within a context generation.
- **Rollback:** Revert the commits carrying `Fork-Patch: skill-view-dedupe`.

## Fast repeat path and location-index refresh

A same-session repeat of an unchanged skill file is answered from a fingerprint taken before the
first view's read (`_note_fast_ctx`, `fast_skill_view_stub`), skipping resolve, read and render.
The fingerprint covers the disabled set, SKILL.md, the linked file, the skill and support dirs and a
30 s bucket. Inline-shell skills never take it, and the context-loss boundary clears it. The skill
location index serves an expired-TTL, unchanged-signature index stale while one background thread
rebuilds it, so no `skill_view` pays a synchronous rebuild.
