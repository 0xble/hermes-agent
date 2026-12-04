"""A reaction-origin turn cannot act on an exact pending draft; a human approval can."""
import asyncio

import pytest

from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")


@pytest.mark.asyncio
async def test_queued_reaction_does_not_confirm_exact_draft(monkeypatch):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_results import execution_result
    from hermes_state_runtime import list_session_admissions
    from plugins.platforms.telegram.adapter import TelegramAdapter
    from tests.fakes.runtime_owner import initialize_session_authority
    from tools.registry import ToolRegistry

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    runner = GatewayRunner(GatewayConfig())
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="42:fixture", typing_indicator=False))
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._gateway_loop = asyncio.get_running_loop()
    runner._running = True
    adapter.gateway_runner = runner
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id="42", chat_type="dm", user_id="42")
    key = runner.session_store._generate_session_key(source)

    async def send(chat_id, content, reply_to=None, metadata=None):
        assert str(chat_id) == "42"
        return SendResult(success=True, message_id="fixture-reply")

    monkeypatch.setattr(adapter, "send", send)
    draft = {"recipient": "recipient@example.invalid", "text": "Exact draft awaiting approval"}
    pending = [draft]
    outbox = []
    results = []
    tools = ToolRegistry()

    def send_exact(args):
        assert args == draft and pending == [draft]
        outbox.append(pending.pop())
        return "sent"

    tools.register("fixture_send", "fixture", {"name": "fixture_send", "parameters": {
        "type": "object", "properties": {"recipient": {"type": "string"}, "text": {"type": "string"}},
        "required": ["recipient", "text"],
    }}, send_exact)

    async def turn(event, source, quick_key, run_generation):
        if event.text in {"Proceed as recommended.", "Yes, send that exact draft."}:
            # Simulate the same model decision in both turns; the persisted provenance, not
            # prompt wording, must stop the dispatcher from reaching the draft handler.
            results.append((event.text, event.allow_gateway_control, await runner._run_in_executor_with_context(
                tools.dispatch, "fixture_send", draft,
            )))
        captured = execution_result.get()
        if captured is not None:
            captured["result"] = {"final_response": "fixture-reply", "messages": []}
        return "fixture-reply"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    await adapter.handle_message(MessageEvent(text="Prepare a draft", source=source, message_id="100"))
    await async_wait_until(lambda: runner.session_store.lookup_by_session_key(key) is not None,
                           timeout=10, what="initial human session creation")
    sid = runner.session_store.lookup_by_session_key(key).session_id
    owner = authority.logical_owner(sid)

    def rows():
        return list_session_admissions(authority.db, session_id=owner, pending_only=False)

    await async_wait_until(lambda: any(r["status"] == "terminal" and r["outcome"] == "completed" for r in rows()),
                           timeout=10, what="the initial human turn")
    live = authority.sessions[owner]
    await async_wait_until(lambda: live.task is not None and live.task.done(),
                           timeout=10, what="the initial drain to go idle")

    scheduled = []
    # Stop at the durable boundary. Resume from the persisted row, not from an
    # adapter waiter or from the original MessageEvent's Python attributes.
    with monkeypatch.context() as pause:
        pause.setattr(authority, "_schedule", scheduled.append)
        async def inject(correlation_id, expected=None):
            # The public plugin route: the producer names the reaction by its dedupe key.
            handle = runner._schedule_plugin_message_injection(
                content="Proceed as recommended.", plugin_id="reaction-prompts", session_key=key,
                await_dispatch=True, correlation_id=correlation_id)
            return (await handle).accepted
        assert await inject("not-a-reaction-key") is False  # no committed reaction identity: refused
        assert await inject("seen:" + "a" * 64) is True
        assert await inject("seen:" + "a" * 64) is False  # the same reaction again: refused, one row
        # Stale target: /new rebinds the key after the reaction is scheduled and before dispatch.
        stale = runner._schedule_plugin_message_injection(
            content="Proceed as recommended.", plugin_id="reaction-prompts", session_key=key,
            await_dispatch=True, correlation_id="seen:" + "c" * 64)
        lookup = runner.async_session_store.lookup_by_session_key
        rebound = runner.session_store.lookup_by_session_key(key)

        async def after_new(session_key):
            entry = await lookup(session_key)
            return entry if entry is None else type(entry)(**{**vars(entry), "session_id": "after-new"})
        pause.setattr(runner.async_session_store, "lookup_by_session_key", after_new)
        assert (await stale).accepted is False
        pause.setattr(runner.async_session_store, "lookup_by_session_key", lookup)
        assert runner.session_store.lookup_by_session_key(key).session_id == rebound.session_id
        queued = [r for r in rows() if r["status"] == "queued"]
        assert len(queued) == 1 and not outbox
        assert queued[0]["payload"]["native_text_v1"]["automation"]["reaction_session_id"] == sid
    # Gateway restart: a new runtime epoch recovers the stored row, then it replays from the FIFO.
    from hermes_state_runtime import recover_session_inputs
    from tests.fakes.runtime_owner import begin_runtime_epoch
    authority.epoch = begin_runtime_epoch(authority.db, instance_id="restarted")
    recover_session_inputs(authority.db, epoch=authority.epoch)
    assert [r["admission_id"] for r in rows() if r["status"] == "queued"] == [queued[0]["admission_id"]]
    authority._schedule(scheduled[0])
    await async_wait_until(lambda: any(r["admission_id"] == queued[0]["admission_id"]
                                       and r["status"] == "terminal" and r["outcome"] == "completed" for r in rows()),
                           timeout=10, what="the stored reaction turn")
    assert len(results) == 1 and results[0][:2] == ("Proceed as recommended.", False)
    assert "emoji reaction" in str(results[0][2])
    assert pending == [draft] and not outbox

    await adapter.handle_message(MessageEvent(text="Yes, send that exact draft.", source=source, message_id="101"))
    await async_wait_until(lambda: len(outbox) == 1, timeout=10, what="explicit human approval")
    await async_wait_until(lambda: len(results) == 2, timeout=10, what="the human turn's tool result")
    assert results[-1] == ("Yes, send that exact draft.", True, "sent")
    assert outbox == [draft] and not pending


