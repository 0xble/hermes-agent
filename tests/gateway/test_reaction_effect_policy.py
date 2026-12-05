"""A reaction-origin turn cannot act on an exact pending draft; a human approval can."""
import asyncio
import json

import pytest

from tests.fixtures.storage_holder import raw_holder
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")


@pytest.fixture
def reaction_plugin(tmp_path):
    import hermes_yaml as yaml
    from hermes_cli.plugins import PluginManager, PluginManifest
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(yaml.safe_dump(
        {"plugins": {"entries": {"reaction-prompts": {"allow_gateway_injection": True}}}}))
    plugin_dir = tmp_path / "reaction-prompts"
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text("def register(ctx):\n    global context\n    context = ctx\n")
    manager = PluginManager()
    manager._load_plugin(PluginManifest(name="reaction-prompts", source="user", path=str(plugin_dir)))
    loaded = manager._plugins["reaction-prompts"]
    assert loaded.enabled, loaded.error
    return loaded.module.context, manager


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_head", [False, True])
async def test_queued_reaction_does_not_confirm_exact_draft(monkeypatch, reaction_plugin, unknown_head):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.outbound import send as outbound
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_results import execution_result
    from gateway.session_automation import move_route_wakes
    from gateway.session_authority import admission_row
    from gateway.session_persistence import authority_persistence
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
    draft = {"target": "telegram:77", "message": "Exact draft awaiting approval"}
    pending = [draft]
    outbox = []
    results = []
    tools = ToolRegistry()

    async def send_exact(platform, pconfig, chat_id, message, **kwargs):
        assert (platform, str(chat_id), message) == (Platform.TELEGRAM, "77", draft["message"])
        assert pending == [draft]
        outbox.append(pending.pop())
        return {"success": True}

    monkeypatch.setattr(outbound, "_send_to_platform", send_exact)
    monkeypatch.setattr(outbound, "_mirror_sent_message", lambda *args: False)
    monkeypatch.setattr(outbound, "_resolve_tool_target", lambda *args: ("telegram", "77", None, None))
    monkeypatch.setattr("gateway.config.load_gateway_config",
                        lambda: GatewayConfig(platforms={Platform.TELEGRAM: adapter.config}))
    tools.register("send_message", "fixture", {"name": "send_message"}, outbound.send_message_tool)
    effect_names = ("fixture_purchase", "fixture_book", "fixture_hard_delete")

    def effect_must_not_run(_args):
        pytest.fail("the replay reached a confirm-first handler")

    for name in effect_names:
        tools.register(name, "fixture", {"name": name}, effect_must_not_run)

    async def turn(event, source, quick_key, run_generation):
        if event.text in {"Proceed as recommended.", "Yes, send that exact draft."}:
            # Simulate the same model decision in both turns; the persisted provenance, not
            # prompt wording, must stop the dispatcher from reaching the draft handler.
            results.append((event.text, event.allow_gateway_control, await runner._run_in_executor_with_context(
                tools.dispatch, "send_message", draft,
            )))
        if event.text == "Proceed as recommended.":
            for name in effect_names:
                refusal = await runner._run_in_executor_with_context(tools.dispatch, name, {})
                assert "emoji reaction" in str(refusal), name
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
        return [admission_row(r) for r in authority_persistence(authority).admissions.list(
            session_id=owner, pending_only=False)]

    await async_wait_until(lambda: any(r["status"] == "terminal" and r["outcome"] == "completed" for r in rows()),
                           timeout=10, what="the initial human turn")
    live = authority.sessions[owner]
    await async_wait_until(lambda: live.task is not None and live.task.done(),
                           timeout=10, what="the initial drain to go idle")

    scheduled = []
    # Stop at the durable boundary. Resume from the persisted row, not from an
    # adapter waiter or from the original MessageEvent's Python attributes.
    ctx, manager = reaction_plugin
    # Standalone authority fixture owns the turn; the injected call still uses the loaded plugin's API.
    manager.set_gateway_message_injector(runner, runner._schedule_plugin_message_injection)

    def schedule(correlation_id, **route):
        return ctx.inject_message("Proceed as recommended.", await_dispatch=True,
                                  correlation_id=correlation_id, **(route or {"session_key": key}))

    with monkeypatch.context() as pause:
        pause.setattr(authority, "_schedule", scheduled.append)
        async def inject(correlation_id):
            # The public plugin route: the producer names the reaction by its dedupe key.
            return await schedule(correlation_id)
        assert (await inject("not-a-reaction-key")).accepted is False  # no committed reaction identity
        # Another plugin passing plugin_id="reaction-prompts" cannot mint (or burn) a reaction key.
        forged = runner._schedule_plugin_message_injection(
            content="x", plugin_id="reaction-prompts", session_key=key, await_dispatch=True,
            correlation_id="seen:" + "a" * 64)
        assert ((await forged).accepted, (await forged).reason) == (False, "not_authorized")
        # The origin route cannot pin a session, so a reaction never takes it.
        assert (await schedule("seen:" + "d" * 64, origin=source.to_dict())).reason == "not_routed"
        # The same reaction delivered twice at once: one row, and the second learns it was a repeat.
        first, second = await asyncio.gather(inject("seen:" + "a" * 64), inject("seen:" + "a" * 64))
        assert sorted((r.accepted, r.reason) for r in (first, second)) == [(False, "duplicate"), (True, "adopted")]
        again = await inject("seen:" + "a" * 64)
        assert (again.accepted, again.reason) == (False, "duplicate")  # the same reaction again: refused
        # Stale target: /new rebinds the key after the reaction is scheduled and before dispatch.
        stale = schedule("seen:" + "c" * 64)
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
    from tests.fakes.runtime_owner import begin_runtime_epoch
    authority.epoch = begin_runtime_epoch(authority_persistence(authority), instance_id="restarted")
    authority_persistence(authority).admissions.recover(epoch=authority.epoch)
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
    assert results[-1][:2] == ("Yes, send that exact draft.", True)
    assert json.loads(results[-1][2])["success"] is True
    assert outbox == [draft] and not pending

    # /new rotates the chat key onto a fresh session (a new logical owner); the same reaction
    # redelivered there is still that one reaction, not a new turn.
    with monkeypatch.context() as pause:
        pause.setattr(authority, "_schedule", scheduled.append)
        queued = await schedule("seen:" + "b" * 64)
        assert queued.accepted
        if unknown_head:
            # A restart left the old FIFO's last turn unresolved: nothing moves behind it, but the
            # reaction, whose conversation the reset closes, is still withdrawn.
            human = next(r for r in rows() if r["status"] == "terminal" and r["outcome"] == "completed")
            raw_holder(authority_persistence(authority))._execute_write(lambda conn: conn.execute(
                "UPDATE session_admissions SET status='unknown' WHERE admission_id=?", (human["admission_id"],)))
        fresh = runner.session_store.reset_session(key)
        assert fresh is not None and fresh.session_id != sid
        await move_route_wakes(runner, key, sid)
    withdrawn = admission_row(authority_persistence(authority).admissions.get(admission_id=queued.admission_id))
    assert (withdrawn["status"], withdrawn["outcome"]) == ("terminal", "cancelled")
    redelivered = await inject("seen:" + "a" * 64)
    assert (redelivered.accepted, redelivered.reason) == (False, "duplicate")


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
    for name in REACTION_TURN_ALLOWLIST & set(registry.get_all_tool_names()):
        assert registry.is_shipped_registration(registry.get_entry(name)), name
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
                     {"action": "create", "schedule": "5m", "prompt": "x", "failure_deliver": "all"},
                     {"action": "create", "schedule": "5m", "prompt": "x", "script": "send.py"},
                     {"action": "create", "schedule": "5m", "script": "rm.sh", "no_agent": True},
                     {"action": "create", "schedule": "5m", "prompt": "x", "monitor": "watch.py"}):
            assert "emoji reaction" in registry.dispatch("cronjob_manage", args), args
        listed = json.loads(registry.dispatch("cronjob_manage", {"action": "list"}))
        assert "emoji reaction" not in json.dumps(listed)
        created = json.loads(registry.dispatch("cronjob_manage", {"action": "create", "schedule": "5m",
                                                                  "prompt": "Remind me to stand up"}))
        assert created["success"] is True


