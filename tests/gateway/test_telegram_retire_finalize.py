"""Already-absent topics finish native retirement without deleting transcript history."""
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import telegram_retire as retire
from gateway import telegram_retire_work as work
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from hermes_state import AsyncSessionDB, SessionDB


@pytest.fixture
def runtime(tmp_path, monkeypatch, request):
    thread_id = getattr(request, "param", "17")
    db = SessionDB(tmp_path / "state.db")
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    store._db = db
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="101", thread_id=thread_id, chat_type="dm", user_id="101")
    entry = store.get_or_create_session(source)
    db.bind_telegram_topic(chat_id="101", thread_id=thread_id, user_id="101",
                           session_key=entry.session_key, session_id=entry.session_id)
    db.append_message(entry.session_id, "user", "Keep this transcript.")
    bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="bot")),
                          send_message=AsyncMock(), delete_forum_topic=AsyncMock())
    adapter = SimpleNamespace(_bot=bot, send=AsyncMock(), _dm_topics={"101:Retired": "17"})
    async def admit(event):
        event._gateway_accepted = True
    adapter.handle_message = AsyncMock(side_effect=admit)
    runner = SimpleNamespace(_session_db=AsyncSessionDB(db), session_store=store,
                             _session_key_for_source=store._generate_session_key,
                             _delivery_adapter_for=lambda _: adapter,
                             _is_session_running=lambda _: False,
                             _async_profile_scope_for_source=lambda _: nullcontext())
    state = {"phase": "failed", "generation": "gen", "session_id": entry.session_id,
             "session_key": entry.session_key, "source": source.to_dict(), "handoffs": {},
             "error": "closing failed", "reason": "", "target": "", "failed_at": time.time()}
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=()))
    from cron import jobs
    from tools import async_delegation
    from tools.process_registry import process_registry
    from hermes_cli import goals, loops
    monkeypatch.setattr(jobs, "list_jobs", lambda **_: [])
    monkeypatch.setattr(async_delegation, "retirement_inventory", lambda *_: [])
    monkeypatch.setattr(process_registry, "list_sessions", lambda **_: [])
    monkeypatch.setattr(goals, "_get_session_db", lambda: db)
    monkeypatch.setattr(loops, "_get_session_db", lambda: db)
    monkeypatch.setattr("hermes_platform.resolver.locate_command", lambda _: SimpleNamespace(command=("telegram",)))
    monkeypatch.setattr(work, "cli", AsyncMock(return_value=[]))
    yield SimpleNamespace(db=db, runner=runner, source=source, state=state, adapter=adapter, bot=bot, entry=entry)
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", ["bound", "dm_removed", "route_removed"])
async def test_restart_finalizes_absent_topic_with_partial_bindings(runtime, partial):
    r = runtime
    if partial != "bound":
        r.db.delete_telegram_topic_binding(chat_id="101", thread_id="17")
    if partial == "route_removed":
        assert r.runner.session_store.unbind_session(r.entry.session_key, r.entry.session_id)
    await retire.save(r.runner, r.source, r.state)
    before = r.db.get_messages(r.entry.session_id)
    await retire.resume_all(r.runner)
    state = await retire.load(r.runner, r.source)
    assert state is not None and state["phase"] == "done"
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is None
    assert r.runner.session_store.peek_session_id(r.entry.session_key) is None
    assert not r.db._read_all("SELECT * FROM gateway_routing WHERE session_key = ?", (r.entry.session_key,))
    assert r.db.get_session(r.entry.session_id)["session_key"] is None
    assert r.db.get_messages(r.entry.session_id) == before
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()
    r.adapter.send.assert_not_awaited()
    await retire.resume_all(r.runner)
    assert await retire.load(r.runner, r.source) == state
    assert r.db.get_messages(r.entry.session_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["present", "closed", "outage", "open_work", "active_successor", "rebound"])
async def test_absent_recovery_preserves_ambiguous_or_unsettled_topics(runtime, monkeypatch, block):
    r = runtime
    if block == "present":
        monkeypatch.setattr(work, "cli", AsyncMock(return_value=[{"id": "17"}]))
    elif block in {"closed", "outage"}:
        monkeypatch.setattr(work, "cli", AsyncMock(side_effect=RuntimeError(
            "topic closed" if block == "closed" else "network outage")))
    elif block == "open_work":
        monkeypatch.setattr(work, "inventory", AsyncMock(return_value=[{"id": "task:t1", "kind": "task"}]))
    elif block == "active_successor":
        monkeypatch.setattr(work, "receipt", AsyncMock(return_value={"receipt_id": "accepted"}))
        from hermes_cli import loops
        monkeypatch.setattr(loops, "_get_session_db", lambda: r.db)
        source_loop = {"status": "active", "prompt": "Continue source work"}
        r.db.set_meta(f"loop:{r.entry.session_id}", json.dumps(source_loop))
        r.db.create_session("next", source="telegram")
        r.db.set_meta("loop:next", json.dumps({"status": "active", "prompt": "Independent successor work"}))
        r.state["handoffs"] = {"loop": {"receipt_id": "accepted", "item": {"id": "loop", "kind": "loop", "record": source_loop},
                                        "destination": {"session_id": "next", "thread_id": "18"}}}
    elif block == "rebound":
        r.runner.session_store.get_or_create_session(r.source, force_new=True)
    await retire.save(r.runner, r.source, r.state)
    await retire.resume_all(r.runner)
    if block == "active_successor":
        # Old control handoffs are dropped and neither read nor replayed.
        work.receipt.assert_not_awaited()
        assert (await retire.load(r.runner, r.source))["phase"] == "done"
        assert json.loads(r.db.get_meta("loop:next"))["prompt"] == "Independent successor work"
        assert json.loads(r.db.get_meta(f"loop:{r.entry.session_id}"))["status"] == "cleared"
        return
    assert (await retire.load(r.runner, r.source))["phase"] == "failed"
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    assert r.db.get_session(r.entry.session_id)["session_key"] == r.entry.session_key
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()
    r.adapter.send.assert_not_awaited()
    if block == "active_successor":
        assert json.loads(r.db.get_meta("loop:next"))["prompt"] == "Independent successor work"
        assert json.loads(r.db.get_meta(f"loop:{r.entry.session_id}"))["status"] == "active"

