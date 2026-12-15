"""Session-relay wakes a Telegram DM topic with no session: the gateway opens the topic's session
and admits the note as a trusted producer turn, posting nothing into the topic first and minting no
connector provenance. Real GatewayRunner, TelegramAdapter and SessionAuthority."""
import asyncio

import pytest
import pytest_asyncio
import hermes_yaml as yaml

from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
from hermes_state_runtime import list_session_admissions
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")

RELAY = "session-relay"
TOPIC = {"platform": "telegram", "chat_type": "dm", "chat_id": "42", "thread_id": "7"}


def _context(home, plugin_id):
    (home / "config.yaml").write_text(yaml.safe_dump({
        "plugins": {"entries": {RELAY: {"allow_gateway_injection": True},
                                "desk": {"allow_gateway_injection": True}}},
    }), encoding="utf-8")
    manager = PluginManager(scope_key=str(home))
    return PluginContext(PluginManifest(name=plugin_id, key=plugin_id, source="user"), manager), manager


@pytest_asyncio.fixture
async def topic_gateway(monkeypatch):
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    from gateway.platforms.base import SendResult
    from gateway.run import GatewayRunner
    from gateway.session_results import execution_result
    from hermes_constants import get_hermes_home
    from plugins.platforms.telegram.adapter import TelegramAdapter
    from tests.fakes.runtime_owner import initialize_session_authority

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    runner = GatewayRunner(GatewayConfig())
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="123:fixture", typing_indicator=False))
    sent, turns = [], []

    async def send(chat_id, content, reply_to=None, metadata=None, **kwargs):
        sent.append((chat_id, content, dict(metadata or {}), len(turns)))
        return SendResult(success=True, message_id="sent")

    async def turn(event, *args, **kwargs):
        turns.append(event)
        captured = execution_result.get()
        if captured is not None:
            captured["result"] = {"final_response": "ok", "messages": []}
        return "ok"

    async def post_turn(**kwargs):
        return None

    monkeypatch.setattr(adapter, "send", send)
    adapter.gateway_runner = runner
    runner.adapters = {Platform.TELEGRAM: adapter}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="owner")
    runner._wire_adapter_handlers(adapter)
    monkeypatch.setattr(runner, "_handle_message_with_agent", turn)
    monkeypatch.setattr(runner, "_run_post_turn_hooks", post_turn)
    runner._gateway_loop = asyncio.get_running_loop()
    runner._running = True
    home = get_hermes_home()
    relay, manager = _context(home, RELAY)
    desk = PluginContext(PluginManifest(name="desk", key="desk", source="user"), manager)
    manager.set_gateway_message_injector(runner, runner._schedule_plugin_message_injection)
    source = adapter.build_source(chat_id="42", chat_type="dm", user_id="42", thread_id="7")
    try:
        yield runner, adapter, authority, relay, desk, source, sent, turns
    finally:
        from gateway.session_runtime_workers import mutation_tasks
        await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task),
                             return_exceptions=True)
        while pending := mutation_tasks(authority):
            await asyncio.gather(*pending, return_exceptions=True)
        authority.db.close()


def _inject(ctx, text, origin=TOPIC, correlation_id=None):
    return ctx.inject_message(text, origin=origin, await_dispatch=True,
                              correlation_id=correlation_id).result(timeout=20)


def _rows(authority, session_id):
    return list_session_admissions(authority.db, session_id=session_id, pending_only=False)


@pytest.mark.asyncio
async def test_relay_note_opens_a_sessionless_topic_without_posting_into_it(topic_gateway):
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    key = runner.session_store._generate_session_key(source)
    assert runner.session_store.lookup_by_session_key(key) is None

    result = await asyncio.to_thread(_inject, relay, "[inter-session note id=r1 from x · fyi · not from Brian]\nhi",
                                     correlation_id="r1")
    assert result.accepted and result.reason == "adopted" and result.admission_id
    entry = runner.session_store.lookup_by_session_key(key)
    assert entry is not None and result.session_id == entry.session_id and result.session_key == key

    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the relay note's turn")
    event = turns[0]
    assert event.internal is True and event.allow_gateway_control is False
    assert (event.source.chat_id, event.source.thread_id, event.source.user_id) == ("42", "7", "42")
    # Nothing reached the topic before the turn ran: no opening brief, no post in Brian's name.
    assert not [item for item in sent if item[3] == 0]

    rows = _rows(authority, authority.logical_owner(entry.session_id))
    assert len(rows) == 1
    envelope = rows[0]["payload"]["native_text_v1"]
    assert envelope["automation"]["relay_topic"] is True
    assert "provenance" not in envelope  # no connector proof minted


