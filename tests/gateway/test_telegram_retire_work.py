"""Retirement discovers every native owner and moves authoritative routes, not just briefs."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.platforms.base import SendResult
from gateway import telegram_retire as retire
from gateway import telegram_retire_work as work
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    db = open_persistence(profile_scope(home=tmp_path))
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="101", thread_id="17", chat_type="dm", user_id="101")
    seed_session(db, "old", "telegram")
    adapter = SimpleNamespace(send=AsyncMock(return_value=SendResult(success=True, message_id="19",
                                                                    raw_response={"requested_thread_id": "17"})))
    runner = SimpleNamespace(persistence=db, _resolve_profile_home_for_source=lambda _: tmp_path,
                             _session_key_for_source=lambda s: "old-key" if s.thread_id == "17" else "next-key",
                             _delivery_adapter_for=lambda _: adapter,
                             _plugin_injection_authorized=lambda *args, **kwargs: True,
                             session_store=SimpleNamespace(peek_session_id=lambda key: "old" if key == "old-key" else "next"))
    state = {"generation": "gen", "phase": "pending", "session_id": "old", "session_key": "old-key",
             "target": "", "handoffs": {}, "reason": "Current work is finished."}
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=()))
    monkeypatch.setattr(work, "consumer_problem", lambda home: None)  # a loaded, draining plugin
    from cron import jobs
    import agent.subagents.background as delegation
    from terminal_backends.process_registry import process_registry
    monkeypatch.setattr(jobs, "list_jobs", lambda **_: [])
    monkeypatch.setattr(delegation, "retirement_inventory", lambda *_: [])
    monkeypatch.setattr(process_registry, "list_sessions", lambda **_: [])
    yield SimpleNamespace(runner=runner, source=source, state=state, db=db, adapter=adapter)
    db.close()


@pytest.fixture
def mailbox(monkeypatch):
    """The session-relay mailbox as the gateway's drainer answers it: one receipt per note id."""
    box = SimpleNamespace(published=[], reads=[], status="delivered", override={})

    async def publish(_runner, _source, request):
        box.published.append(dict(request))

    async def read(_runner, _source, rid, wait):
        box.reads.append((rid, wait))
        if box.status is None:
            return None
        request = next(p for p in box.published if p["id"] == rid)
        return {"id": rid, "target": request["target"], "status": box.status,
                "resolved_session": "next", "session_key": "next-key", **box.override}

    monkeypatch.setattr(work, "publish_note", publish)
    monkeypatch.setattr(work, "read_receipt", read)
    return box


@pytest.mark.asyncio
async def test_inventory_exact_routes_all_native_stores(runtime, monkeypatch):
    r = runtime
    from cron import jobs
    import agent.subagents.background as delegation
    from terminal_backends.process_registry import process_registry
    r.db.state_meta.set("goal:old", json.dumps({"status": "active", "goal": "Maintain Service"}))
    r.db.state_meta.set("loop:old", json.dumps({"status": "paused", "prompt": "Watch Service"}))
    monkeypatch.setattr(jobs, "list_jobs", lambda **_: [
        {"id": "owned", "enabled": True, "deliver": "telegram:101:17"},
        {"id": "list", "enabled": False, "deliver": ["telegram:101:17", "telegram:101:19"]},
        {"id": "prefix", "deliver": "telegram:101:170", "prompt": "To hermes:default/old-followup"},
        {"id": "recoverable", "state": "error", "schedule": {"kind": "interval"}, "deliver": "telegram:101:17"},
        {"id": "attach", "attach_to_session": "old"},
        {"id": "origin", "origin": {"platform": "telegram", "chat_id": "101", "thread_id": "17"}},
    ])
    # Use the real registry filter: list_sessions(session_key=...) never returns
    # another topic, and its public records intentionally omit session_key.
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    registry = ProcessRegistry()
    registry._running = {
        "proc1": ProcessSession(id="proc1", command="build", owner_task_id="old", session_key="old-key"),
        "proc2": ProcessSession(id="proc2", command="unrelated", owner_task_id="other", session_key="other-key"),
    }
    monkeypatch.setattr(process_registry, "list_sessions", registry.list_sessions)
    monkeypatch.setattr(delegation, "retirement_inventory", lambda *_: [{"delegation_id": "d1", "goal": "Build Service"}])
    items = await work.inventory(r.runner, r.source, r.state)
    assert {item["id"] for item in items} == {
        "cron:owned", "cron:list", "cron:attach", "cron:origin", "cron:recoverable", "process:proc1", "delegation:d1"}