@pytest.mark.asyncio
async def test_absent_merge_waits_for_existing_receipt_without_replaying_send(runtime, monkeypatch):
    r = runtime
    item = {"id": "context:next", "kind": "context", "record": {"summary": "Preserve original limits."}}
    dest = {"session_id": "next", "thread_id": "18", "session_key": "next-key"}
    r.state.update(target="Successor", merge_destination=dest,
                   handoffs={item["id"]: {"item": item, "destination": dest, "moved": False,
                                          "receipt_id": "r1", "address": "hermes:default/next"}})
    delivered = False

    async def cli(*args, **kwargs):
        if args[2] == "telegram":
            return []
        assert args[2:5] == ("relay", "--json", "status")
        return {"id": "r1", "target": "hermes:default/next", "status": "replied" if delivered else "posted"}

    command = AsyncMock(side_effect=cli)
    monkeypatch.setattr(work, "cli", command)
    await retire.save(r.runner, r.source, r.state)
    await retire.resume_all(r.runner)
    assert (await retire.load(r.runner, r.source))["phase"] == "failed"
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    delivered = True
    await retire.resume_all(r.runner)
    final = await retire.load(r.runner, r.source)
    assert final is not None and final["phase"] == "done"
    assert final["handoffs"][item["id"]]["moved"] is True
    assert r.db.get_session(r.entry.session_id)["session_key"] is None
    assert [call.args[4] for call in command.await_args_list if call.args[2] == "relay"] == ["status", "status"]
    r.adapter.send.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["379709", "388380", "357517"], indirect=True)
async def test_absence_without_closing_receipt_has_truthful_disposition(runtime):
    r = runtime
    await retire.save(r.runner, r.source, r.state)
    await retire.resume_all(r.runner)
    final = await retire.load(r.runner, r.source)
    assert final is not None and final["phase"] == "done"
    assert "closing_receipt" not in final
    assert final["disposition"]["status"] == "absent_at_finalization"
    assert final["disposition"]["thread_id"] == r.source.thread_id
    assert final["disposition"]["chat_id"] == r.source.chat_id
    assert final["disposition"]["generation"] == r.state["generation"]
    assert final["disposition"]["phase_at_finalization"] == "failed"
    assert final["error"] == "closing failed"
    r.adapter.send.assert_not_awaited()
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["pending", "waiting"])
async def test_waiting_absent_topic_finalizes_without_closing(runtime, monkeypatch, phase):
    r = runtime
    r.state["phase"] = phase
    prepare = AsyncMock(return_value=False)
    monkeypatch.setattr(work, "prepare", prepare)
    await retire.save(r.runner, r.source, r.state)
    before = r.db.get_messages(r.entry.session_id)

    await retire.advance(r.runner, r.source)

    final = await retire.load(r.runner, r.source)
    assert final["phase"] == "done"
    assert final["disposition"]["status"] == "absent_at_finalization"
    assert final["disposition"]["phase_at_finalization"] == phase
    assert final["disposition"]["generation"] == r.state["generation"]
    assert final["disposition"]["chat_id"] == r.source.chat_id
    assert final["disposition"]["thread_id"] == r.source.thread_id
    assert final["disposition"]["observed_at"] > 0
    assert not final.get("closing_attempt") and not final.get("closing_receipt")
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is None
    assert r.runner.session_store.peek_session_id(r.entry.session_key) is None
    assert r.db.get_session(r.entry.session_id)["session_key"] is None
    assert r.db.get_messages(r.entry.session_id) == before
    prepare.assert_not_awaited()
    r.adapter.send.assert_not_awaited()
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_pool_exhaustion_defers_cancelled_goal_before_absent_finalization(runtime, monkeypatch, caplog):
    r = runtime
    r.state["phase"] = "pending"
    r.db.set_meta(f"goal:{r.entry.session_id}", json.dumps({"status": "cancelled", "goal": "Cancelled goal"}))
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("tasks",)))
    failed = False

    async def cli(_runner, _source, *args, **kwargs):
        nonlocal failed
        if args[0] == "tasks" and not failed:
            failed = True
            raise RuntimeError("tasks: EMAXCONNSESSION: connection limit")
        return []

    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=cli))
    retries = []
    monkeypatch.setattr(retire, "_schedule_retry", lambda _runner, _source, delay: retries.append(delay))
    await retire.save(r.runner, r.source, r.state)

    with caplog.at_level("INFO", logger=retire.logger.name):
        await retire.advance(r.runner, r.source)

    pending = await retire.load(r.runner, r.source)
    assert pending["phase"] == "pending" and pending["transient_retries"] == 1
    assert retries == [30]
    assert "transient error" in caplog.text
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    assert r.runner.session_store.peek_session_id(r.entry.session_key) == r.entry.session_id

    await retire.advance(r.runner, r.source)
    final = await retire.load(r.runner, r.source)
    assert final["phase"] == "done"
    assert failed
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is None
    assert r.runner.session_store.peek_session_id(r.entry.session_key) is None
    assert json.loads(r.db.get_meta(f"goal:{r.entry.session_id}"))["status"] == "cancelled"

    await retire.advance(r.runner, r.source)
    assert await retire.load(r.runner, r.source) == final