@pytest.mark.asyncio
@pytest.mark.parametrize("effect,keyed", [(False, False), (True, False), (False, True)])
async def test_retire_recovery_drains_real_topic_in_order(topic_gateway, monkeypatch, effect, keyed):
    from hermes_state_runtime import claim_session_input
    from tests.fakes.runtime_owner import initialize_session_authority
    from tests.gateway.test_relay_interrupted_replay import NOTE, _lost_relay_turn

    runner, adapter, first, relay, _, source, _, turns = topic_gateway
    if keyed:
        wake = await asyncio.to_thread(_inject, relay, "wake", correlation_id="wake")
        await async_wait_until(lambda: first.sessions[wake.session_id].task.done(), timeout=20, what="wake")
        turns.clear()
    monkeypatch.setattr(first, "_schedule", lambda ref: None)
    if keyed:
        def inject_keyed():
            return relay.inject_message(NOTE, session_key=wake.session_key, await_dispatch=True,
                                        correlation_id="test").result(timeout=20)
        head = await asyncio.to_thread(inject_keyed)
    else:
        head = await asyncio.to_thread(_inject, relay, NOTE, correlation_id="test")
    follower = await asyncio.to_thread(_inject, relay, "next", correlation_id="next")
    sid = head.session_id
    assert head.accepted and follower.accepted and follower.session_id == sid
    row = claim_session_input(first.db, epoch=first.epoch, session_id=sid)
    assert isinstance(row, dict) and row["admission_id"] == head.admission_id
    _lost_relay_turn(first.db, row["request_id"], ["read_file"], sid)
    if effect:
        first.db.append_message(sid, "assistant", "", tool_calls=[{
            "id": "call", "type": "function", "function": {"name": "telegram_topic", "arguments": "{}"}}])
    second = await initialize_session_authority(runner, profile_id="default", instance_id="restart")
    assert await second.recover_native_sessions([(sid, source, adapter)]) == {sid: "ready"}
    await async_wait_until(lambda: second.sessions[sid].task.done(), timeout=20, what="recovered FIFO")
    assert [event.text for event in turns] == (["next"] if effect else [NOTE, "next"])
    assert [r["outcome"] for r in _rows(second, sid)[-2:]] == ["interrupted" if effect else "completed", "completed"]


@pytest.mark.asyncio
async def test_a_second_relay_note_joins_the_woken_topic(topic_gateway):
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "first", correlation_id="r1")
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="first note")
    second = await asyncio.to_thread(_inject, relay, "second", correlation_id="r2")
    assert second.accepted and second.session_id == first.session_id
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="second note")
    assert [event.text for event in turns] == ["first", "second"]


@pytest.mark.asyncio
async def test_a_human_turn_after_the_wake_keeps_its_own_proof(topic_gateway):
    from gateway.platforms.event import MessageEvent
    from gateway.session_automation import committed_route_envelope
    runner, adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    await asyncio.to_thread(_inject, relay, "note", correlation_id="r1")
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the note")
    entry = runner.session_store.lookup_by_session_key(runner.session_store._generate_session_key(source))
    assert committed_route_envelope(authority, entry) is None
    await adapter.handle_message(MessageEvent(text="human", source=source, message_id="h1"))
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the human turn")
    envelope = committed_route_envelope(authority, entry)
    assert envelope is not None and "provenance" in envelope and "automation" not in envelope
    # Now the topic has a committed human turn: the next note takes the ordinary keyed lane.
    result = await asyncio.to_thread(_inject, relay, "after", correlation_id="r3")
    assert result.accepted
    await async_wait_until(lambda: len(turns) == 3, timeout=20, what="the later note")


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [
    {**TOPIC, "user_id": "43"},                  # a caller-chosen sender
    {**TOPIC, "chat_type": "group"},             # not Brian's DM
    {k: v for k, v in TOPIC.items() if k != "thread_id"},  # the DM itself, not a topic
    {**TOPIC, "chat_id": "99"},                  # a chat the allowlist does not admit
])
async def test_other_origins_stay_refused(topic_gateway, origin):
    runner, _adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    result = await asyncio.to_thread(_inject, relay, "x", origin=origin, correlation_id="r1")
    assert not result.accepted
    assert turns == [] and sent == []


@pytest.mark.asyncio
async def test_other_plugins_still_cannot_open_a_topic(topic_gateway):
    runner, _adapter, _authority, _relay, desk, source, sent, turns = topic_gateway
    result = await asyncio.to_thread(_inject, desk, "x", origin={**TOPIC, "user_id": "42"})
    assert not result.accepted
    assert turns == [] and sent == []
    assert runner.session_store.lookup_by_session_key(runner.session_store._generate_session_key(source)) is None


@pytest.mark.asyncio
async def test_relay_topic_wake_needs_an_admission_handle(topic_gateway):
    runner, _adapter, _authority, relay, _desk, source, _sent, turns = topic_gateway
    assert await asyncio.to_thread(relay.inject_message, "x", origin=TOPIC) is False
    assert runner.session_store.lookup_by_session_key(runner.session_store._generate_session_key(source)) is None


@pytest.mark.asyncio
async def test_a_keyed_note_after_the_wake_reaches_the_woken_session(topic_gateway):
    """After the wake, relay resolves the topic to the new session and the plugin injects by key."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "first", correlation_id="r1")
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="first note")

    def keyed():
        return relay.inject_message("keyed", session_key=first.session_key, await_dispatch=True,
                                    correlation_id="r2").result(timeout=20)
    result = await asyncio.to_thread(keyed)
    assert result.accepted and result.session_id == first.session_id
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="keyed note")
    assert turns[1].text == "keyed" and turns[1].internal is True
    rows = _rows(authority, authority.logical_owner(first.session_id))
    assert all("provenance" not in row["payload"]["native_text_v1"] for row in rows)
