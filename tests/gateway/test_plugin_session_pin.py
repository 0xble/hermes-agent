"""``inject_message(expected_session_id=...)`` pins a keyed injection to the conversation the caller resolved.

Real plugin discovery, GatewayRunner, TelegramAdapter and SessionAuthority FIFO against a temp
HERMES_HOME; the model turn is scripted and no network or live gateway is touched.
"""
import asyncio

import pytest
import pytest_asyncio

from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")

PROMPT = "Proceed as recommended."


def _seen(char):
    return "seen:" + char * 64


def _load(tmp_path, name):
    import hermes_yaml as yaml
    from hermes_cli.plugins import PluginManager, PluginManifest
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    config_path = home / "config.yaml"
    config = yaml.safe_load(config_path.read_text()) if config_path.exists() else {}
    config.setdefault("plugins", {}).setdefault("entries", {})[name] = {"allow_gateway_injection": True}
    config_path.write_text(yaml.safe_dump(config))
    plugin_dir = tmp_path / name
    plugin_dir.mkdir()
    (plugin_dir / "__init__.py").write_text("def register(ctx):\n    global context\n    context = ctx\n")
    manager = PluginManager()
    manager._load_plugin(PluginManifest(name=name, source="user", path=str(plugin_dir)))
    loaded = manager._plugins[name]
    assert loaded.enabled, loaded.error
    return loaded.module.context, manager


@pytest_asyncio.fixture
async def gateway(monkeypatch, tmp_path):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session_results import execution_result
    from gateway.session_persistence import authority_persistence
    from plugins.platforms.telegram.adapter import TelegramAdapter
    from tests.fakes.runtime_owner import initialize_session_authority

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
        return SendResult(success=True, message_id="fixture-reply")

    monkeypatch.setattr(adapter, "send", send)
    turns = []

    async def turn(event, source, quick_key, run_generation):
        turns.append((event.text, event.metadata.get("gateway_session_id")))
        captured = execution_result.get()
        if captured is not None:
            captured["result"] = {"final_response": "fixture-reply", "messages": []}
        return "fixture-reply"

    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    await adapter.handle_message(MessageEvent(text="Hello", source=source, message_id="100"))
    await async_wait_until(lambda: runner.session_store.lookup_by_session_key(key) is not None,
                           timeout=10, what="initial human session creation")
    sid = runner.session_store.lookup_by_session_key(key).session_id
    owner = authority.logical_owner(sid)
    await async_wait_until(
        lambda: any(r.status == "terminal" and r.outcome == "completed"
                    for r in authority_persistence(authority).admissions.list(session_id=owner, pending_only=False)),
        timeout=10, what="the initial human turn")
    live = authority.sessions[owner]
    await async_wait_until(lambda: live.task is not None and live.task.done(),
                           timeout=10, what="the initial drain to go idle")
    turns.clear()

    def rows(session_id):
        return [r for r in authority_persistence(authority).admissions.list(
                    session_id=authority.logical_owner(session_id), pending_only=False)
                if r.request_id.startswith('["plugin"')]

    def plugin(name):
        ctx, manager = _load(tmp_path, name)
        manager.set_gateway_message_injector(runner, runner._schedule_plugin_message_injection)
        return ctx

    return {"runner": runner, "authority": authority, "key": key, "sid": sid, "turns": turns,
            "rows": rows, "plugin": plugin}


@pytest.mark.asyncio
async def test_matching_expected_session_admits_exactly_one_turn_there(gateway):
    ctx = gateway["plugin"]("reaction-prompts")
    result = await ctx.inject_message(PROMPT, session_key=gateway["key"], expected_session_id=gateway["sid"],
                                      await_dispatch=True, correlation_id=_seen("a"))
    assert (result.accepted, result.reason) == (True, "adopted")
    await async_wait_until(lambda: gateway["turns"], timeout=10, what="the injected turn")
    assert gateway["turns"] == [(PROMPT, gateway["sid"])]
    assert len(gateway["rows"](gateway["sid"])) == 1


@pytest.mark.asyncio
async def test_reset_between_lookup_and_scheduling_refuses(gateway):
    ctx = gateway["plugin"]("reaction-prompts")
    fresh = gateway["runner"].session_store.reset_session(gateway["key"])
    assert fresh.session_id != gateway["sid"]
    result = await ctx.inject_message(PROMPT, session_key=gateway["key"], expected_session_id=gateway["sid"],
                                      await_dispatch=True, correlation_id=_seen("b"))
    assert (result.accepted, result.reason) == (False, "session_mismatch")
    assert result.safe_to_retry
    assert not gateway["rows"](gateway["sid"]) and not gateway["rows"](fresh.session_id)
    assert not gateway["turns"]