@pytest.mark.asyncio
async def test_retirement_ignores_legacy_control_owner_without_touching_destination(runtime):
    r = runtime
    source_key = f"goal:{r.entry.session_id}"
    r.db.set_meta(source_key, json.dumps({"status": "paused", "goal": "Old topic work"}))
    r.db.create_session("next", source="telegram")
    next_goal = json.dumps({"status": "active", "goal": "Unrelated work"})
    r.db.set_meta("goal:next", next_goal)
    r.state.update(phase="pending", reason="Retire old topic", owners={"goal": "Other topic"}, handoffs={
        "goal": {"item": {"id": "goal", "kind": "goal"}, "destination": {"session_id": "next"}},
    })
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)

    final = await retire.load(r.runner, r.source)
    assert final is not None and final["phase"] == "done"
    assert not final["handoffs"] and not final.get("owners")
    assert json.loads(r.db.get_meta(source_key))["status"] == "cleared"
    assert r.db.get_meta("goal:next") == next_goal
    r.adapter.send.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "loop"])
@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("status", ["active", "paused"])
async def test_retirement_clears_source_controls_without_handoff(runtime, monkeypatch, kind, present, status):
    r = runtime
    from hermes_cli.goals import GoalManager
    from hermes_cli.loops import LoopManager
    manager = GoalManager if kind == "goal" else LoopManager
    clear = manager.clear
    cleared = []
    def observed_clear(self, **kwargs):
        cleared.append(self)
        return clear(self, **kwargs)
    monkeypatch.setattr(manager, "clear", observed_clear)
    r.state.update(phase="pending", reason="User explicitly stopped work.")
    if present:
        from gateway.platforms.base import SendResult
        r.adapter.send.return_value = SendResult(success=True, message_id="19",
                                                 raw_response={"requested_thread_id": "17"})
        deleted = False

        async def delete(**kwargs):
            nonlocal deleted
            deleted = True
            return True

        async def cli(_runner, _source, *args, **kwargs):
            return [] if deleted or args[0] != "telegram" else [{"id": "17"}]

        r.bot.delete_forum_topic.side_effect = delete
        monkeypatch.setattr(work, "cli", AsyncMock(side_effect=cli))
    if kind == "goal":
        from hermes_cli import goals
        goals.save_goal(r.entry.session_id, goals.GoalState(goal="Retire this work", status=status))
    else:
        from hermes_cli import loops
        loops.save_loop(r.entry.session_id, loops.LoopState(prompt="Retire this loop", status=status))
    r.db.create_session("unrelated", source="telegram")
    unrelated = {"goal": "Keep working elsewhere", "status": "active"}
    r.db.set_meta("goal:unrelated", json.dumps(unrelated))
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)
    r.adapter.handle_message.assert_not_awaited()

    final = await retire.load(r.runner, r.source)
    assert final is not None and final["phase"] == "done"
    if present:
        assert final["closing_receipt"]["message_id"] == "19"
        r.bot.delete_forum_topic.assert_awaited_once()
    record = json.loads(r.db.get_meta(f"{kind}:{r.entry.session_id}"))
    assert record["status"] == "cleared"
    assert len(cleared) == 1
    assert not final.get("cancelled_controls") and not final["handoffs"]
    assert json.loads(r.db.get_meta("goal:unrelated")) == unrelated
    assert await work.inventory(r.runner, r.source, final) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "loop"])
@pytest.mark.parametrize("fence", ["running", "rebound", "generation", "phase"])
async def test_absent_finalization_fences_before_clearing_real_control(runtime, monkeypatch, kind, fence):
    r = runtime
    record = {"status": "active", "goal" if kind == "goal" else "prompt": "Must survive a declined pass"}
    r.db.set_meta(f"{kind}:{r.entry.session_id}", json.dumps(record))
    r.state.update(phase="pending", reason="Topic deletion selected.")
    await retire.save(r.runner, r.source, r.state)

    async def probe(*args, **kwargs):
        # The fence changes after the initial binding check but before finalization.
        if fence == "running":
            r.runner._is_session_running = lambda _: True
        elif fence == "rebound":
            r.runner.session_store.get_or_create_session(r.source, force_new=True)
        else:
            newer = {**r.state, "generation": "new"} if fence == "generation" else {**r.state, "phase": "cancelled"}
            await retire.save(r.runner, r.source, newer, force=True)
        return []

    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=probe))
    assert await retire._finalize_absent(r.runner, r.source, r.state, r.bot)
    assert json.loads(r.db.get_meta(f"{kind}:{r.entry.session_id}")) == record
    final = await retire.load(r.runner, r.source)
    assert final is not None and not final.get("cancelled_controls")
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    r.bot.delete_forum_topic.assert_not_awaited()
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_inventory_treats_cancelled_goal_as_terminal(runtime):
    r = runtime
    r.db.set_meta(f"goal:{r.entry.session_id}", json.dumps({"status": "cancelled", "goal": "Already stopped"}))
    assert await work.inventory(r.runner, r.source, r.state) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "loop"])
