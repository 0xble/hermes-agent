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
    runner = SimpleNamespace(persistence=db, _session_key_for_source=lambda s: "old-key" if s.thread_id == "17" else "next-key",
                             _delivery_adapter_for=lambda _: adapter,
                             session_store=SimpleNamespace(peek_session_id=lambda key: "old" if key == "old-key" else "next"))
    state = {"generation": "gen", "phase": "pending", "session_id": "old", "session_key": "old-key",
             "target": "", "handoffs": {}, "reason": "Current work is finished."}
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=()))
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
        return {"id": rid, "target": request["target"], "status": box.status, **box.override}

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
        {"id": "prefix", "deliver": "telegram:101:170"},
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
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("tasks",)))
    command = AsyncMock(side_effect=[[], [{"id": "t1", "status": "waiting", "title": "Service Delivery"}]])
    monkeypatch.setattr(work, "cli", command)
    items = await work.inventory(r.runner, r.source, r.state)
    assert {item["id"] for item in items} == {
        "cron:owned", "cron:list", "cron:attach", "cron:origin", "process:proc1", "delegation:d1", "task:t1"}
    assert command.await_args_list[0].args[-2:] == ("--session", "hermes:default/old")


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
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("/fake/tasks",)))
    process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(raw, b"")))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(work.asyncio, "create_subprocess_exec", spawn)
    if error:
        with pytest.raises(RuntimeError, match=error):
            await work.cli(r.runner, r.source, "tasks", "--json", "inbox")
    else:
        assert await work.cli(r.runner, r.source, "tasks", "--json", "inbox") == expected
    assert spawn.await_args.args == ("/fake/tasks", "--json", "inbox")
    assert spawn.await_args.kwargs["env"]["HERMES_SESSION_ID"] == "old"
    assert spawn.await_args.kwargs["env"]["HERMES_HOME"] == str(tmp_path)


@pytest.mark.asyncio
async def test_done_goal_not_open_work(runtime):
    runtime.db.state_meta.set("goal:old", json.dumps({"status": "done", "goal": "Finished"}))
    assert await work.inventory(runtime.runner, runtime.source, runtime.state) == []


@pytest.mark.asyncio
async def test_active_claim_blocks_and_partial_task_inventory_fails_closed(runtime, monkeypatch):
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("tasks",)))
    monkeypatch.setattr(work, "cli", AsyncMock(return_value=[{"id": "claim1"}]))
    with pytest.raises(RuntimeError, match="Active task execution"):
        await work.inventory(runtime.runner, runtime.source, runtime.state)
    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=[[], {"tasks": []}]))
    with pytest.raises(RuntimeError, match="incomplete response"):
        await work.inventory(runtime.runner, runtime.source, runtime.state)


@pytest.mark.asyncio
async def test_obvious_owner_moves_and_unknown_owner_gets_one_internal_preparation(runtime, monkeypatch):
    r = runtime
    r.state["owners"] = {"cron:watch": "Service Operations"}
    known = {"id": "cron:watch", "kind": "cron", "title": "Service Operations"}
    unknown = {"id": "task:x", "kind": "task", "title": "Unclear work"}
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
    assert "task:x" in event.text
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
    r.state["handoffs"] = {"task:t1": {"item": {"id": "task:t1", "kind": "task", "task_id": "t1"},
                                           "destination": {"session_id": "next"}, "moved": False}}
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
    assert r.state["handoffs"]["task:t1"]["moved"]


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
    dest = {"session_id": "next", "thread_id": "19"}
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
           "attach_to_session": "old", "prompt": "Report to hermes:default/old"}
    def update(_, updates):
        job.update(updates)
    monkeypatch.setattr(jobs, "get_job", lambda _: dict(job))
    monkeypatch.setattr(jobs, "update_job", update)
    item = {"kind": "cron", "id": "cron:cron1", "record": {"id": "cron1"}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    await work.transfer(r.runner, r.source, r.state, item, dest)
    assert job["origin"]["thread_id"] == "18"
    assert job["deliver"] == ["telegram:101:18", "telegram:101:170"]
    assert job["failure_deliver"] == "telegram:101:18"
    assert job["attach_to_session"] == "next"
    assert job["prompt"] == "Report to hermes:default/next"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,override", [
    ("pending", {}),
    ("unconfirmed", {}),
    (None, {}),
    ("refused", {"reason": "target_unknown"}),
    ("delivered", {"target": "hermes:default/wrong"}),
    ("delivered", {"id": "wrong"}),
])
async def test_receipt_requires_transcript_readback_before_moving(runtime, monkeypatch, mailbox, status, override):
    r = runtime
    assignment = {"id": "a2", "assigned_to": "hermes:default/next",
                  "assigned_by": "hermes:default/parent", "report_to": "hermes:default/parent"}
    # The mailbox receipt must reconcile that same note against its exact transcript.
    mailbox.status, mailbox.override = status, override
    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=[[assignment]]))
    with pytest.raises(RuntimeError, match="not confirmed"):
        await work.receipt(r.runner, r.source, r.state,
                           {"id": "task:t1", "kind": "task", "record": {
                               "id": "t1", "assignment_id": "a1", "assigned_by": "hermes:default/parent",
                               "report_to": "hermes:default/parent"}},
                           {"session_id": "next", "session_key": "next-key", "thread_id": "18"})