@pytest.mark.asyncio
async def test_cron_session_addresses_are_matched_in_authored_text(runtime, monkeypatch):
    from cron import jobs

    prompt = {"id": "prompt", "prompt": "Report to:\nhermes:default/old\tand keep hermes:default/old-followup"}
    nested = {"id": "nested", "gates": [{"description": "Report to：hermes:default/old"}]}
    monkeypatch.setattr(jobs, "list_jobs", lambda **_: [prompt, nested])
    items = await work.inventory(runtime.runner, runtime.source, runtime.state)
    assert {item["id"] for item in items} == {"cron:prompt", "cron:nested"}

    dest = {"thread_id": "18", "session_id": "next"}
    updates = work._cron_routes(runtime.source, "old", dest, prompt)
    assert updates["prompt"] == "Report to:\nhermes:default/next\tand keep hermes:default/old-followup"
    with pytest.raises(RuntimeError, match="unsupported embedded destination"):
        work._cron_routes(runtime.source, "old", dest, nested)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,expected,error", [
    (b'[]', [], None),
    (b'[{"id":"t1"}]', [{"id": "t1"}], None),
    (b'{"data":[{"id":"t1"}]}', [{"id": "t1"}], None),
    (b'{"id":"r1","status":"delivered"}', {"id": "r1", "status": "delivered"}, None),
    (b'{"error":{"message":"unavailable"}}', None, "unavailable"),
])
async def test_cli_parses_raw_subprocess_json(runtime, monkeypatch, tmp_path, raw, expected, error):
    from terminal_backends import local
    r = runtime
    r.runner._resolve_profile_home_for_source = lambda _: tmp_path
    monkeypatch.setattr(local, "served_profile_child_env", lambda **_: {"HERMES_HOME": str(tmp_path)})
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("/fake/telegram",)))
    process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(raw, b"")))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(work.asyncio, "create_subprocess_exec", spawn)
    if error:
        with pytest.raises(RuntimeError, match=error):
            await work.cli(r.runner, r.source, "telegram", "--agent", "topic", "list")
    else:
        assert await work.cli(r.runner, r.source, "telegram", "--agent", "topic", "list") == expected
    assert spawn.await_args.args == ("/fake/telegram", "--agent", "topic", "list")
    assert spawn.await_args.kwargs["env"]["HERMES_SESSION_ID"] == "old"
    assert spawn.await_args.kwargs["env"]["HERMES_HOME"] == str(tmp_path)


@pytest.mark.asyncio
async def test_done_goal_not_open_work(runtime):
    runtime.db.state_meta.set("goal:old", json.dumps({"status": "done", "goal": "Finished"}))
    assert await work.inventory(runtime.runner, runtime.source, runtime.state) == []


@pytest.mark.asyncio
async def test_obvious_owner_moves_and_unknown_owner_gets_one_internal_preparation(runtime, monkeypatch):
    r = runtime
    r.state["owners"] = {"cron:watch": "Service Operations"}
    known = {"id": "cron:watch", "kind": "cron", "title": "Service Operations"}
    unknown = {"id": "delegation:x", "kind": "delegation", "title": "Unclear work"}
    remaining = [known, unknown]
    monkeypatch.setattr(work, "inventory", AsyncMock(side_effect=lambda *_: list(remaining)))
    async def destination(*args):
        if args[-1] == known["title"]:
            return {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
        raise ValueError("unclear")
    monkeypatch.setattr(work, "destination", destination)
    async def admit(event):
        event._gateway_accepted = True
    r.adapter.handle_message = AsyncMock(side_effect=admit)
    sent = AsyncMock(return_value={"receipt_id": "r1", "address": "hermes:default/next"})
    monkeypatch.setattr(work, "receipt", sent)
    async def transfer(*args):
        remaining.remove(args[-2])
    monkeypatch.setattr(work, "transfer", transfer)
    assert not await work.prepare(r.runner, r.source, r.state)
    assert r.state["handoffs"]["cron:watch"]["moved"]
    r.adapter.send.assert_not_awaited()
    event = r.adapter.handle_message.await_args.args[0]
    assert event.internal and event.reply_expected is False
    assert event.metadata["retirement_generation"] == "gen"
    assert "delegation:x" in event.text
    assert not await work.prepare(r.runner, r.source, r.state)
    assert r.adapter.handle_message.await_count == 1
    assert sent.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["process", "cron"])