@pytest.mark.parametrize("path", ["absent", "prepare"])
async def test_real_inbox_blocks_control_clear_until_work_settles(runtime, monkeypatch, kind, path):
    r = runtime
    record = {"status": "active", "goal" if kind == "goal" else "prompt": "Keep working until safe to retire"}
    r.db.set_meta(f"{kind}:{r.entry.session_id}", json.dumps(record))
    r.state.update(phase="pending", reason="Topic deletion selected.")
    await retire.save(r.runner, r.source, r.state)
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("tasks",)))
    settled, inbox_reads = False, 0

    async def cli(_runner, _source, *args, **kwargs):
        nonlocal inbox_reads
        if args[0] != "tasks" or args[2] != "inbox":
            return []
        inbox_reads += 1
        # In prepare(), work can appear after the initial owner-selection pass.
        if not settled and (path == "absent" or inbox_reads > 1):
            return [{"id": "task1", "title": "Unsettled inbox work", "status": "waiting"}]
        return []

    monkeypatch.setattr(work, "cli", cli)
    if path == "absent":
        await retire.advance(r.runner, r.source)
    else:
        with pytest.raises(RuntimeError, match="Open work still points"):
            await work.prepare(r.runner, r.source, r.state)
    pending = await retire.load(r.runner, r.source)
    assert pending is not None and pending["phase"] == "pending" and not pending.get("cancelled_controls")
    assert json.loads(r.db.get_meta(f"{kind}:{r.entry.session_id}")) == record
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    assert r.runner.session_store.peek_session_id(r.entry.session_key) == r.entry.session_id
    r.adapter.send.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()

    settled = True
    if path == "prepare":
        assert await work.prepare(r.runner, r.source, pending)
    await retire.advance(r.runner, r.source)
    final = await retire.load(r.runner, r.source)
    assert final is not None and final["phase"] == "done" and not final.get("cancelled_controls")
    assert json.loads(r.db.get_meta(f"{kind}:{r.entry.session_id}"))["status"] == "cleared"
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is None
    assert r.runner.session_store.peek_session_id(r.entry.session_key) is None


@pytest.mark.asyncio
async def test_real_inventory_keeps_running_process_as_blocking_work(runtime, monkeypatch):
    r = runtime
    from tools.process_registry import ProcessRegistry, ProcessSession, process_registry
    registry = ProcessRegistry()
    registry._running = {"proc-live": ProcessSession(id="proc-live", command="build", owner_task_id="old",
                                                       session_key=r.runner._session_key_for_source(r.source))}
    monkeypatch.setattr(process_registry, "list_sessions", registry.list_sessions)
    items = await work.inventory(r.runner, r.source, r.state)
    assert {item["id"] for item in items} == {"process:proc-live"}
    await retire.save(r.runner, r.source, r.state)
    await retire.advance(r.runner, r.source)
    assert (await retire.load(r.runner, r.source))["phase"] != "done"
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_inventory_claim_blocks_cancellation_and_finalization(runtime, monkeypatch):
    r = runtime
    from hermes_cli import goals
    goals.save_goal(r.entry.session_id, goals.GoalState(goal="Pending cancelled work", status="active"))
    r.state.update(phase="pending", reason="User stopped work.")
    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("tasks",)))

    async def cli(_runner, _source, *args, **kwargs):
        return [{"id": "claim1"}] if args[0] == "tasks" else []

    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=cli))
    await retire.save(r.runner, r.source, r.state)
    with pytest.raises(work.WorkInProgress):
        await work.inventory(r.runner, r.source, r.state)
    await retire.advance(r.runner, r.source)
    assert (await retire.load(r.runner, r.source))["phase"] == "pending"
    assert json.loads(r.db.get_meta(f"goal:{r.entry.session_id}"))["status"] == "active"
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["inventory", "merge", "handoff"])
async def test_waiting_absent_topic_keeps_unsettled_work(runtime, monkeypatch, block):
    r = runtime
    r.state["phase"] = "waiting"
    prepare = AsyncMock(return_value=False)
    monkeypatch.setattr(work, "prepare", prepare)
    if block == "inventory":
        monkeypatch.setattr(work, "inventory", AsyncMock(return_value=[{"id": "task:t1", "kind": "task"}]))
    elif block == "merge":
        r.state["target"] = "Successor"
    else:
        monkeypatch.setattr(work, "settle_handoffs", AsyncMock(side_effect=work.HandoffPending("Not delivered")))
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)

    state = await retire.load(r.runner, r.source)
    if block == "merge":
        # A merge without its saved destination and context receipt surfaces, unbound and unsent.
        assert state.pop("disposition")["status"] == "merge_receipt_missing"
    assert state == r.state
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    assert r.runner.session_store.peek_session_id(r.entry.session_key) == r.entry.session_id
    prepare.assert_not_awaited()
    r.adapter.send.assert_not_awaited()
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", ["present", "outage"])
async def test_waiting_unconfirmed_absence_still_prepares(runtime, monkeypatch, probe):
    r = runtime
    r.state["phase"] = "waiting"
    lookup = AsyncMock(return_value=[{"id": "17"}])
    if probe == "outage":
        lookup.side_effect = RuntimeError("network outage")
    monkeypatch.setattr(work, "cli", lookup)
    prepare = AsyncMock(return_value=False)
    monkeypatch.setattr(work, "prepare", prepare)
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)

    prepare.assert_awaited_once_with(r.runner, r.source, r.state)
    assert await retire.load(r.runner, r.source) == r.state
    assert r.runner.session_store.peek_session_id(r.entry.session_key) == r.entry.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", ["closing_attempt", "closing_receipt"])
async def test_waiting_closing_evidence_skips_passive_finalization(runtime, monkeypatch, closing):
    r = runtime
    r.state.update(phase="waiting", **{closing: {"message_id": "10"} if closing == "closing_receipt" else 1.0})
    prepare = AsyncMock(return_value=False)
    monkeypatch.setattr(work, "prepare", prepare)
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)

    work.cli.assert_not_awaited()
    prepare.assert_awaited_once_with(r.runner, r.source, r.state)
    assert await retire.load(r.runner, r.source) == r.state
    assert r.runner.session_store.peek_session_id(r.entry.session_key) == r.entry.session_id
    r.adapter.send.assert_not_awaited()
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


def test_partial_unbind_refuses_rebound_persistent_route(runtime):
    r = runtime
    r.db.create_session("new-owner", source="telegram")
    r.db.save_gateway_routing_entry(r.entry.session_key, json.dumps({"session_id": "new-owner"}), scope="other-scope")
    assert not r.db.unbind_gateway_session_peer(r.entry.session_key, r.entry.session_id)
    assert r.db.get_session(r.entry.session_id)["session_key"] == r.entry.session_key
    assert r.db.load_gateway_routing_entry(r.entry.session_key, scope="other-scope") is not None
    assert r.db.get_messages(r.entry.session_id)