@pytest.mark.asyncio
async def test_receipt_accepts_a_delivered_mailbox_receipt(runtime, monkeypatch, mailbox):
    r = runtime
    target = "hermes:default/next"
    assignment = {"id": "a2", "assigned_to": target,
                  "assigned_by": "hermes:default/parent", "report_to": "hermes:default/parent"}
    command = AsyncMock(side_effect=[[assignment]])
    monkeypatch.setattr(work, "cli", command)
    result = await work.receipt(r.runner, r.source, r.state,
                                {"id": "task:t1", "kind": "task", "record": {
                                    "id": "t1", "assignment_id": "a1", "assigned_by": "hermes:default/parent",
                                    "report_to": "hermes:default/parent"}},
                                {"session_id": "next", "session_key": "next-key", "thread_id": "18"})
    [note] = mailbox.published
    assert note["task_id"] == "t1" and "fyi" not in note and note["target"] == target
    assert result["receipt_id"] == note["id"] and result["address"] == target
    # A note is often pending until the target's next turn, so the read waits a bounded time.
    assert mailbox.reads == [(note["id"], work.RELAY_CONFIRM_WAIT)]


@pytest.mark.asyncio
async def test_cli_honors_a_longer_deadline_for_waiting_reads(runtime, monkeypatch, tmp_path):
    from terminal_backends import local
    r = runtime
    r.runner._resolve_profile_home_for_source = lambda _: tmp_path
    monkeypatch.setattr(local, "served_profile_child_env", lambda **_: {})
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("/fake/tasks",)))
    process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b'{"id":"r1"}', b"")))
    monkeypatch.setattr(work.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    deadlines = []
    real_wait_for = asyncio.wait_for

    async def wait_for(awaitable, timeout):
        deadlines.append(timeout)
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(work.asyncio, "wait_for", wait_for)
    await work.cli(r.runner, r.source, "tasks", "--json", "show", "t1")
    await work.cli(r.runner, r.source, "tasks", "--json", "show", "t1", timeout=90)
    assert deadlines == [30, 90]


@pytest.mark.asyncio
@pytest.mark.parametrize("original", ["hermes:default/parent", "codex:parent", "claude:parent", "brian:interactive", "hermes:default/old"])
@pytest.mark.parametrize("reports_to_retiring_topic", [False, True])
async def test_task_handoff_preserves_reportback_and_reconciles_assignment(runtime, monkeypatch, mailbox, original,
                                                                          reports_to_retiring_topic):
    import re

    r = runtime
    origin, target = "hermes:default/old", "hermes:default/next"
    recipient = origin if reports_to_retiring_topic else original
    record = {"id": "t1", "assignment_id": "a1", "assigned_by": original, "report_to": recipient}
    item = {"id": "task:t1", "kind": "task", "record": record}
    assignments = [{"id": "a1", "assigned_to": origin, "assigned_by": original,
                    "report_to": recipient, "accepted_at": None}]
    writes = []

    async def command(_runner, source, *args, **_):
        if "assignments" in args:
            return [dict(a) for a in assignments]
        if "accept" in args:
            assignments[-1]["accepted_at"] = "accepted"
            return dict(assignments[-1])
        if "assign" in args:
            assert assignments[-1]["accepted_at"]
            actor = args[args.index("--agent-id") + 1]
            session = args[args.index("--session-id") + 1]
            by = actor + "/" + session if actor.startswith("hermes:") else actor + ":" + session
            report = args[args.index("--report-to") + 1]
            assert by == report == (target if recipient == origin else recipient)
            assignments.append({"id": "a2", "assigned_to": target, "assigned_by": by,
                                "report_to": report, "accepted_at": None})
            writes.append(tuple(args))
            return dict(assignments[-1])
        raise AssertionError(args)

    monkeypatch.setattr(work, "cli", command)
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    first = (await work.receipt(r.runner, r.source, r.state, item, dest))["receipt_id"]
    assert (await work.receipt(r.runner, r.source, r.state, item, dest))["receipt_id"] == first
    # The retry reads the same note back and never queues a second one.
    assert len(writes) == 1 and len(mailbox.published) == 1 and mailbox.published[0]["id"] == first
    assert re.fullmatch(r"[0-9a-f]{32}", first)
    # This is the tasks ledger's reporting predicate, not just a target inbox lookup.
    assert assignments[-1]["assigned_by"] == assignments[-1]["report_to"]


@pytest.mark.asyncio
async def test_native_handoff_is_created_under_destination_not_reassigned_on_retry(runtime, monkeypatch, mailbox):
    r = runtime
    keys = []
    saved, assignments = {}, []

    async def command(runner, source, *args, **_):
        if "query" in args:
            return [dict(saved)] if saved else []
        if "add" in args:
            sid = runner.session_store.peek_session_id(runner._session_key_for_source(source))
            assert work.address(source, sid) == "hermes:default/next"
            keys.append(args[args.index("--dedupe-key") + 1])
            saved.update(id="t1", title=args[3], context=args[args.index("--context") + 1],
                         dedupe_key=args[args.index("--dedupe-key") + 1],
                         source="agent_id=hermes:default;session_id=default/next")
            return dict(saved)
        if "show" in args:
            return dict(saved)
        if "assignments" in args:
            return list(assignments)
        if "log" in args:
            return {"events": []}
        if "assign" in args:
            by = args[args.index("--agent-id") + 1] + "/" + args[args.index("--session-id") + 1]
            assert by == args[args.index("--report-to") + 1] == "hermes:default/next"
            assignments.append({"id": "a1", "assigned_to": "hermes:default/next", "assigned_by": by, "report_to": by})
            return assignments[-1]
        raise AssertionError(args)

    monkeypatch.setattr(work, "cli", command)
    item = {"id": "cron:x", "kind": "cron", "record": {}}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    receipts = [(await work.receipt(r.runner, r.source, r.state, item, dest))["receipt_id"] for _ in range(2)]
    assert len(keys) == 1
    assert len(assignments) == 1 and len(mailbox.published) == 1
    [note] = mailbox.published
    # Sent from the retiring topic, never a self-send from the destination.
    assert note["sender"] == "hermes:default/old" != note["target"] == "hermes:default/next"
    assert receipts == [note["id"], note["id"]]


@pytest.fixture
def accepted_handoff(runtime, monkeypatch):
    r = runtime
    seed_session(r.db, "next", "telegram")
    r.item = {"id": "cron:ideas", "kind": "cron", "title": "Mine ideas",
              "record": {"id": "ideas", "prompt": "Mine ideas", "schedule": "0 */6 * * *"}}
    r.dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    r.original = ("Own the transferred work. Preserve its original limits and report to this topic.\n"
                  + json.dumps(r.item, ensure_ascii=False))
    r.task = {"id": "accepted-task", "title": "Retired topic: cron", "context": r.original,
              "status": "todo", "dedupe_key": work.handoff_key(r.state, r.item),
              "source": "agent_id=hermes:default;session_id=default/next"}
    r.assignment = {"id": "a1", "assigned_to": "hermes:default/next",
                    "assigned_by": "hermes:default/next", "report_to": "hermes:default/next",
                    "accepted_at": "2026-10-28T12:00:00Z"}
    r.events, r.commands = [], []
    r.state["handoffs"]["cron:ideas"] = {"item": r.item, "destination": r.dest, "moved": False}

    async def command(_runner, _source, *args, **_):
        r.commands.append(args)
        if args[:3] == ("tasks", "--json", "query"):
            return [dict(r.task)]
        if args == ("tasks", "--json", "show", "accepted-task"):
            return dict(r.task)
        if args == ("tasks", "--json", "assignments", "accepted-task"):
            return [dict(r.assignment)]
        if args == ("tasks", "--json", "log", "accepted-task"):
            return {"events": list(r.events)}
        raise AssertionError(f"Unexpected write or relay: {args}")

    monkeypatch.setattr(work, "cli", command)
    return r


@pytest.mark.asyncio
@pytest.mark.parametrize("acceptance", ["assignment", "assignment_appended", "status", "append", "log"])
async def test_retry_accepts_destination_amendments_without_task_writes(accepted_handoff, acceptance):
    r = accepted_handoff
    if acceptance not in {"assignment", "assignment_appended"}:
        r.assignment.pop("accepted_at")
    if acceptance == "status":
        r.task["status"] = "in_progress"
    if acceptance == "log":
        r.task["context"] = "Destination's current execution notes"
        r.events = [{"task_id": r.task["id"], "actor": "hermes:default/next", "event_type": "updated",
                     "event_data": {"context": r.original + "\nAccepted. Preserve original limits."}}]
    elif acceptance in {"append", "assignment_appended"}:
        r.task["context"] += "\nAccepted in Mining Ideas.\nThe destination cron owns the follow-through."
    amended = dict(r.task)
    result = await work.receipt(r.runner, r.source, r.state, r.item, r.dest)
    assert result["accepted_task_id"] == r.task["id"]
    assert result["address"] == "hermes:default/next"
    assert r.task == amended
    assert all(args[2] in {"query", "show", "assignments", "log"} for args in r.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["task_id", "title", "creator", "assignee", "kind", "original"])
async def test_accepted_handoff_still_checks_identity_and_original(accepted_handoff, change):
    r = accepted_handoff
    if change == "task_id":
        r.task["id"] = ""
    elif change == "title":
        r.task["title"] = "Different title"
    elif change == "creator":
        r.task["source"] = "agent_id=hermes:default;session_id=default/other"
    elif change == "assignee":
        r.assignment["assigned_to"] = "hermes:default/other"
    else:
        changed = {**r.item, "kind": "goal"} if change == "kind" else {
            **r.item, "record": {**r.item["record"], "prompt": "Different work"}}
        r.task["context"] = r.original.split("\n", 1)[0] + "\n" + json.dumps(changed) + "\nAccepted."
    with pytest.raises(RuntimeError, match="handoff context|handoff assignment"):
        await work.receipt(r.runner, r.source, r.state, r.item, r.dest)
    assert all(args[2] in {"query", "show", "assignments", "log"} for args in r.commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
async def test_retry_rejects_changed_context_without_preserved_original(accepted_handoff, accepted):
    r = accepted_handoff
    if not accepted:
        r.assignment.pop("accepted_at")
    r.task["context"] = "A different obligation, not the original prefix"
    with pytest.raises(RuntimeError, match="handoff context was not read back"):
        await work.receipt(r.runner, r.source, r.state, r.item, r.dest)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["reassigned", "report_to", "missing_history", "wrong_readback"])
async def test_task_transfer_stops_on_changed_or_unreportable_assignment(runtime, monkeypatch, change):
    r = runtime
    record = {"id": "t1", "assignment_id": "a1", "assigned_by": "hermes:default/parent", "report_to": "hermes:default/parent"}
    current = {"id": "a1", "assigned_to": "hermes:default/old", "assigned_by": record["assigned_by"],
               "report_to": record["report_to"], "accepted_at": "accepted"}
    if change == "reassigned":
        current["id"] = "different"
    if change == "report_to":
        record["report_to"] = "hermes:default/other"
    command = AsyncMock(side_effect=([[]] if change == "missing_history" else [[current], {}, [current]]))
    monkeypatch.setattr(work, "cli", command)
    with pytest.raises(RuntimeError, match="assignment"):
        await work.assign_task(r.runner, r.source, r.state, "t1", "hermes:default/next", record)
    if change != "wrong_readback":
        assert all("assign" not in call.args for call in command.await_args_list)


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
    await work.transfer(r.runner, r.source, r.state, item, {"session_id": "next", "thread_id": "18"})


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
        await work.transfer(r.runner, r.source, r.state, item, {"session_id": "next", "thread_id": "18"})



@pytest.mark.asyncio
async def test_cron_deleted_after_its_handoff_settles(runtime, monkeypatch):
    from cron import jobs
    r = runtime
    monkeypatch.setattr(jobs, "get_job", lambda _job_id: None)
    update = MagicMock()
    monkeypatch.setattr(jobs, "update_job", update)
    item = {"id": "cron:gone", "kind": "cron", "title": "Nightly digest", "record": {"id": "gone"}}
    await work.transfer(r.runner, r.source, r.state, item, {"session_id": "next", "thread_id": "18"})
    update.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["accepted", "completed", "cancelled"])