async def test_unchanged_live_work_does_not_repeat_preparation(runtime, monkeypatch, kind):
    from cron import jobs
    from terminal_backends.process_registry import process_registry

    r = runtime
    samples = iter(range(3))

    def live_records(**_):
        sample = next(samples)
        if kind == "process":
            return [{"session_id": "worker", "command": "watch service", "status": "running",
                     "owner_task_id": "old", "uptime_seconds": sample,
                     "output_preview": f"Health check {sample}"}]
        return [{"id": "watch", "name": "Service Watch", "enabled": True,
                 "deliver": "telegram:101:17", "last_run": sample, "next_run": sample + 1}]

    if kind == "process":
        monkeypatch.setattr(process_registry, "list_sessions", live_records)
    else:
        monkeypatch.setattr(jobs, "list_jobs", live_records)

    async def admit(event):
        event._gateway_accepted = True

    r.adapter.handle_message = AsyncMock(side_effect=admit)
    await retire.save(r.runner, r.source, r.state)
    for _ in range(3):
        state = await retire.load(r.runner, r.source)
        assert state is not None
        assert not await work.prepare(r.runner, r.source, state)
    assert r.adapter.handle_message.await_count == 1
    waiting = await retire.load(r.runner, r.source)
    assert waiting is not None and waiting["phase"] == "waiting"
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_handoff_reconciles_even_when_item_no_longer_in_inventory(runtime, monkeypatch):
    r = runtime
    item = {"id": "process:p1", "kind": "process", "record": {"session_id": "p1"}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    r.state["handoffs"] = {item["id"]: {"item": item, "destination": dest, "moved": False}}
    monkeypatch.setattr(work, "inventory", AsyncMock(return_value=[]))
    receipt = AsyncMock(side_effect=[RuntimeError("not delivered"), {"receipt_id": "r1"}])
    transfer = AsyncMock()
    monkeypatch.setattr(work, "receipt", receipt)
    monkeypatch.setattr(work, "transfer", transfer)
    with pytest.raises(RuntimeError, match="not delivered"):
        await work.prepare(r.runner, r.source, r.state)
    transfer.assert_not_awaited()
    assert await work.prepare(r.runner, r.source, r.state)
    transfer.assert_awaited_once()
    assert r.state["handoffs"][item["id"]]["moved"]


@pytest.mark.asyncio
async def test_merge_hands_context_over_even_without_open_items_and_reuses_its_receipt(runtime, monkeypatch):
    r = runtime
    r.state["target"] = "Service Operations"
    r.state["context"] = "The service is live. Preserve its standing uptime limit and next maintenance action."
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "19", "title": "Service Operations"}
    monkeypatch.setattr(work, "destination", AsyncMock(return_value=dest))
    monkeypatch.setattr(work, "inventory", AsyncMock(return_value=[]))
    sent = AsyncMock(return_value={"receipt_id": "context-proof"})
    moved = AsyncMock()
    monkeypatch.setattr(work, "receipt", sent)
    monkeypatch.setattr(work, "transfer", moved)
    assert await work.prepare(r.runner, r.source, r.state)
    assert r.state["merge_destination"] == dest
    context = sent.await_args.args[3]
    assert context["kind"] == "context" and context["record"]["source_session"] == "old"
    assert context["record"]["reason"] == r.state["reason"]
    assert context["record"]["summary"] == r.state["context"]
    assert await work.prepare(r.runner, r.source, r.state)
    sent.assert_awaited_once()
    moved.assert_awaited_once()
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", ["pending", "unconfirmed", None])
@pytest.mark.parametrize("outcome", ["delivered", "refused", "wrong_target", "wrong_id"])
async def test_pending_retirement_rechecks_same_receipt_on_resume(runtime, monkeypatch, mailbox, pending, outcome):
    r = runtime
    r.runner._is_session_running = lambda _: False
    r.runner.session_store.unbind_session = MagicMock(return_value=True)
    r.adapter._bot = SimpleNamespace(delete_forum_topic=AsyncMock(return_value=True),
                                     get_me=AsyncMock(return_value=SimpleNamespace(username="HermesBot")),
                                     send_message=AsyncMock())
    r.adapter._session_tasks = {}

    @asynccontextmanager
    async def scope(_source):
        yield

    r.runner._async_profile_scope_for_source = scope
    monkeypatch.setattr(retire, "_has_telegram_cli", lambda: True)
    monkeypatch.setattr(work, "inventory", AsyncMock(return_value=[]))
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18", "title": "Service Operations"}
    monkeypatch.setattr(work, "destination", AsyncMock(return_value=dest))
    mailbox.status = pending

    async def command(_runner, _source, *args, **kwargs):
        assert args == ("telegram", "--agent", "topic", "list", "@HermesBot", "--id", "17")
        return [] if r.adapter._bot.delete_forum_topic.await_count else [{"id": 17}]

    monkeypatch.setattr(work, "cli", command)
    await retire.request(r.runner, r.source, target=dest["title"], reason="Merge service ownership.",
                         context="Keep the existing uptime limit.")
    await retire.advance(r.runner, r.source)
    state = await retire.load(r.runner, r.source)
    assert state["phase"] == "pending"
    assert state["source"] == r.source.to_dict()
    # A pre-sync retirement may include non-init dataclass fields.
    state["source"]["_transport_adapter_ref"] = None
    await retire.save(r.runner, r.source, state)
    assert state["handoffs"]["context:next"]["receipt_id"] == mailbox.published[0]["id"]
    assert not state["handoffs"]["context:next"]["moved"]
    r.adapter.send.assert_not_awaited()
    r.adapter._bot.delete_forum_topic.assert_not_awaited()

    # A later housekeeping tick and an explicit retry recover from stored state,
    # never by issuing another non-idempotent send to the busy target.
    await retire.resume_all(r.runner)
    retry = await retire.request(r.runner, r.source)
    assert retry["generation"] == state["generation"]
    assert (await retire.load(r.runner, r.source))["phase"] == "pending"
    r.adapter.send.assert_not_awaited()
    mailbox.status = outcome
    if outcome == "wrong_target":
        mailbox.status, mailbox.override = "delivered", {"target": "hermes:default/other"}
    elif outcome == "wrong_id":
        mailbox.status, mailbox.override = "delivered", {"id": "other"}
    await retire.resume_all(r.runner)
    state = await retire.load(r.runner, r.source)
    assert len(mailbox.published) == 1 and len(mailbox.reads) == 3
    assert {wait for _, wait in mailbox.reads} == {work.RELAY_CONFIRM_WAIT}
    if outcome == "delivered":
        assert state["phase"] == "done"
        assert state["handoffs"]["context:next"]["moved"]
        r.adapter._bot.delete_forum_topic.assert_awaited_once()
    else:
        assert state["phase"] == "failed"
        assert not state["handoffs"]["context:next"]["moved"]
        r.adapter._bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_context_settlement_carries_the_summary_without_inventing_a_ledger_obligation(runtime, monkeypatch, mailbox):
    r = runtime
    summary = "Service is live. The uptime limit and maintenance owner remain unchanged."
    item = {"id": "context:next", "kind": "context", "record": {"source_session": "old", "summary": summary}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "19"}
    mocked = AsyncMock(side_effect=AssertionError("no CLI call"))
    monkeypatch.setattr(work, "cli", mocked)
    result = await work.receipt(r.runner, r.source, r.state, item, dest)
    [note] = mailbox.published
    assert note["fyi"] is True and "task_id" not in note
    assert summary in note["text"] and '"source_session": "old"' in note["text"]
    assert note["target"] == "hermes:default/next" and note["sender"] == "hermes:default/old"
    assert note["id"] == work.note_id(work.handoff_key(r.state, item), note["text"])
    assert result["receipt_id"] == note["id"] and len(mailbox.reads) == 1 and not mocked.await_count