@pytest.mark.asyncio
async def test_failed_retirement_of_a_replaced_conversation_is_not_retried(runtime, monkeypatch):
    """Auto-retry retires only the conversation the user asked to retire, never a /new successor."""
    r = runtime
    r.state["failed_at"] = 1.0
    monkeypatch.setattr(work, "cli", AsyncMock(return_value=[{"id": "17"}]))
    r.runner.session_store.get_or_create_session(r.source, force_new=True)
    await retire.save(r.runner, r.source, r.state)
    await retire.resume_all(r.runner)
    state = await retire.load(r.runner, r.source)
    assert state["phase"] == "failed" and state["generation"] == "gen" and not state.get("auto_retries")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["failed", "pending"])
async def test_absent_merge_without_saved_destination_surfaces_missing_receipt(runtime, phase):
    """471004: a gone topic whose requested merge has no saved destination pin is surfaced, not left
    silently pending or marked done. Nothing is sent, unbound or retried, and the phase is unchanged."""
    r = runtime
    context = {"item": {"id": "context:next", "kind": "context"}, "receipt_id": "r1", "moved": True,
               "address": "hermes:default/next", "destination": {"session_id": "next", "thread_id": "18"}}
    r.state.update(phase=phase, target="Successor", handoffs={"context:next": context},
                   error="Preparation failed", failed_at=time.time() - 3600)
    await retire.save(r.runner, r.source, r.state)
    for _ in range(2):
        await retire.resume_all(r.runner)
    state = await retire.load(r.runner, r.source)
    assert state["phase"] == phase and state["generation"] == "gen" and not state.get("auto_retries")
    assert state["disposition"]["status"] == "merge_receipt_missing"
    assert state["disposition"]["generation"] == "gen" and "Successor" in state["disposition"]["message"]
    assert state["handoffs"] == {"context:next": context}
    assert r.db.get_telegram_topic_binding(chat_id="101", thread_id="17") is not None
    assert r.db.get_session(r.entry.session_id)["session_key"] == r.entry.session_key
    observed = state["disposition"]["observed_at"]
    await retire.resume_all(r.runner)
    assert (await retire.load(r.runner, r.source))["disposition"]["observed_at"] == observed
    r.adapter.send.assert_not_awaited()
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()

@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["pending", "failed"])
async def test_missing_merge_holds_across_activity_and_probe_failures(runtime, phase, monkeypatch):
    r = runtime
    r.state.update(target="Successor", phase=phase, auto_retries=2)
    await retire.save(r.runner, r.source, r.state)
    stale = await retire.load(r.runner, r.source)
    await retire.resume_all(r.runner)
    marker = (await retire.load(r.runner, r.source))["disposition"]
    if phase == "failed":
        stale["user_active_at"] = time.time()
        await retire.save(r.runner, r.source, stale)
    probe = AsyncMock(side_effect=TimeoutError("probe timed out"))
    monkeypatch.setattr(retire, "_probe_deleted", probe)
    await retire.resume_all(r.runner)
    state = await retire.load(r.runner, r.source)
    assert state["disposition"] == marker and state["phase"] == phase
    probe.assert_not_awaited()
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["admit", "refuse", "decide", "cancel", "tool_cancel"])
async def test_missing_merge_fences_queued_preparation(runtime, callback, monkeypatch):
    r = runtime
    r.state.update(target="Successor", phase="waiting", preparation={"items": []})
    await retire.save(r.runner, r.source, r.state)
    event = SimpleNamespace(source=r.source, internal=True, metadata={
        "gateway_session_id": r.entry.session_id, "retirement_generation": "gen"})
    await retire.resume_all(r.runner)
    held = await retire.load(r.runner, r.source)
    assert held["disposition"]["status"] == "merge_receipt_missing"
    if callback == "admit":
        assert await retire.intercept(r.runner, event) == ""
    elif callback == "refuse":
        await retire.record_preparation_refusal(r.runner, event, "busy")
    elif callback == "tool_cancel":
        from tools import telegram_topic_tool as topic

        async def dispatch(runner, make_coro, error):
            return await make_coro()

        monkeypatch.setattr("gateway.outbound.send._dispatch_on_gateway_loop", dispatch)
        monkeypatch.setattr(topic, "_live_runner", lambda: r.runner)
        monkeypatch.setattr(topic, "_calling_source", lambda _: r.source)
        from gateway.session_state import TurnState
        r.runner._session_state = lambda _: SimpleNamespace(turn=TurnState(event=event))
        result = json.loads(await topic.telegram_topic_tool({"action": "cancel_retire"}))
        assert "superseded" in result.get("error", ""), result
    else:
        with pytest.raises(retire.TopicRequestError, match="superseded"):
            await retire.request(r.runner, r.source, generation="gen", reason="changed", cancel=callback == "cancel")
    assert await retire.load(r.runner, r.source) == held
    await retire.request(r.runner, r.source, cancel=True)
    assert (await retire.load(r.runner, r.source))["phase"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("running", ["preparation", "operator"])
async def test_tool_fences_the_running_follow_up_not_the_chain_opener(runtime, running, monkeypatch):
    from gateway.platforms.base import MessageEvent
    from gateway.session_state import TurnState
    from tools import telegram_topic_tool as topic

    r = runtime
    r.state.update(target="Successor", phase="waiting", preparation={"items": []})
    await retire.save(r.runner, r.source, r.state)
    await retire.resume_all(r.runner)
    held = await retire.load(r.runner, r.source)
    assert held["disposition"]["status"] == "merge_receipt_missing"
    preparation = MessageEvent(text="prepare", source=r.source, internal=True,
                               metadata={"retirement_generation": "gen"})
    operator = MessageEvent(text="cancel the retirement", source=r.source)
    turn = TurnState(event=operator if running == "preparation" else preparation)

    async def dispatch(runner, make_coro, error):
        return await make_coro()

    monkeypatch.setattr("gateway.outbound.send._dispatch_on_gateway_loop", dispatch)
    monkeypatch.setattr(topic, "_live_runner", lambda: r.runner)
    monkeypatch.setattr(topic, "_calling_source", lambda _: r.source)
    r.runner._session_state = lambda _: SimpleNamespace(turn=turn)
    with turn.running_follow_up(preparation if running == "preparation" else operator):
        result = json.loads(await topic.telegram_topic_tool({"action": "cancel_retire"}))
    if running == "preparation":
        assert "superseded" in result.get("error", ""), result
        assert await retire.load(r.runner, r.source) == held
    else:
        assert result.get("status") == "cancelled", result
        assert (await retire.load(r.runner, r.source))["phase"] == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["waiting", "pending", "failed"])