async def test_delivered_fyi_does_not_clear_the_unreportable_task_from_inventory(runtime, monkeypatch, mailbox, resolution):
    r = runtime
    record = {"id": "t1", "assignment_id": "a1", "assigned_by": "hermes:default/parent", "report_to": "hermes:default/other"}
    item = {"id": "task:t1", "kind": "task", "title": "Pay", "record": record}
    dest = {"session_id": "next", "session_key": "next-key", "thread_id": "18"}
    r.state["handoffs"][item["id"]] = {"item": item, "destination": dest, "moved": False}
    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=AssertionError("no CLI call")))
    await work.settle_handoffs(r.runner, r.source, r.state)
    handoff = r.state["handoffs"][item["id"]]
    [note] = mailbox.published
    assert handoff["receipt_id"] == note["id"] and note["fyi"] is True
    assert handoff["unassigned_task"] == "t1" and not handoff["moved"]
    # The mailbox receipt proves delivery, not that the destination accepted ownership.
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("tasks",)))

    source_inbox = [record | {"title": "Pay"}]
    task = {"id": "t1", "status": "todo"}
    original = {"id": "a1", "assigned_to": "hermes:default/old", "accepted_at": "2026-10-15T12:00:01Z"}
    offer = {"id": "a2", "assigned_to": "hermes:default/next"}
    assignments = [original]

    async def inventory_cli(_runner, _source, *args, **_):
        if args == ("tasks", "--json", "claims", "--session", "hermes:default/old"):
            return []
        if args == ("tasks", "--json", "inbox", "--session", "hermes:default/old"):
            return source_inbox
        if args == ("tasks", "--json", "show", "t1"):
            return task
        assert args == ("tasks", "--json", "assignments", "t1")
        return assignments

    monkeypatch.setattr(work, "cli", inventory_cli)
    remaining = await work.inventory(r.runner, r.source, r.state)
    assert [entry["id"] for entry in remaining] == ["task:t1"]
    with pytest.raises(RuntimeError, match="accepted assignment or a user decision"):
        await work.prepare(r.runner, r.source, r.state)

    # The latest offer removes the task from the old inbox before anyone accepts it.
    assignments.append(offer)
    source_inbox.clear()
    with pytest.raises(RuntimeError, match="accepted assignment or a user decision"):
        await work.prepare(r.runner, r.source, r.state)

    # The same saved FYI must prevent unbinding after an independent Telegram deletion.
    monkeypatch.setattr(retire, "_probe_deleted", AsyncMock(return_value=True))
    monkeypatch.setattr(r.runner, "_is_session_running", lambda _: False, raising=False)
    unbind = AsyncMock()
    monkeypatch.setattr(retire, "_unbind", unbind)
    assert await retire._finalize_absent(r.runner, r.source, r.state, object())
    unbind.assert_not_awaited()

    with monkeypatch.context() as missing_cli:
        missing_cli.setattr(work, "locate_command", lambda _: SimpleNamespace(command=()))
        with pytest.raises(RuntimeError, match="tasks is unavailable"):
            await work.prepare(r.runner, r.source, r.state)
    with monkeypatch.context() as missing_history:
        # A later acceptance alone cannot prove this is the task's full history.
        missing_history.setitem(offer, "accepted_at", "2026-10-15T12:00:03Z")
        assignments.remove(original)
        with pytest.raises(RuntimeError, match="incomplete assignment history"):
            await work.prepare(r.runner, r.source, r.state)
        assignments.insert(0, original)

    if resolution == "accepted":
        offer["accepted_at"] = "2026-10-15T12:00:03Z"
    else:
        task["status"] = resolution
    assert await work.prepare(r.runner, r.source, r.state)
    assert await retire._finalize_absent(r.runner, r.source, r.state, object())
    unbind.assert_awaited_once()
    assert len(mailbox.published) == 1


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
    queued.rename(root / "claimed" if (root / "claimed").mkdir() else root / "claimed" / queued.name)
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
        {"id": rid, "target": "hermes:default/next", "status": "delivered"}))
    assert (await work.receipt(r.runner, r.source, r.state, item, dest))["receipt_id"] == rid