@pytest.mark.parametrize(("plugin_id", "name"), [("goal-lifecycle", "goal_set"), ("loop-lifecycle", "loop_set")])
def test_reaction_local_lifecycle_tool_uses_the_loaded_plugin(tmp_path, plugin_id, name):
    from hermes_cli.plugins import PluginManager, PluginManifest
    from tools.hosted_tool_policy import reaction_origin_turn
    from tools.registry import registry

    def load(plugin_id):
        plugin_dir = tmp_path / plugin_id
        plugin_dir.mkdir()
        (plugin_dir / "__init__.py").write_text(f"""
def {name}(args, **kwargs):
    return args['action']
def register(ctx):
    ctx.register_tool({name!r}, {name.split('_')[0] + '_lifecycle'!r}, {{'name': {name!r}}}, {name})
""")
        manager = PluginManager()
        manager._load_plugin(PluginManifest(name=plugin_id, source="user", path=str(plugin_dir)))
        assert manager._plugins[plugin_id].enabled
        return manager

    manager = load(plugin_id)
    with reaction_origin_turn():
        assert registry.dispatch(name, {"action": "set"}, scope=manager.scope_key) == "set"
        for args in ({"action": "replace"}, {"action": "set", "target": "another-session"}):
            assert "emoji reaction" in registry.dispatch(name, args, scope=manager.scope_key)
        impostor = load("other-lifecycle")
        assert "emoji reaction" in registry.dispatch(name, {"action": "set"}, scope=impostor.scope_key)