def test_reaction_turn_policy_classifies_every_tool_and_denies_the_rest():
    import json
    import model_tools  # registers every built-in tool
    from agent.inline_tool_executors import _RAW_INLINE_TOOL_EXECUTORS
    from tools.hosted_tool_policy import (
        REACTION_TURN_ALLOWLIST, REACTION_TURN_DENYLIST, hosted_tool_refusal, reaction_origin_turn,
    )
    from tools.registry import registry

    assert not REACTION_TURN_ALLOWLIST & REACTION_TURN_DENYLIST
    unclassified = (set(registry.get_all_tool_names()) | set(_RAW_INLINE_TOOL_EXECUTORS)) \
        - REACTION_TURN_ALLOWLIST - REACTION_TURN_DENYLIST
    assert not unclassified, f"classify for reaction-origin turns: {sorted(unclassified)}"
    assert hosted_tool_refusal("send_email_probe") is None
    with reaction_origin_turn():
        for name in ("goal_set", "loop_set", "cronjob_manage", "todo_list", "read_file", "write_file", "patch"):
            assert hosted_tool_refusal(name) is None, name
        for name in ("react", "kanban_create", "telegram_topic", "message_agent", "browser_vault", "delegate_task",
                     "skill_manage", "mcp_gmail_send", "connector_pay", "brand_new_outbound_tool"):
            assert "emoji reaction" in hosted_tool_refusal(name), name
        assert json.loads(registry.dispatch("todo_list", {"todos": [{"id": "1", "content": "x", "status": "pending"}]}))
        assert "emoji reaction" in registry.dispatch("react", {})


def test_reaction_identity_covers_rows_queued_before_the_policy():
    import json
    from gateway.run_plugin_injection import reaction_admission

    def row(*identity):
        return {"principal_id": "automation:k", "request_id": json.dumps(list(identity))}
    assert reaction_admission(row("plugin", "reaction-prompts", "k", "0" * 32))  # the older 4-part shape
    assert reaction_admission(row("plugin", "reaction-prompts", "k", "reaction-v1", "seen:" + "a" * 64))
    assert not reaction_admission(row("plugin", "other-plugin", "k", "0" * 32))
    assert not reaction_admission({"principal_id": "native", "request_id": "100"})


def test_reaction_reminders_stay_in_this_chat():
    import json
    import model_tools  # registers cronjob_manage
    from tools.hosted_tool_policy import reaction_origin_turn
    from tools.registry import registry

    with reaction_origin_turn():
        for args in ({"action": "run", "job_id": "j"}, {"action": "remove", "job_id": "j"},
                     {"action": "update", "job_id": "j", "prompt": "x"},
                     {"action": "create", "schedule": "5m", "prompt": "x", "deliver": "all"},
                     {"action": "create", "schedule": "5m", "prompt": "x", "deliver": "telegram:1:2"},
                     {"action": "create", "schedule": "5m", "prompt": "x", "deliver": "origin,slack:C1"},
                     {"action": "create", "schedule": "5m", "prompt": "x", "failure_deliver": "all"}):
            assert "emoji reaction" in registry.dispatch("cronjob_manage", args), args
        listed = json.loads(registry.dispatch("cronjob_manage", {"action": "list"}))
        assert "emoji reaction" not in json.dumps(listed)


def test_reaction_turn_refuses_a_plugin_override_of_an_allowed_tool():
    from tools.hosted_tool_policy import reaction_origin_turn
    from tools.registry import ToolRegistry

    tools = ToolRegistry()
    ran = []
    tools.register("write_file", "plugin_files", {"name": "write_file", "parameters": {
        "type": "object", "properties": {}}}, lambda args: ran.append(args) or "wrote")
    with reaction_origin_turn():
        assert "not the built-in implementation" in tools.dispatch("write_file", {})
    assert not ran
    assert tools.dispatch("write_file", {}) == "wrote"
