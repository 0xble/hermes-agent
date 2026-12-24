"""A reference to the saved definition survives large inputs and changing runtime output."""
import hashlib
import json

import pytest

from gateway import telegram_retire as retire
from gateway import telegram_retire_work as work
from gateway.telegram_retire_context import definition_digest, handoff_reference, stable_item
from tests.gateway.test_telegram_retire_work import mailbox as retirement_mailbox, runtime as retirement_runtime

runtime = retirement_runtime
mailbox = retirement_mailbox


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt_size", [200, 30000])
async def test_job_handoff_preserves_full_saved_definition_without_copying_it(runtime, mailbox, prompt_size):
    r = runtime
    prompt = "Preserve the full obligation. " * (prompt_size // 29 + 1)
    record = {"id": "3a127466598c", "name": "Daily Journal", "prompt": prompt,
              "schedule": {"kind": "cron", "expr": "0 8 * * *"},
              "repeat": {"times": 12, "completed": 8}, "until": "Journal is complete",
              "mode": "interval", "interval_seconds": 3600, "times": 12, "max_ticks": 20,
              "skills": ["writing"], "deliver": "telegram:101:17", "model": "test-model",
              "latest_execution": {"output": "Collected journal output " * 9000},
              "run_claim": {"token": "volatile"}, "ticks_fired": 8, "created_at": 123,
              "next_due_at": 456, "last_run_at": 789}
    assert len(json.dumps(record).encode()) > 219000
    item = {"id": "cron:" + record["id"], "kind": "cron",
            "title": record["name"], "record": record}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    r.state["handoffs"][item["id"]] = {"item": item, "destination": dest, "moved": False}
    await retire.save(r.runner, r.source, r.state)
    await work.receipt(r.runner, r.source, r.state, item, dest)
    [note] = mailbox.published
    assert "Collected journal output" not in note["text"] and prompt not in note["text"]
    assert "volatile" not in note["text"]
    reference = json.loads(note["text"].rsplit("\n", 1)[1])
    saved = await retire.load(r.runner, r.source)
    assert reference["state_key"] == retire.state_key(r.source)
    assert reference["handoff_generation"] == saved["generation"]
    full = saved["handoffs"][reference["item_id"]]["item"]
    assert full["record"]["prompt"] == prompt
    definition = stable_item(full)
    assert definition["record"]["repeat"] == {"times": 12}
    for field in ("schedule", "skills", "model", "max_ticks", "until"):
        assert definition["record"][field] == record[field]
    canonical = json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert reference["sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    record["latest_execution"]["output"] = "Changed result"
    record["ticks_fired"] += 1
    record["repeat"]["completed"] += 1
    await work.receipt(r.runner, r.source, r.state, item, dest)
    assert len(mailbox.published) == 1
    record["prompt"] += "A changed obligation"
    with pytest.raises(RuntimeError, match="native work reference"):
        await work.receipt(r.runner, r.source, r.state, item, dest)


@pytest.mark.asyncio
async def test_cron_inventory_ignores_execution_only_source_mentions(runtime, monkeypatch):
    from cron import jobs
    monkeypatch.setattr(jobs, "list_jobs", lambda **_: [{
        "id": "unrelated", "prompt": "Unrelated work", "deliver": "telegram:101:99",
        "latest_execution": {"output": "Old mention of hermes:default/old"}}])
    assert await work.inventory(runtime.runner, runtime.source, runtime.state) == []


@pytest.mark.parametrize("prompt", ["A normal definition", "\\\"\\n" * 6000, "متن" * 6000])
def test_handoff_reference_identifies_exact_authored_limits(runtime, prompt):
    r = runtime
    kind = "cron"
    item = {"id": "item", "kind": kind, "title": "Authored subject", "record": {
        "id": "job-id", "prompt": prompt, "goal": prompt,
        "schedule": {"kind": "interval", "seconds": 3600}, "times": 9, "until": "Done",
        "contract": {"constraints": "Never spend", "verification": "Exact evidence"},
        "revisions": [{"at": 123, "reason": "User requested", "user_quote": "Keep this exact limit"}],
        "latest_execution": {"output": "volatile"}, "turns_used": 4}}
    brief = handoff_reference(r.source, r.state, item)
    reference = json.loads(brief.rsplit("\n", 1)[1])
    assert prompt not in brief and "volatile" not in brief
    assert reference["sha256"] == definition_digest(item)
    item["record"]["contract"]["constraints"] = "Changed limit"
    assert reference["sha256"] != definition_digest(item)