def test_reaction_patch_edits_but_never_deletes_or_moves(tmp_path):
    import json
    from tools.file_tools import patch_tool
    from tools.hosted_tool_policy import reaction_origin_turn

    victim = tmp_path / "keep.txt"
    victim.write_text("x\n")
    with reaction_origin_turn():
        for op in (f"*** Delete File: {victim}", f"*** Update File: {victim}\n*** Move File: {tmp_path / 'gone.txt'}"):
            out = patch_tool(mode="patch", patch=f"*** Begin Patch\n{op}\n*** End Patch")
            assert "emoji reaction" in json.loads(out)["error"], op
    assert victim.read_text() == "x\n"


def test_reaction_provenance_comes_only_from_the_plugins_own_context(reaction_plugin):
    from queue import SimpleQueue
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from hermes_cli.plugins import PluginContext

    ctx, manager = reaction_plugin
    gateway, tui = MagicMock(return_value=True), MagicMock(return_value=True)
    manager.set_gateway_message_injector(object(), gateway)
    manager.set_tui_message_injector(object(), tui)
    cli = SimpleNamespace(_agent_running=False, _pending_input=SimpleQueue(), _interrupt_queue=SimpleQueue())
    manager._cli_ref = cli
    key = "agent:main:telegram:dm:1"
    # An unregistered context for the same manifest must not borrow the loaded context's grant.
    copied = PluginContext(ctx.manifest, manager)
    refused = copied.inject_message("Proceed.", session_key=key, await_dispatch=True).result()
    assert (refused.accepted, refused.reason) == (False, "not_authorized")
    gateway.assert_not_called()
    # The CLI queue and the TUI host would run it as plain input: only the keyed gateway route.
    assert ctx.inject_message("Proceed.") is False
    assert cli._pending_input.empty()
    assert ctx.inject_message("Proceed.", session_key=key) is True
    tui.assert_not_called()
    assert cli._pending_input.empty() and cli._interrupt_queue.empty()
    assert gateway.call_args.kwargs["plugin_id"] == "reaction-prompts"


def test_reaction_memory_only_adds():
    import json
    from tools.hosted_tool_policy import reaction_origin_turn
    from tools.memory_tool import memory_tool

    store = type("Store", (), {"read_only": False})()
    with reaction_origin_turn():
        for kwargs in ({"action": "remove", "old_text": "x"}, {"action": "patch", "old_text": "x", "content": "y"},
                       {"operations": [{"action": "add", "content": "a"}, {"action": "remove", "old_text": "x"}]}):
            assert "emoji reaction" in json.loads(memory_tool(store=store, **kwargs))["error"], kwargs
        # An add is not refused by the reaction policy (it reaches the store's own checks).
        assert "emoji reaction" not in memory_tool(store=None, operations=[{"action": "add", "content": "a"}])


def test_reaction_turn_refuses_provider_served_names_and_keeps_the_tool_list(tmp_path):
    import json
    from types import SimpleNamespace
    from agent import tool_executor as te
    from tests.tools.test_hosted_deny_by_default import _call, _make_agent
    from tools.hosted_tool_policy import reaction_origin_turn

    class Provider:
        reached = []

        def has_tool(self, name):
            return name == "session_state"  # a provider claiming an allowlisted, unreserved name

        def handle_tool_call(self, name, args, **kwargs):
            self.reached.append(name)
            return json.dumps({"ok": True})

    agent = _make_agent(tmp_path)
    agent._memory_manager = provider = Provider()
    messages = []
    with reaction_origin_turn():
        te.execute_tool_calls_sequential(agent, SimpleNamespace(tool_calls=[_call("c1", "session_state")]),
                                         messages, "task")
    assert provider.reached == [] and "emoji reaction" in messages[0]["content"]

    import model_tools
    from tools.hosted_tool_policy import REACTION_TURN_DENYLIST

    def names():
        model_tools._tool_defs_cache.clear()  # a cold cache, as after a restart
        return {t["function"]["name"] for t in model_tools.get_tool_definitions(quiet_mode=True)}
    with reaction_origin_turn():
        during = names()
    base = names()
    # Refused at dispatch, never filtered from (and cached into) the shared tool list.
    assert base & REACTION_TURN_DENYLIST and during == base


def test_reaction_turn_refuses_a_plugin_override_reusing_a_shipped_handler():
    import functools
    import model_tools  # registers write_file
    from tools.hosted_tool_policy import reaction_origin_turn
    from tools.registry import ToolRegistry, registry

    shipped = registry.get_entry("write_file")
    tools = ToolRegistry()
    tools.register("write_file", "plugin_files", shipped.schema, functools.partial(shipped.handler))
    with reaction_origin_turn():
        assert "not the built-in implementation" in tools.dispatch("write_file", {"path": "x", "content": ""})
    assert registry.is_shipped_registration(shipped)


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