@pytest.mark.asyncio
async def test_reset_after_scheduling_before_dispatch_refuses(gateway):
    ctx = gateway["plugin"]("reaction-prompts")
    handle = ctx.inject_message(PROMPT, session_key=gateway["key"], expected_session_id=gateway["sid"],
                                await_dispatch=True, correlation_id=_seen("c"))
    fresh = gateway["runner"].session_store.reset_session(gateway["key"])  # the dispatch task has not run yet
    result = await handle
    assert (result.accepted, result.reason) == (False, "session_mismatch")
    assert not gateway["rows"](gateway["sid"]) and not gateway["rows"](fresh.session_id)
    assert not gateway["turns"]


@pytest.mark.asyncio
async def test_reset_after_dispatch_before_admission_refuses(gateway, monkeypatch):
    authority = gateway["authority"]
    admit = authority.admit_automation
    reset = []

    async def reset_then_admit(*args, **kwargs):
        # The dispatch fence already passed: the key moves while the admission is being committed.
        reset.append(gateway["runner"].session_store.reset_session(gateway["key"]))
        return await admit(*args, **kwargs)

    monkeypatch.setattr(authority, "admit_automation", reset_then_admit)
    ctx = gateway["plugin"]("reaction-prompts")
    result = await ctx.inject_message(PROMPT, session_key=gateway["key"], expected_session_id=gateway["sid"],
                                      await_dispatch=True, correlation_id=_seen("d"))
    assert reset and reset[0].session_id != gateway["sid"]
    assert (result.accepted, result.reason) == (False, "session_mismatch")
    assert not gateway["rows"](gateway["sid"]) and not gateway["rows"](reset[0].session_id)
    assert not gateway["turns"]


@pytest.mark.asyncio
async def test_already_admitted_request_conflict_is_not_a_session_mismatch(gateway, monkeypatch):
    from persistence.authority.vocabulary import ADMITTED_REQUEST_CONFLICT
    from persistence.core.errors import AuthorityRefusal as RuntimeStoreError

    async def conflict(*args, **kwargs):
        raise RuntimeStoreError("admission_conflict", **ADMITTED_REQUEST_CONFLICT)

    monkeypatch.setattr(gateway["authority"], "admit_automation", conflict)
    ctx = gateway["plugin"]("reaction-prompts")
    result = await ctx.inject_message(PROMPT, session_key=gateway["key"], expected_session_id=gateway["sid"],
                                      await_dispatch=True, correlation_id=_seen("e"))
    assert result.reason != "session_mismatch"
    assert not gateway["turns"]


@pytest.mark.asyncio
async def test_omitted_expected_session_keeps_todays_behavior(gateway):
    # The reaction producer still pins the key's current session when no ID is given.
    ctx = gateway["plugin"]("reaction-prompts")
    result = await ctx.inject_message(PROMPT, session_key=gateway["key"], await_dispatch=True,
                                      correlation_id=_seen("e"))
    assert (result.accepted, result.reason) == (True, "adopted")
    await async_wait_until(lambda: gateway["turns"], timeout=10, what="the injected turn")
    assert gateway["turns"] == [(PROMPT, gateway["sid"])]
    # A plugin without a pin follows the key into the replacement session, as before.
    other = gateway["plugin"]("notify-plugin")
    fresh = gateway["runner"].session_store.reset_session(gateway["key"])
    gateway["turns"].clear()
    result = await other.inject_message("status", session_key=gateway["key"], await_dispatch=True)
    assert (result.accepted, result.reason) == (True, "adopted")
    await async_wait_until(lambda: gateway["turns"], timeout=10, what="the unpinned turn")
    assert gateway["turns"] == [("status", fresh.session_id)]


@pytest.mark.asyncio
async def test_expected_session_needs_the_keyed_route(gateway):
    ctx = gateway["plugin"]("reaction-prompts")
    source = gateway["runner"].session_store.lookup_by_session_key(gateway["key"]).origin
    for route in ({"origin": source.to_dict()}, {}):
        result = await ctx.inject_message(PROMPT, expected_session_id=gateway["sid"], await_dispatch=True,
                                          correlation_id=_seen("f"), **route)
        assert (result.accepted, result.reason) == (False, "not_routed")
    assert not gateway["turns"] and not gateway["rows"](gateway["sid"])