@pytest.mark.asyncio
async def test_preparation_records_owners_but_cannot_rearm_a_cancelled_generation(runtime):
    r = runtime
    await retire.save(r.runner, r.source, r.state)
    result = await retire.request(r.runner, r.source, owners={"cron:watch": "Service Operations", "goal": "Stale Owner"},
                                 reason="Service Operations owns the continuing service.", generation="gen")
    state = await retire.load(r.runner, r.source)
    assert state["owners"] == {"cron:watch": "Service Operations"}
    assert result["generation"] != "gen"
    await retire.request(r.runner, r.source, cancel=True)
    with pytest.raises(ValueError, match="superseded"):
        await retire.request(r.runner, r.source, target="Service Operations", reason="Old preparation",
                             generation=result["generation"])
    assert (await retire.load(r.runner, r.source))["phase"] == "cancelled"


@pytest.mark.asyncio
async def test_cron_moves_origin_delivery_failure_and_attach_with_exact_readback(runtime, monkeypatch):
    from cron import jobs
    r = runtime
    job = {"id": "cron1", "origin": {"chat_id": "101", "thread_id": "17", "platform": "telegram"},
           "deliver": ["telegram:101:17", "telegram:101:170"], "failure_deliver": "telegram:101:17",
           "attach_to_session": "old", "prompt": "Report to hermes:default/old, keep hermes:default/old-followup"}
    def update(_, updates):
        job.update(updates)
    monkeypatch.setattr(jobs, "get_job", lambda _: dict(job))
    monkeypatch.setattr(jobs, "update_job", update)
    item = {"kind": "cron", "id": "cron:cron1", "record": dict(job)}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    await work.transfer(r.runner, r.source, r.state, item, dest)
    assert job["origin"]["thread_id"] == "18"
    assert job["deliver"] == ["telegram:101:18", "telegram:101:170"]
    assert job["failure_deliver"] == "telegram:101:18"
    assert job["attach_to_session"] == "next"
    assert job["prompt"] == "Report to hermes:default/next, keep hermes:default/old-followup"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,override", [
    ("pending", {}),
    ("unconfirmed", {}),
    (None, {}),
    ("refused", {"reason": "target_unknown"}),
    ("delivered", {"target": "hermes:default/wrong"}),
    ("delivered", {"id": "wrong"}),
    ("delivered", {"resolved_session": "someone-else"}),
    ("delivered", {"session_key": "someone-else"}),
])
async def test_receipt_requires_transcript_readback_before_moving(runtime, monkeypatch, mailbox, status, override):
    r = runtime
    mailbox.status, mailbox.override = status, override
    item = {"id": "process:p1", "kind": "process", "record": {"session_id": "p1"}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    handoff = {"item": item, "destination": dest, "moved": False}
    r.state["handoffs"][item["id"]] = handoff
    transfer = AsyncMock()
    monkeypatch.setattr(work, "transfer", transfer)
    with pytest.raises(RuntimeError, match="not confirmed"):
        await work.settle_handoffs(r.runner, r.source, r.state)
    transfer.assert_not_awaited()
    assert not handoff["moved"]


@pytest.mark.asyncio
async def test_receipt_accepts_a_delivered_mailbox_receipt(runtime, mailbox):
    r = runtime
    target = "hermes:default/next"
    item = {"id": "process:p1", "kind": "process", "record": {"session_id": "p1"}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    result = await work.receipt(r.runner, r.source, r.state, item, dest)
    [note] = mailbox.published
    assert note["fyi"] and note["target"] == target
    assert result["receipt_id"] == note["id"] and result["address"] == target
    # A note is often pending until the target's next turn, so the read waits a bounded time.
    assert mailbox.reads == [(note["id"], work.RELAY_CONFIRM_WAIT)]


@pytest.mark.asyncio
async def test_cli_honors_a_longer_deadline_for_waiting_reads(runtime, monkeypatch, tmp_path):
    from terminal_backends import local
    r = runtime
    r.runner._resolve_profile_home_for_source = lambda _: tmp_path
    monkeypatch.setattr(local, "served_profile_child_env", lambda **_: {})
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("/fake/telegram",)))
    process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'{"id":"r1"}', b"")))
    monkeypatch.setattr(work.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    deadlines = []
    real_wait_for = asyncio.wait_for

    async def wait_for(awaitable, timeout):
        deadlines.append(timeout)
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(work.asyncio, "wait_for", wait_for)
    await work.cli(r.runner, r.source, "telegram", "--agent", "topic", "list")
    await work.cli(r.runner, r.source, "telegram", "--agent", "topic", "list", timeout=90)
    assert deadlines == [30, 90]


@pytest.mark.asyncio
async def test_native_cron_handoff_resumes_without_republishing_or_rescheduling(runtime, monkeypatch, mailbox):
    from cron import jobs

    r = runtime
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    job = {"id": "watch", "name": "Watch service", "enabled": True,
           "deliver": "telegram:101:17", "failure_deliver": "telegram:101:17",
           "schedule": {"kind": "cron", "expr": "3 7 * * *"}, "next_run_at": "2026-12-23T07:03:00Z"}
    before = dict(job)
    r.state["owners"] = {"cron:watch": "Service Operations"}
    monkeypatch.setattr(work, "destination", AsyncMock(return_value=dest))
    monkeypatch.setattr(jobs, "list_jobs", lambda **_: [dict(job)])
    monkeypatch.setattr(jobs, "get_job", lambda _: dict(job))
    update = MagicMock(side_effect=lambda _, changes: job.update(changes))
    monkeypatch.setattr(jobs, "update_job", update)
    mailbox.status = "pending"
    with pytest.raises(work.HandoffPending):
        await work.prepare(r.runner, r.source, r.state)
    assert before == job
    [note] = mailbox.published
    saved = await retire.load(r.runner, r.source)
    assert saved["handoffs"]["cron:watch"]["receipt_id"] == note["id"]
    assert note["fyi"] is True and "task_id" not in note and "cron_id" not in note

    # A native transfer can finish before the gateway records the move.
    save = retire.save

    async def interrupt(runner, source, state):
        if state["handoffs"]["cron:watch"]["moved"]:
            raise InterruptedError
        await save(runner, source, state)

    mailbox.status = "delivered"
    monkeypatch.setattr(work, "save", interrupt)
    with pytest.raises(InterruptedError):
        await work.prepare(r.runner, r.source, saved)
    monkeypatch.setattr(work, "save", save)
    recovered = await retire.load(r.runner, r.source)
    assert await work.prepare(r.runner, r.source, recovered)
    assert recovered["handoffs"]["cron:watch"]["moved"]
    assert job == dict(before, deliver="telegram:101:18", failure_deliver="telegram:101:18")
    assert len(mailbox.published) == 1
    update.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["process", "delegation"])