async def test_held_row_refuses_late_input_quietly_in_every_phase(runtime, phase):
    from gateway.platforms.base import MessageEvent

    r = runtime
    r.state.update(target="Successor", phase=phase, preparation={"items": []}, auto_retries=5)
    await retire.save(r.runner, r.source, r.state)
    user = MessageEvent(text="late message", source=r.source)
    # Positive control: an ordinary failure admits the user so the agent can retry or cancel.
    assert await retire.intercept(r.runner, user) == (None if phase == "failed" else retire.NOTICE)
    await retire.resume_all(r.runner)
    held = await retire.load(r.runner, r.source)
    assert held["disposition"]["status"] == "merge_receipt_missing" and held["phase"] == phase
    assert await retire.intercept(r.runner, user) == ""
    assert await retire.load(r.runner, r.source) == held
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_row_input_read_before_the_hold_commits_is_refused_quietly(runtime, monkeypatch):
    """The absence hold may commit between intercept's read and its activity save."""
    from gateway.platforms.base import MessageEvent

    r = runtime
    r.state.update(target="Successor", phase="failed", preparation={"items": []}, auto_retries=5)
    await retire.save(r.runner, r.source, r.state)
    stale = await retire.load(r.runner, r.source)
    await retire.resume_all(r.runner)
    held = await retire.load(r.runner, r.source)
    assert held["disposition"]["status"] == "merge_receipt_missing" and "disposition" not in stale
    real_load = retire.load
    reads = iter([stale])

    async def interleaved(runner, source):
        return next(reads, None) or await real_load(runner, source)

    monkeypatch.setattr(retire, "load", interleaved)
    user = MessageEvent(text="late message", source=r.source)
    assert await retire.intercept(r.runner, user) == ""
    after = await real_load(r.runner, r.source)
    assert after["disposition"] == held["disposition"] and after["phase"] == "failed"
    r.adapter.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [True, False])
async def test_in_band_drain_drops_a_preparation_queued_before_the_hold(runtime, held, monkeypatch):
    """The in-band follow-up drain bypasses admission: it must recheck the queued preparation."""
    from gateway import run_turn_followup_ack as ack
    from gateway.platforms.base import MessageEvent, ProcessingOutcome
    from gateway.run_turn import GatewayTurnMixin
    from gateway.session_state import TurnState
    from gateway.turn_context import TurnContext

    r = runtime
    r.state.update(target="Successor", phase="waiting", preparation={"items": []})
    await retire.save(r.runner, r.source, r.state)
    preparation = MessageEvent(text="prepare", source=r.source, internal=True, message_id="m1",
                               metadata={"retirement_generation": "gen"})
    if held:
        await retire.resume_all(r.runner)
        assert (await retire.load(r.runner, r.source))["disposition"]["status"] == "merge_receipt_missing"
    hooks = []

    async def hook(adapter, event, name, *args):
        hooks.append((event, name, *args))

    async def in_executor(fn, *args):
        return fn(*args)

    monkeypatch.setattr(ack, "_run_followup_processing_hook", hook)
    turn = TurnState(event=preparation)
    runner = r.runner
    runner._MAX_INTERRUPT_DEPTH = 5
    runner._session_state = lambda _: SimpleNamespace(turn=turn, conversation=SimpleNamespace())
    runner._run_in_executor_with_context = in_executor
    runner._prepare_profile_scoped_inbound_message_text = AsyncMock(side_effect=lambda **kw: kw["event"].text)
    runner._reply_anchor_for_event = lambda event: None
    runner._pinned_channel_inputs = lambda key, prompt, source, **kw: (prompt, source)
    runner._persist_prompt_pins = AsyncMock()
    runner._intake_adapter_for = lambda source: r.adapter
    runner._quiet_turn_progress = lambda event: True
    runner._refresh_agent_cache_message_count = AsyncMock()
    runner._post_turn_goal_identity = lambda event, **_: {}
    runner._run_agent = AsyncMock(return_value={"final_response": "", "messages": []})
    ctx = TurnContext(source=r.source, session_key=r.entry.session_key, session_id=r.entry.session_id,
                      run_generation=1, history=[])
    await GatewayTurnMixin._run_agent_queued_followup(
        runner, ctx, r.adapter, preparation.text, preparation, "", {"interrupted": True, "messages": []}, None)
    assert runner._run_agent.await_count == (0 if held else 1)
    assert hooks[0][1] == "on_processing_start"
    assert hooks[-1][1:] == ("on_processing_complete", ProcessingOutcome.SUCCESS)
    r.adapter.send.assert_not_awaited()


def _seed_card(card, key="task:4192554e"):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    kb.init_db()
    with connect_closing() as conn:
        card_id = kb.create_task(conn, title="#5357 Ship alert copy", assignee="default", idempotency_key=key)
        if card.startswith("done"):
            kb.complete_task(conn, card_id, summary="Shipped")
        elif card == "archived":
            kb.archive_task(conn, card_id)
    return card_id