async def test_native_work_handoff_checks_owner_after_delivery(runtime, monkeypatch, mailbox, kind):
    r = runtime
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    item = {"id": f"{kind}:1", "kind": kind, "record": {"command": "private invocation"}}
    handoff = {"item": item, "destination": dest, "moved": False}
    r.state["handoffs"][item["id"]] = handoff
    transfer = AsyncMock()
    monkeypatch.setattr(work, "transfer", transfer)
    mailbox.status = "pending"
    with pytest.raises(work.HandoffPending):
        await work.settle_handoffs(r.runner, r.source, r.state)
    [note] = mailbox.published
    assert note["fyi"] is True and note["target"] == "hermes:default/next"
    assert item["id"] in note["text"] and "private invocation" not in note["text"]
    mailbox.status = "delivered"
    r.runner.session_store.peek_session_id = lambda _: "someone-else"
    with pytest.raises(RuntimeError, match="binding changed"):
        await work.settle_handoffs(r.runner, r.source, r.state)
    transfer.assert_not_awaited()
    assert not handoff["moved"]
    r.runner.session_store.peek_session_id = lambda _: "next"
    await work.settle_handoffs(r.runner, r.source, r.state)
    transfer.assert_awaited_once_with(r.runner, r.source, r.state, item, dest)
    assert handoff["moved"] and len(mailbox.published) == 1


def test_handoff_key_is_bounded_stable_and_keeps_distinct_original_bindings():
    import re

    state = {"generation": "new", "handoff_generation": "original"}
    item = {"id": "task:" + "a/b:é" * 100}
    key = work.handoff_key(state, item)
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", key)
    assert key == work.handoff_key({**state, "generation": "retry"}, item)
    assert key != work.handoff_key(state, {"id": item["id"] + ":different"})


def test_live_process_transfer_updates_watcher_and_checkpoint(monkeypatch):
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    registry = ProcessRegistry()
    session = ProcessSession(id="proc-retire", command="build", task_id="session:old-key",
                             owner_task_id="old", session_key="old-key", parent_session_id="old")
    registry._running[session.id] = session
    registry.pending_watchers.append({"session_id": session.id, "session_key": "old-key"})
    checkpoint = MagicMock()
    monkeypatch.setattr(registry, "_write_checkpoint", checkpoint)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="101", thread_id="18", chat_type="dm", user_id="101")
    moved = registry.transfer_ownership(session.id, from_owner="old", to_owner="next", to_task_id="session:next-key",
                                        to_session_key="next-key", to_source=source)
    assert moved is session and session.owner_task_id == "next"
    assert session.watcher_thread_id == "18" and session.parent_session_id == "next"
    assert registry.pending_watchers[0]["thread_id"] == "18"
    checkpoint.assert_called_once()