TASK = {"id": "4192554e", "title": "Ship alert copy", "number": 5357}


def _ledger(monkeypatch, *, inbox, status, available=True):
    async def cli(_runner, _source, *args, **kwargs):
        if args[0] == "tasks" and "inbox" in args:
            return [TASK] if inbox else []
        if args[0] == "tasks" and "show" in args:
            return {"id": TASK["id"], "status": status}
        return []

    monkeypatch.setattr(work, "locate_command", lambda _: SimpleNamespace(command=("tasks",) if available else ()))
    monkeypatch.setattr(work, "cli", AsyncMock(side_effect=cli))
    receipt = AsyncMock(side_effect=work.HandoffPending("kanban_required"))
    transfer = AsyncMock()
    monkeypatch.setattr(work, "receipt", receipt)
    monkeypatch.setattr(work, "transfer", transfer)
    return receipt, transfer


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "board"))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)


def _saved_task_handoff(r):
    r.state.update(phase="pending", handoffs={"task:4192554e": {
        "item": {"id": "task:4192554e", "kind": "task", "title": TASK["title"], "record": TASK},
        "destination": {"session_id": "owner"}, "moved": False}})


@pytest.mark.asyncio
@pytest.mark.parametrize("card", ["running", "done_task_open", "done_task_closed", "archived", "none"])
async def test_absent_topic_hands_an_unsent_task_to_its_kanban_card(runtime, monkeypatch, board, card):
    """A task the ledger only lets agents move by Kanban card settles from that card, sending nothing."""
    r = runtime
    _saved_task_handoff(r)
    closed = card == "done_task_closed"
    receipt, transfer = _ledger(monkeypatch, inbox=not closed, status="completed" if closed else "todo")
    card_id = _seed_card(card) if card != "none" else None
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)

    state = await retire.load(r.runner, r.source)
    handoff = state["handoffs"]["task:4192554e"]
    if card in {"archived", "none"}:
        assert "kanban_card" not in handoff and state["phase"] == "pending"
        receipt.assert_awaited_once()
    else:
        assert handoff["kanban_card"] == card_id and not handoff["moved"]
        receipt.assert_not_awaited()
        if card == "done_task_open":
            assert state["phase"] == "pending"  # The bridge has not closed the task yet.
        else:
            assert state["phase"] == "done"
            assert state["disposition"]["status"] == "absent_at_finalization"
    transfer.assert_not_awaited()
    r.adapter.send.assert_not_awaited()
    r.bot.send_message.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", ["left_inbox_open", "tasks_cli_missing"])
async def test_done_card_holds_until_the_ledger_shows_the_task_closed(runtime, monkeypatch, board, ledger):
    """Leaving the source inbox (an unaccepted offer) is not closure, and no ledger read is no proof."""
    r = runtime
    _saved_task_handoff(r)
    receipt, transfer = _ledger(monkeypatch, inbox=False, status="todo", available=ledger == "left_inbox_open")
    if ledger == "tasks_cli_missing":
        async def unavailable(_runner, _source, *args, **_kwargs):
            if args[0] == "tasks":
                raise RuntimeError("tasks is unavailable")
            return []
        monkeypatch.setattr(work, "cli", AsyncMock(side_effect=unavailable))
    card_id = _seed_card("done")
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)

    state = await retire.load(r.runner, r.source)
    assert state["phase"] == "pending" and "disposition" not in state
    assert state["handoffs"]["task:4192554e"]["kanban_card"] == card_id
    receipt.assert_not_awaited()
    transfer.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("card", ["done", "created_after_discovery"])
async def test_live_retirement_never_dispatches_a_card_owned_task(runtime, monkeypatch, board, card):
    """A selected owner must not receive an assignment or FYI for a task its card owns."""
    r = runtime
    receipt, transfer = _ledger(monkeypatch, inbox=True, status="todo")
    monkeypatch.setattr(retire, "_recover_retirement", AsyncMock(return_value=False))
    monkeypatch.setattr(retire, "_has_telegram_cli", lambda: True)
    monkeypatch.setattr(retire, "_close_for_deletion", AsyncMock(return_value=None))
    dest = {"session_id": "owner", "session_key": "owner-key", "thread_id": "99", "title": "Owner"}
    monkeypatch.setattr(work, "destination", AsyncMock(return_value=dest))
    queued = AsyncMock(return_value=False)
    monkeypatch.setattr("gateway.telegram_retire_prepare.queue_preparation", queued)
    r.state.update(phase="pending", reason="Done here", owners={"task:4192554e": "Owner"})
    if card == "done":
        _seed_card("done")
    else:
        real = work.inventory

        async def discover_then_card(*args, **kwargs):
            items = await real(*args, **kwargs)
            if not any(h.get("kanban_card") for h in r.state["handoffs"].values()) and items:
                _seed_card("running")
            return items
        monkeypatch.setattr(work, "inventory", discover_then_card)
    await retire.save(r.runner, r.source, r.state)

    await retire.advance(r.runner, r.source)

    receipt.assert_not_awaited()
    transfer.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()
    state = await retire.load(r.runner, r.source)
    assert state["phase"] != "failed", state.get("error")
    if card == "done":
        assert "kanban-task-bridge" in queued.await_args.kwargs["busy"]
    else:
        assert state["handoffs"]["task:4192554e"]["kanban_card"]


def test_card_lookup_honors_the_pinned_board(monkeypatch, board, tmp_path):
    """A gateway whose environment pins HERMES_KANBAN_DB reads that board, not the default file."""
    from hermes_cli import kanban_db as kb
    _seed_card("running", key="task:unpinned")
    pinned = tmp_path / "pinned" / "kanban.db"
    pinned.parent.mkdir()
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    card_id = _seed_card("running")
    assert kb.kanban_db_path() == pinned

    owned = work.kanban_owned_tasks(["4192554e", "unpinned"])

    assert set(owned) == {"4192554e"} and owned["4192554e"][0] == card_id