@pytest.mark.asyncio
async def test_process_watcher_delivers_only_to_transferred_topic(monkeypatch):
    from contextlib import nullcontext
    from tests.gateway.restart_test_helpers import make_restart_runner
    import terminal_backends.process_registry as registry_module
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession

    registry = ProcessRegistry()
    session = ProcessSession(
        id="proc-route", command="build", task_id="task", owner_task_id="old",
        session_key="old-key", parent_session_id="old",
        watcher_platform="telegram", watcher_chat_id="101", watcher_thread_id="17")
    registry._running[session.id] = session
    monkeypatch.setattr(registry_module, "process_registry", registry)
    monkeypatch.setattr(registry, "_write_checkpoint", MagicMock())
    destination = SessionSource(platform=Platform.TELEGRAM, chat_id="101", thread_id="18", chat_type="dm")
    moved = registry.transfer_ownership(
        session.id, from_owner="old", to_owner="next", to_task_id="task",
        to_session_key="next-key", to_source=destination)
    assert moved is session
    session.mark_exited(0)
    runner, _adapter = make_restart_runner()
    monkeypatch.setattr(runner, "_completion_event_scope", lambda _: nullcontext())
    monkeypatch.setattr(runner, "_load_background_notifications_mode", lambda: "concise")
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(runner, "_send_watcher_message", send)
    monkeypatch.setattr("gateway.run_notifications.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("agent.completion_notices.rendering.should_surface_notification", lambda _: True)
    await runner._run_process_watcher({
        "session_id": session.id, "session_key": "old-key", "check_interval": 1,
        "platform": "telegram", "chat_id": "101", "thread_id": "17"})
    send.assert_awaited_once()
    assert send.await_args is not None
    assert send.await_args.args[:3] == ("telegram", "101", "18")


@pytest.mark.asyncio
async def test_queued_batch_regroups_transferred_sibling_and_retries_only_new_route(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from tests.gateway.restart_test_helpers import make_restart_runner
    import agent.subagents.background as delegation

    old_key = "agent:main:telegram:dm:101:17"
    new_key = "agent:main:telegram:dm:101:18"
    monkeypatch.setattr(delegation, "_db_path", lambda: tmp_path / "state.db")
    with delegation._transaction() as conn:
        conn.executemany("""INSERT INTO async_delegations
            (delegation_id, origin_session, parent_session_id, state, dispatched_at, updated_at,
             delivery_state, task_json) VALUES (?, ?, ?, 'running', 1, 1, 'pending', '{}')""",
            [("stay", old_key, "old"), ("move", old_key, "old")])
    delegation.transfer_retirement_owner("move", old_key, "old", new_key, "next")
    group = [{"type": "async_delegation", "delegation_id": name, "session_key": old_key,
              "parent_session_id": "old", "platform": "telegram", "chat_id": "101", "thread_id": "17"}
             for name in ("stay", "move")]
    runner, _adapter = make_restart_runner()
    monkeypatch.setattr(runner, "_completion_event_scope", lambda _: nullcontext())
    deliver = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(runner, "_deliver_async_delegation_group_scoped", deliver)
    assert await runner._deliver_async_delegation_group(group) is False
    calls = deliver.await_args_list
    assert [call.args[0][0]["thread_id"] for call in calls] == ["17", "18"]
    assert [call.args[0][0]["parent_session_id"] for call in calls] == ["old", "next"]
    assert len(group) == 1 and group[0]["delegation_id"] == "move"
    deliver = AsyncMock(return_value=True)
    monkeypatch.setattr(runner, "_deliver_async_delegation_group_scoped", deliver)
    assert await runner._deliver_async_delegation_group(group) is True
    assert deliver.await_args is not None
    assert deliver.await_args.args[0][0]["thread_id"] == "18"


def test_retirement_ignores_completed_delegation_without_a_completion_event(tmp_path, monkeypatch):
    import agent.subagents.background as delegation

    monkeypatch.setattr(delegation, "_db_path", lambda: tmp_path / "state.db")
    with delegation._transaction() as conn:
        conn.executemany("""INSERT INTO async_delegations
            (delegation_id, origin_session, parent_session_id, state, dispatched_at, updated_at,
             delivery_state, task_json, event_json, result_json)
            VALUES (?, 'old-key', 'old', ?, 1, 1, 'pending', '{}', ?, '{}')""", [
                ("completed-review", "completed", None),
                ("pending-event", "completed", '{"type":"async_delegation"}'),
                ("pending-outbox", "completed", None),
                ("running", "running", None),
            ])
        conn.execute("""INSERT INTO async_delegation_events
            (event_id, delegation_id, event_kind, event_json, delivery_state, created_at, updated_at)
            VALUES ('event', 'pending-outbox', 'terminal', '{"type":"async_delegation"}', 'pending', 1, 1)""")
    assert {row["delegation_id"] for row in delegation.retirement_inventory("old-key", "old")} == {
        "pending-event", "pending-outbox", "running"}
    review = delegation.get_durable_delegation("completed-review")
    assert review is not None and review["state"] == "completed" and review["result"] == {}


def test_durable_delegation_handoff_and_queued_snapshot_refresh(tmp_path, monkeypatch):
    import agent.subagents.background as delegation
    monkeypatch.setattr(delegation, "_db_path", lambda: tmp_path / "state.db")
    with delegation._transaction() as conn:
        conn.execute("""INSERT INTO async_delegations
            (delegation_id, origin_session, parent_session_id, state, dispatched_at, updated_at,
             delivery_state, task_json) VALUES (?, ?, ?, 'running', 1, 1, 'pending', ?)""",
            ("retirement-test", "old-key", "old", json.dumps({"goal": "Build Service"})))
    assert delegation.retirement_inventory("old-key", "old")[0]["goal"] == "Build Service"
    delegation.transfer_retirement_owner("retirement-test", "old-key", "old", "next-key", "next")
    delegation.transfer_retirement_owner("retirement-test", "old-key", "old", "next-key", "next")
    assert delegation.retirement_inventory("old-key", "old") == []
    event = {"type": "async_delegation", "delegation_id": "retirement-test", "session_key": "old-key",
             "parent_session_id": "old", "platform": "telegram", "thread_id": "17"}
    delegation.refresh_retirement_route(event)
    assert event["session_key"] == "next-key" and event["parent_session_id"] == "next"
    assert "thread_id" not in event
    with pytest.raises(RuntimeError, match="ownership changed"):
        delegation.transfer_retirement_owner("retirement-test", "wrong-key", "old", "elsewhere", "another")




@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["exited", "pruned"])
async def test_process_that_finished_after_its_handoff_settles(runtime, monkeypatch, gone):
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    import terminal_backends.process_registry as registry_module
    r = runtime
    registry = ProcessRegistry()
    session = ProcessSession(id="proc-done", command="build", task_id="session:old-key",
                             owner_task_id="old", session_key="old-key", parent_session_id="old")
    if gone == "exited":
        session.mark_exited(0)
        registry._running[session.id] = session
    monkeypatch.setattr(registry_module, "process_registry", registry)
    r.runner.session_store.list_sessions = lambda: [SimpleNamespace(session_id="next", session_key="next-key", origin=None)]
    item = {"id": "process:proc-done", "kind": "process", "title": "build",
            "record": {"session_id": "proc-done", "owner_task_id": "old", "status": "running"}}
    await work.transfer(r.runner, r.source, r.state, item, {"session_id": "next", "session_key": "next-key", "thread_id": "18"})


@pytest.mark.asyncio
async def test_running_process_owned_elsewhere_still_refuses(runtime, monkeypatch):
    from terminal_backends.process_registry import ProcessRegistry, ProcessSession
    import terminal_backends.process_registry as registry_module
    r = runtime
    registry = ProcessRegistry()
    registry._running["proc-x"] = ProcessSession(id="proc-x", command="build", task_id="t", owner_task_id="someone-else",
                                                 session_key="other-key", parent_session_id="someone-else")
    monkeypatch.setattr(registry_module, "process_registry", registry)
    r.runner.session_store.list_sessions = lambda: [SimpleNamespace(session_id="next", session_key="next-key", origin=None)]
    item = {"id": "process:proc-x", "kind": "process", "title": "build",
            "record": {"session_id": "proc-x", "owner_task_id": "old", "status": "running"}}
    with pytest.raises(RuntimeError, match="Process ownership changed"):
        await work.transfer(r.runner, r.source, r.state, item, {"session_id": "next", "session_key": "next-key", "thread_id": "18"})



@pytest.mark.asyncio
async def test_cron_deleted_after_its_handoff_settles(runtime, monkeypatch):
    from cron import jobs
    r = runtime
    monkeypatch.setattr(jobs, "get_job", lambda _job_id: None)
    update = MagicMock()
    monkeypatch.setattr(jobs, "update_job", update)
    item = {"id": "cron:gone", "kind": "cron", "title": "Nightly digest", "record": {"id": "gone"}}
    await work.transfer(r.runner, r.source, r.state, item, {"session_id": "next", "session_key": "next-key", "thread_id": "18"})
    update.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [
    {"item": {"kind": "task", "id": "task:t1"}},
    {"unassigned_task": "t1", "fyi_confirmed": True},
    {"accepted_task_id": "t1"},
    {"receipt_id": "legacy-receipt", "address": "hermes:default/next"},
])
async def test_unresolved_legacy_handoff_never_implies_delivery(runtime, monkeypatch, mailbox, legacy):
    r = runtime
    item = {"id": "cron:x", "kind": "cron", "record": {"id": "x"}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    handoff = {"item": item, "destination": dest, "moved": False, **legacy}
    r.state["handoffs"][handoff["item"]["id"]] = handoff
    move = AsyncMock()
    monkeypatch.setattr(work, "transfer", move)
    with pytest.raises(RuntimeError, match="legacy handoff|native work reference"):
        await work.prepare(r.runner, r.source, r.state)
    move.assert_not_awaited()
    assert not mailbox.published and not mailbox.reads and not handoff["moved"]


@pytest.mark.asyncio
async def test_legacy_context_handoff_needs_reconciliation(runtime, monkeypatch, mailbox):
    r = runtime
    item = {"id": "context:next", "kind": "context", "record": {"summary": "old"}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    handoff = {"item": item, "destination": dest, "moved": False,
               "receipt_id": "legacy-receipt", "address": "hermes:default/next"}
    r.state["handoffs"][item["id"]] = handoff
    with pytest.raises(RuntimeError, match="legacy context handoff"):
        await work.prepare(r.runner, r.source, r.state)
    assert not mailbox.published and not mailbox.reads


@pytest.mark.asyncio
async def test_partial_receipt_is_pending_not_a_failed_retirement(runtime, monkeypatch, tmp_path):
    r = runtime
    r.runner._resolve_profile_home_for_source = lambda _: tmp_path
    root = tmp_path / "session-relay"
    root.joinpath("receipts").mkdir(parents=True)
    rid = "partial-receipt"
    root.joinpath("receipts", f"{rid}.json").write_text("{")
    assert await work.read_receipt(r.runner, r.source, rid, 0) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change,reason", [
    ({"deliver": "telegram:101:21"}, "changed before transfer"),
    ({"state": "error", "next_run_at": None}, "needs schedule recovery"),
])
async def test_cron_edit_after_delivery_is_not_overwritten(runtime, monkeypatch, mailbox, change, reason):
    from cron import jobs
    r = runtime
    original = {"id": "watch", "deliver": "telegram:101:17", "prompt": "Read only"}
    item = {"id": "cron:watch", "kind": "cron", "record": original}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    handoff = {"item": item, "destination": dest, "moved": False}
    r.state["handoffs"][item["id"]] = handoff
    monkeypatch.setattr(jobs, "get_job", lambda _: dict(original, **change))
    update = MagicMock()
    monkeypatch.setattr(jobs, "update_job", update)
    with pytest.raises(RuntimeError, match=reason):
        await work.settle_handoffs(r.runner, r.source, r.state)
    update.assert_not_called()
    assert not handoff["moved"]


@pytest.mark.asyncio
async def test_mailbox_note_is_queued_once_and_read_from_the_gateway_receipt(runtime, tmp_path):
    r = runtime
    r.runner._resolve_profile_home_for_source = lambda _: tmp_path
    root = tmp_path / "session-relay"
    request = {"id": work.note_id("retire-k", "Body"), "target": "hermes:default/next",
               "sender": "hermes:default/old", "text": "Body", "fyi": True}
    await work.publish_note(r.runner, r.source, request)
    await work.publish_note(r.runner, r.source, dict(request, text="Changed"))
    [queued] = list((root / "inbox").glob("*.json"))
    saved = json.loads(queued.read_text())
    assert queued.name == f"{request['id']}.json" and saved["text"] == "Body" and saved["created_at"]
    assert not list((root / "inbox").glob(".*.tmp"))
    assert await work.read_receipt(r.runner, r.source, request["id"], 0) is None
    # The drainer claims the note and settles it: a settled note is never queued again.
    (root / "claimed").mkdir()
    queued.rename(root / "claimed" / queued.name)
    (root / "receipts").mkdir()
    receipt = {"id": request["id"], "target": "hermes:default/next", "status": "delivered"}
    (root / "receipts" / f"{request['id']}.json").write_text(json.dumps(receipt))
    (root / "claimed" / queued.name).unlink()
    await work.publish_note(r.runner, r.source, request)
    assert not list((root / "inbox").glob("*.json"))
    assert await work.read_receipt(r.runner, r.source, request["id"], 0) == receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["expired", "target_unknown"])