@pytest.mark.asyncio
async def test_card_marker_keeps_activity_written_during_the_board_read(runtime, monkeypatch, board):
    """The marker merges into the current row, so a concurrent user_active_at is not erased."""
    r = runtime
    _saved_task_handoff(r)
    r.state["phase"] = "failed"
    await retire.save(r.runner, r.source, r.state)
    card_id = _seed_card("running")
    real = work.kanban_owned_tasks

    def read_while_user_writes(task_ids):
        current = r.db.get_meta(retire.state_key(r.source))
        row = json.loads(current)
        row["user_active_at"] = 123.0
        r.db.set_meta(retire.state_key(r.source), json.dumps(row))
        return real(task_ids)
    monkeypatch.setattr(work, "kanban_owned_tasks", read_while_user_writes)

    await work.settle_handoffs(r.runner, r.source, r.state)

    state = await retire.load(r.runner, r.source)
    assert state["user_active_at"] == 123.0
    assert state["handoffs"]["task:4192554e"]["kanban_card"] == card_id


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["left_inbox_open", "tasks_cli_missing"])
async def test_done_card_found_by_discovery_holds_on_the_next_pass(runtime, monkeypatch, board, later):
    """A done card first seen in the inbox, with no saved handoff, still needs closure proof later."""
    r = runtime
    r.state.update(phase="pending", handoffs={})
    receipt, transfer = _ledger(monkeypatch, inbox=True, status="todo")
    card_id = _seed_card("done")
    await retire.save(r.runner, r.source, r.state)
    await retire.advance(r.runner, r.source)
    _ledger(monkeypatch, inbox=False, status="todo", available=later == "left_inbox_open")
    if later == "tasks_cli_missing":
        async def unavailable(_runner, _source, *args, **_kwargs):
            if args[0] == "tasks":
                raise RuntimeError("tasks is unavailable")
            return []
        monkeypatch.setattr(work, "cli", AsyncMock(side_effect=unavailable))

    await retire.advance(r.runner, r.source)

    state = await retire.load(r.runner, r.source)
    assert state["phase"] == "pending" and "disposition" not in state
    assert state["handoffs"]["task:4192554e"]["kanban_card"] == card_id
    receipt.assert_not_awaited()
    transfer.assert_not_awaited()
    r.bot.delete_forum_topic.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_activity_save_after_the_marker_keeps_the_card_owner(runtime, monkeypatch, board):
    """User input that read the row before the marker committed must not erase it when it saves."""
    r = runtime
    _saved_task_handoff(r)
    r.state["phase"] = "failed"
    await retire.save(r.runner, r.source, r.state)
    stale = await retire.load(r.runner, r.source)
    card_id = _seed_card("running")
    await work.settle_handoffs(r.runner, r.source, r.state)

    stale["user_active_at"] = 123.0
    await retire.save(r.runner, r.source, stale)

    state = await retire.load(r.runner, r.source)
    assert state["user_active_at"] == 123.0
    assert state["handoffs"]["task:4192554e"]["kanban_card"] == card_id


@pytest.mark.asyncio
async def test_activity_written_during_the_board_read_survives_a_later_handoff_save(runtime, monkeypatch, board):
    """The next handoff's whole-row save in the same pass keeps activity the marker preserved."""
    r = runtime
    _saved_task_handoff(r)
    r.state["handoffs"]["cron:job"] = {"item": {"id": "cron:job", "kind": "cron", "title": "Job", "record": {}},
                                       "destination": {"session_id": "owner"}, "moved": False}
    r.state["phase"] = "failed"
    await retire.save(r.runner, r.source, r.state)
    _seed_card("running")
    monkeypatch.setattr(work, "receipt", AsyncMock(return_value={"receipt_id": "r1"}))
    monkeypatch.setattr(work, "transfer", AsyncMock())
    real = work.kanban_owned_tasks

    def read_while_user_writes(task_ids):
        row = json.loads(r.db.get_meta(retire.state_key(r.source)))
        row["user_active_at"] = 123.0
        r.db.set_meta(retire.state_key(r.source), json.dumps(row))
        return real(task_ids)
    monkeypatch.setattr(work, "kanban_owned_tasks", read_while_user_writes)

    await work.settle_handoffs(r.runner, r.source, r.state)

    state = await retire.load(r.runner, r.source)
    assert state["user_active_at"] == 123.0
    assert state["handoffs"]["cron:job"]["moved"] and state["handoffs"]["task:4192554e"]["kanban_card"]


@pytest.mark.asyncio
async def test_refused_card_marker_dispatches_nothing(runtime, monkeypatch, board):
    """Proven card ownership never becomes a send when the saved handoff changed under the read."""
    r = runtime
    _saved_task_handoff(r)
    await retire.save(r.runner, r.source, r.state)
    _seed_card("running")
    receipt, transfer = AsyncMock(return_value={"receipt_id": "r1"}), AsyncMock()
    monkeypatch.setattr(work, "receipt", receipt)
    monkeypatch.setattr(work, "transfer", transfer)
    real = work.kanban_owned_tasks

    def read_while_another_pass_starts(task_ids):
        row = json.loads(r.db.get_meta(retire.state_key(r.source)))
        row["handoffs"]["task:4192554e"]["receipt_id"] = "other"
        r.db.set_meta(retire.state_key(r.source), json.dumps(row))
        return real(task_ids)
    monkeypatch.setattr(work, "kanban_owned_tasks", read_while_another_pass_starts)

    with pytest.raises(RuntimeError, match="nothing was sent"):
        await work.settle_handoffs(r.runner, r.source, r.state)

    receipt.assert_not_awaited()
    transfer.assert_not_awaited()