async def test_an_expired_note_is_queued_again_as_the_same_note(runtime, monkeypatch, tmp_path, reason):
    """The plugin refuses a note that waited over 600 s as `expired`, never delivering it late."""
    r = runtime
    r.runner._resolve_profile_home_for_source = lambda _: tmp_path
    root = tmp_path / "session-relay"
    monkeypatch.setattr(work, "RELAY_CONFIRM_WAIT", 0)
    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=AssertionError("no CLI call")))
    await retire.save(r.runner, r.source, r.state)
    item = {"id": "context:next", "kind": "context", "record": {"summary": "Keep the limits."}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    with pytest.raises(work.HandoffPending, match="no receipt yet"):
        await work.receipt(r.runner, r.source, r.state, item, dest)
    [queued] = list((root / "inbox").glob("*.json"))
    rid = queued.stem
    # The gateway was down past the age limit: the drainer refuses the stale note.
    queued.unlink()
    (root / "receipts").mkdir()
    (root / "receipts" / f"{rid}.json").write_text(json.dumps(
        {"id": rid, "target": "hermes:default/next", "status": "refused", "reason": reason}))
    if reason != "expired":
        with pytest.raises(RuntimeError, match="refused target_unknown") as raised:
            await work.receipt(r.runner, r.source, r.state, item, dest)
        assert not isinstance(raised.value, work.HandoffPending)
        assert r.state["handoffs"][item["id"]]["receipt_id"] == rid
        assert not list((root / "inbox").glob("*.json"))
        return
    with pytest.raises(work.HandoffPending, match="expired before delivery"):
        await work.receipt(r.runner, r.source, r.state, item, dest)
    saved = (await retire.load(r.runner, r.source))["handoffs"][item["id"]]
    assert "receipt_id" not in saved and not (root / "receipts" / f"{rid}.json").exists()
    # The next pass queues the same note, with a fresh age, and confirms it once delivered.
    with pytest.raises(work.HandoffPending, match="no receipt yet"):
        await work.receipt(r.runner, r.source, r.state, item, dest)
    [again] = list((root / "inbox").glob("*.json"))
    assert again.stem == rid
    again.unlink()
    (root / "receipts" / f"{rid}.json").write_text(json.dumps(
        {"id": rid, "target": "hermes:default/next", "status": "delivered",
         "resolved_session": "next", "session_key": "next-key"}))
    assert (await work.receipt(r.runner, r.source, r.state, item, dest))["receipt_id"] == rid


@pytest.mark.parametrize("plugins, live, thread, problem", [
    ([], True, "own", "not installed"),
    ([{"name": "session-relay", "enabled": False, "error": None, "tools": 0}], True, "own", "not loaded: disabled"),
    ([{"name": "session-relay", "enabled": True, "error": "boom", "tools": 0}], True, "own", "not loaded: boom"),
    ([{"name": "session-relay", "enabled": True, "error": None, "tools": 0}], True, "own", "no tools"),
    ([{"name": "session-relay", "enabled": True, "error": None, "tools": 2}], False, "own", "injector"),
    ([{"name": "session-relay", "enabled": True, "error": None, "tools": 2}], True, "other", "drainer is not running"),
    ([{"name": "session-relay", "enabled": True, "error": None, "tools": 2}], True, "legacy", "drainer is not running"),
    ([{"name": "session-relay", "enabled": True, "error": None, "tools": 2}], True, "own", None),
])
def test_consumer_problem_reads_the_profile_plugin_and_its_drain_thread(monkeypatch, tmp_path, plugins, live, thread, problem):
    import threading
    import hermes_cli.plugins as plugin_module
    manager = SimpleNamespace(list_plugins=lambda: plugins, has_gateway_message_injector=live)
    monkeypatch.setattr(plugin_module, "get_plugin_manager", lambda: manager)
    stop = threading.Event()
    home = tmp_path if thread == "own" else tmp_path / "other"
    name = "plugin:session-relay:drain"
    if thread != "legacy":
        name += f":{(home / 'session-relay').resolve()}"
    drain = threading.Thread(target=stop.wait, name=name, daemon=True)
    drain.start()
    try:
        found = work.consumer_problem(tmp_path)
    finally:
        stop.set()
        drain.join()
    assert found is None if problem is None else problem in found


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, "pending", "unconfirmed"])
async def test_a_handoff_fails_loudly_when_nothing_drains_the_mailbox(runtime, monkeypatch, tmp_path, status):
    """Without a live consumer a queued note would wait forever, so nothing is queued or awaited."""
    r = runtime
    root = tmp_path / "session-relay"
    monkeypatch.setattr(work, "RELAY_CONFIRM_WAIT", 0)
    monkeypatch.setattr(work, "consumer_problem", lambda home: "the session-relay plugin is not installed")
    request = {"id": work.note_id("retire-k", "Body"), "target": "hermes:default/next",
               "sender": "hermes:default/old", "text": "Body", "fyi": True}
    with pytest.raises(RuntimeError, match="cannot be delivered: the session-relay plugin is not installed"):
        await work.publish_note(r.runner, r.source, request)
    assert not (root / "inbox").exists()
    handoff = {"receipt_id": request["id"], "address": "hermes:default/next"}
    if status:
        monkeypatch.setattr(work, "read_receipt", AsyncMock(return_value={**request, "status": status}))
    with pytest.raises(RuntimeError, match="cannot be delivered") as raised:
        await work.confirm_receipt(r.runner, r.source, r.state, handoff, {"session_id": "next"})
    assert not isinstance(raised.value, work.HandoffPending)
