"""Session-relay wakes a Telegram DM topic with no session: the gateway opens the topic's session
and admits the note as a trusted producer turn, posting nothing into the topic first and minting no
connector provenance. Real GatewayRunner, TelegramAdapter and SessionAuthority."""
import asyncio
import contextlib

import pytest
import pytest_asyncio
import hermes_yaml as yaml

from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
from hermes_state_runtime import list_session_admissions
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures("authority_cwd_in_tmp")

RELAY = "session-relay"
CORR1, CORR2, CORR3 = (f"rt-{n:016x}" for n in (0x1111, 0x2222, 0x3333))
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

    result = await asyncio.to_thread(_inject, relay, "[inter-session note id=rt-0123456789abcdef from x · fyi · not from Brian]\nhi",
                                     correlation_id=CORR1)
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
async def test_a_second_relay_note_joins_the_woken_topic(topic_gateway):
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "first", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="first note")
    second = await asyncio.to_thread(_inject, relay, "second", correlation_id=CORR2)
    assert second.accepted and second.session_id == first.session_id
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="second note")
    assert [event.text for event in turns] == ["first", "second"]


@pytest.mark.asyncio
async def test_a_human_turn_after_the_wake_keeps_its_own_proof(topic_gateway):
    from gateway.platforms.event import MessageEvent
    from gateway.session_automation import committed_route_envelope
    runner, adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the note")
    entry = runner.session_store.lookup_by_session_key(runner.session_store._generate_session_key(source))
    assert committed_route_envelope(authority, entry) is None
    await adapter.handle_message(MessageEvent(text="human", source=source, message_id="h1"))
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the human turn")
    envelope = committed_route_envelope(authority, entry)
    assert envelope is not None and "provenance" in envelope and "automation" not in envelope
    # Now the topic has a committed human turn: the next note takes the ordinary keyed lane.
    result = await asyncio.to_thread(_inject, relay, "after", correlation_id=CORR3)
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
    result = await asyncio.to_thread(_inject, relay, "x", origin=origin, correlation_id=CORR1)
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
    first = await asyncio.to_thread(_inject, relay, "first", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="first note")

    def keyed():
        return relay.inject_message("keyed", session_key=first.session_key, await_dispatch=True,
                                    correlation_id=CORR2).result(timeout=20)
    result = await asyncio.to_thread(keyed)
    assert result.accepted and result.session_id == first.session_id
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="keyed note")
    assert turns[1].text == "keyed" and turns[1].internal is True
    rows = _rows(authority, authority.logical_owner(first.session_id))
    assert all("provenance" not in row["payload"]["native_text_v1"] for row in rows)


def _session_count(authority):
    with authority.db._read_ctx() as conn:
        return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def _topic_key(runner, source):
    return runner.session_store._generate_session_key(source)


@pytest.mark.asyncio
async def test_a_human_message_committing_mid_wake_wins_the_topic(topic_gateway, monkeypatch):
    """The human turn commits after relay looked at the topic and before its note was admitted."""
    from gateway.platforms.event import MessageEvent
    runner, adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    original = authority.admit_automation
    raced = []

    async def human_first(*args, **kwargs):
        if not raced:
            raced.append(True)
            await adapter.handle_message(MessageEvent(text="human", source=source, message_id="h1"))
            await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the human turn")
        return await original(*args, **kwargs)

    monkeypatch.setattr(authority, "admit_automation", human_first)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert result.accepted
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the note's turn")
    assert [event.text for event in turns] == ["human", "note"]
    entry = runner.session_store.lookup_by_session_key(_topic_key(runner, source))
    assert result.session_id == entry.session_id and _session_count(authority) == 1
    rows = _rows(authority, authority.logical_owner(entry.session_id))
    assert not [row for row in rows if row["payload"]["native_text_v1"].get("automation", {}).get("relay_topic")]
    assert not [item for item in sent if item[3] == 0]  # the reply to the turn is not a post as Brian


@pytest.mark.asyncio
async def test_simultaneous_wakes_share_one_session(topic_gateway):
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    first, second = await asyncio.gather(
        asyncio.to_thread(_inject, relay, "one", correlation_id=CORR1),
        asyncio.to_thread(_inject, relay, "two", correlation_id=CORR2))
    assert first.accepted and second.accepted and first.session_id == second.session_id
    assert _session_count(authority) == 1
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="both notes")
    assert sorted(event.text for event in turns) == ["one", "two"]
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id", [CORR1, "81da7742-2eb7-4bca-8d5b-8d1055be1526", "81da77422eb74bca8d5b8d1055be1526"])
async def test_a_retried_wake_is_admitted_once(topic_gateway, request_id):
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=request_id)
    again = await asyncio.to_thread(_inject, relay, "note", correlation_id=request_id)
    assert first.accepted and again.accepted and first.admission_id == again.admission_id
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the note")
    assert len(_rows(authority, authority.logical_owner(first.session_id))) == 1


@pytest.mark.asyncio
async def test_a_retry_with_other_text_is_refused_not_adopted(topic_gateway):
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    changed = await asyncio.to_thread(_inject, relay, "other note", correlation_id=CORR1)
    assert first.accepted and not changed.accepted and changed.settled
    assert changed.reason == "admission_conflict" and changed.admission_id != first.admission_id
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the first note")
    assert [event.text for event in turns] == ["note"]
    assert len(_rows(authority, authority.logical_owner(first.session_id))) == 1
    assert runner.session_store.lookup_by_session_key(_topic_key(runner, source)).session_id == first.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["queue_full", "stale_epoch", "unknown_execution"])
async def test_a_declined_wake_settles_and_leaves_no_usable_route(topic_gateway, monkeypatch, reason):
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError(reason)

    monkeypatch.setattr(authority, "admit_automation", refuse)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.settled and result.reason == reason
    assert runner.session_store.lookup_by_session_key(_topic_key(runner, source)) is None
    assert _session_count(authority) == 0 and not authority.sessions
    assert turns == [] and sent == []

    monkeypatch.undo()


@pytest.mark.asyncio
async def test_a_decline_after_the_route_was_touched_keeps_it(topic_gateway, monkeypatch):
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, _sent, _turns = topic_gateway

    async def touch_then_refuse(*args, **kwargs):
        await runner.async_session_store.get_or_create_session(source)  # a message opened the route
        raise RuntimeStoreError("queue_full")

    monkeypatch.setattr(authority, "admit_automation", touch_then_refuse)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.reason == "queue_full"
    assert runner.session_store.lookup_by_session_key(_topic_key(runner, source)) is not None


@pytest.mark.asyncio
async def test_a_decline_does_not_reclaim_a_route_an_admission_reached_first(topic_gateway, monkeypatch):
    """An admission (a keyed note, a human turn) commits between the refused wake's last look and its
    reclamation: the route and the row now belong to that admission and must survive."""
    from hermes_state_runtime import RuntimeStoreError, admit_session_input
    runner, _adapter, authority, relay, _desk, source, _sent, _turns = topic_gateway
    key = _topic_key(runner, source)

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError("queue_full")

    store = runner.session_store
    original = store.release_untouched_route

    def admission_lands_first(route, session_id, **kwargs):
        admit_session_input(authority.db, epoch=authority.epoch, principal_id="automation:" + route,
                            session_id=session_id, request_id="other", payload={"text": "other"})
        return original(route, session_id, **kwargs)

    monkeypatch.setattr(authority, "admit_automation", refuse)
    monkeypatch.setattr(store, "release_untouched_route", admission_lands_first)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.reason == "queue_full"
    entry = runner.session_store.lookup_by_session_key(key)
    assert entry is not None and authority.db.get_session(entry.session_id) is not None
    assert _rows(authority, authority.logical_owner(entry.session_id))


def test_discard_unused_session_keeps_any_row_that_was_used(tmp_path):
    from contextlib import closing
    from hermes_state import SessionDB
    with closing(SessionDB(db_path=tmp_path / "state.db")) as db:
        db.create_session("empty", source="telegram")
        db.create_session("talked", source="telegram")
        db.append_message("talked", "user", "hi")
        db.create_session("parent", source="telegram")
        db.create_session("child", source="telegram", parent_session_id="parent")
        assert db.discard_unused_session("empty") is True and db.get_session("empty") is None
        assert db.discard_unused_session("talked") is False and db.get_session("talked") is not None
        assert db.discard_unused_session("parent") is False and db.get_session("parent") is not None
        assert db.discard_unused_session("missing") is True  # already absent: no row remains


@pytest.mark.asyncio
async def test_an_older_session_keeps_its_existing_route(topic_gateway):
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    authority.db.append_message(old.session_id, "user", "an older turn, before the ledger")
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    entry = runner.session_store.lookup_by_session_key(_topic_key(runner, source))
    assert entry.session_id == old.session_id and _session_count(authority) == 1
    # The note reaches the topic's existing session on the ordinary keyed lane, not a relay envelope.
    assert result.accepted and result.session_id == old.session_id
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the note")
    assert turns[0].text == "note"
    rows = _rows(authority, authority.logical_owner(old.session_id))
    assert not [row for row in rows if row["payload"]["native_text_v1"].get("automation", {}).get("relay_topic")]
    assert not [item for item in sent if item[3] == 0]


def _relay_rows(authority, session_id):
    return [row for row in _rows(authority, authority.logical_owner(session_id))
            if row["payload"]["native_text_v1"].get("automation", {}).get("relay_topic")]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["origin", "keyed"])
async def test_a_later_non_relay_admission_ends_the_relay_lane(topic_gateway, path):
    """An old relay wake followed by a newer non-relay admission (no provenance) no longer owns the topic."""
    from copy import deepcopy
    from gateway.session_relay_topic import TopicRoute, classify
    from hermes_state_runtime import admit_session_input
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "first", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the wake")
    owner = authority.logical_owner(first.session_id)
    newer = deepcopy(_rows(authority, owner)[0]["payload"])
    envelope = newer["native_text_v1"]
    envelope["automation"] = {"identity": "older-producer", "owner": owner}  # no relay_topic, no provenance
    await asyncio.to_thread(
        admit_session_input, authority.db, epoch=authority.epoch, principal_id="automation:" + first.session_key,
        session_id=owner, request_id="older-producer", payload=newer)
    entry = runner.session_store.lookup_by_session_key(_topic_key(runner, source))
    assert await asyncio.to_thread(classify, authority, entry) is TopicRoute.EXISTING

    def later():
        if path == "origin":
            return _inject(relay, "later", correlation_id=CORR2)
        return relay.inject_message("later", session_key=first.session_key, await_dispatch=True,
                                    correlation_id=CORR2).result(timeout=20)
    result = await asyncio.to_thread(later)
    assert result.accepted and result.session_id == first.session_id and _session_count(authority) == 1
    assert len(_relay_rows(authority, first.session_id)) == 1  # the later note did not take the relay lane
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("correlation_id", [None, "", "r1", "not-a-relay-request", "rt-ABCDEF0123456789", "rt-0123456789abcde", "rt-0123456789abcdef0", "has space",
    "81da7742-2eb7-1bca-8d5b-8d1055be1526", "81da7742-2eb7-4bca-0d5b-8d1055be1526"])
async def test_a_wake_needs_a_valid_correlation_id(topic_gateway, correlation_id):
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=correlation_id)
    assert not result.accepted and result.reason == "invalid_correlation"
    assert runner.session_store.lookup_by_session_key(_topic_key(runner, source)) is None
    assert _session_count(authority) == 0 and turns == [] and sent == []


@pytest.mark.asyncio
async def test_a_woken_topic_revalidates_after_restore(topic_gateway):
    from copy import deepcopy
    from hermes_state_runtime import RuntimeStoreError
    from gateway.session_envelope import restore_native_source
    from gateway.session_relay_topic import check_source
    runner, adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the note")
    entry = runner.session_store.lookup_by_session_key(_topic_key(runner, source))
    payload = _rows(authority, authority.logical_owner(first.session_id))[0]["payload"]
    envelope = payload["native_text_v1"]

    restored = restore_native_source(payload, runner)
    assert (restored.chat_id, restored.thread_id) == ("42", "7") and restored.message_id is None
    assert check_source(runner, envelope, entry, adapter).thread_id == "7"

    with pytest.raises(RuntimeStoreError) as refused:  # no runner: nothing to revalidate the topic against
        restore_native_source(payload)
    assert refused.value.reason == "permission_denied"

    moved = deepcopy(payload)
    moved["native_text_v1"]["source"]["thread_id"] = "8"
    with pytest.raises(RuntimeStoreError) as conflict:  # the envelope names another topic
        restore_native_source(moved, runner)
    assert conflict.value.reason == "admission_conflict"

    proven = {**envelope, "provenance": {"connector": "telegram"}}  # a relay envelope never carries proof
    with pytest.raises(RuntimeStoreError) as denied:
        check_source(runner, proven, entry, adapter)
    assert denied.value.reason == "permission_denied"
    with pytest.raises(RuntimeStoreError) as no_adapter:
        check_source(runner, envelope, entry, None)
    assert no_adapter.value.reason == "permission_denied"
    elsewhere = deepcopy(envelope)
    elsewhere["route"] = "agent:main:telegram:dm:42:9"
    with pytest.raises(RuntimeStoreError) as rebound:
        check_source(runner, elsewhere, entry, adapter)
    assert rebound.value.reason == "permission_denied"


@pytest.mark.asyncio
async def test_a_wake_retried_after_a_human_turn_keeps_its_identity(topic_gateway):
    """The wake committed, its receipt was missed, and a human spoke before the retry: the retry is
    the same admission, not a second run of the note, and other text under the ID is refused."""
    from gateway.platforms.event import MessageEvent
    _runner, adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the wake")
    await adapter.handle_message(MessageEvent(text="human", source=source, message_id="h1"))
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the human turn")
    count = len(_rows(authority, authority.logical_owner(first.session_id)))

    again = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert again.accepted and again.admission_id == first.admission_id and again.session_id == first.session_id
    changed = await asyncio.to_thread(_inject, relay, "other note", correlation_id=CORR1)
    assert not changed.accepted and changed.settled and changed.reason == "admission_conflict"
    assert len(_rows(authority, authority.logical_owner(first.session_id))) == count
    assert [event.text for event in turns] == ["note", "human"]


@pytest.mark.asyncio
async def test_a_keyed_fallback_carries_the_wake_identity(topic_gateway, monkeypatch):
    """A wake that loses the topic to a human turn mid-wake is admitted under its own identity, so
    its retry is recognised."""
    from gateway.platforms.event import MessageEvent
    _runner, adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    original = authority.admit_automation
    raced = []

    async def human_first(*args, **kwargs):
        if not raced:
            raced.append(True)
            await adapter.handle_message(MessageEvent(text="human", source=source, message_id="h1"))
            await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the human turn")
        return await original(*args, **kwargs)

    monkeypatch.setattr(authority, "admit_automation", human_first)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    again = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and again.accepted and again.admission_id == first.admission_id
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the note")
    assert [event.text for event in turns] == ["human", "note"]


@pytest.mark.asyncio
async def test_a_decline_never_takes_back_a_route_a_human_opened_first(topic_gateway, monkeypatch):
    """The route appears between the wake's lookup and its own open: the store reports the wake did
    not create it, so a refused wake leaves it alone even though it is untouched and empty."""
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    original = store.open_route

    def human_opens_first(src, **kwargs):
        original(src)  # the human's own open lands first
        return original(src, **kwargs)

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError("queue_full")

    monkeypatch.setattr(store, "open_route", human_opens_first)
    monkeypatch.setattr(authority, "admit_automation", refuse)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.settled and result.reason == "queue_full"
    entry = store.lookup_by_session_key(_topic_key(runner, source))
    assert entry is not None and authority.db.get_session(entry.session_id) is not None
    assert turns == [] and sent == []


@pytest.mark.asyncio
async def test_open_route_reports_only_its_own_creation(topic_gateway):
    runner, _adapter, _authority, _relay, _desk, source, _sent, _turns = topic_gateway
    store = runner.session_store
    entry, created = await asyncio.to_thread(store.open_route, source, touch_activity=False)
    assert created is True
    same, created_again = await asyncio.to_thread(store.open_route, source, touch_activity=False)
    assert same.session_id == entry.session_id and created_again is False


@pytest.mark.asyncio
async def test_a_session_recovered_from_state_keeps_its_existing_route(topic_gateway):
    """The routing index lost the topic but state.db still has its older session: the wake finds it
    through the store, classifies it, and the note takes the session's existing route."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    key = _topic_key(runner, source)
    old = await runner.async_session_store.get_or_create_session(source)
    authority.db.append_message(old.session_id, "user", "an older turn, before the ledger")
    with runner.session_store._lock:
        runner.session_store._entries.pop(key, None)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert result.accepted and result.session_id == old.session_id and _session_count(authority) == 1
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the note")
    assert not _relay_rows(authority, old.session_id)
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["uncached", "cached", "keyed", "scheduled", "pinned"])
async def test_ended_topic_wakes_once_without_inheriting_permissions(topic_gateway, path):
    cached = path != "uncached"
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    key = _topic_key(runner, source)
    old = await runner.async_session_store.get_or_create_session(source)
    db = authority.db
    db.append_message(old.session_id, "user", "previous QA turn")
    db.set_session_yolo(old.session_id, True)
    db.end_session(old.session_id, "session_reset")
    if not cached:
        with runner.session_store._lock:
            runner.session_store._entries.pop(key)
    ended = db.get_session(old.session_id)
    assert ended["ended_at"] is not None and db.session_yolo_enabled(ended)
    assert _session_count(authority) == 1
    assert runner.session_store.peek_session_id(key) == (old.session_id if cached else None)

    if path == "pinned":
        def pinned():
            return relay.inject_message("note", session_key=key, expected_session_id=old.session_id,
                                        await_dispatch=True, correlation_id=CORR1).result(timeout=20)
        result = await asyncio.to_thread(pinned)
        assert not result.accepted and result.settled and result.reason == "session_mismatch"
        assert turns == sent == [] and _session_count(authority) == 1
        return
    if path == "scheduled":
        assert await asyncio.to_thread(relay.inject_message, "note", session_key=key)
    else:
        first = (await asyncio.to_thread(_keyed, relay, key, "note", CORR1) if path == "keyed"
                 else await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1))
        assert first.accepted and first.session_key == key and first.session_id != old.session_id
        retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
        assert retry.accepted and retry.admission_id == first.admission_id and first.admission_id
        assert retry.session_id == first.session_id == runner.session_store.lookup_by_session_key(key).session_id
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the new session's note")
    current = runner.session_store.peek_session_id(key)
    assert current != old.session_id
    assert _session_count(authority) == 2 and db.get_session(old.session_id)["ended_at"] == ended["ended_at"]
    fresh = db.get_session(current)
    assert fresh["ended_at"] is None and not db.session_yolo_enabled(fresh)
    event, = turns
    assert event.internal and not event.allow_gateway_control and _topic_key(runner, event.source) == key
    row, = _rows(authority, authority.logical_owner(current))
    envelope = row["payload"]["native_text_v1"]
    assert envelope["automation"]["relay_topic"] and "provenance" not in envelope
    assert not [item for item in sent if item[3] == 0]  # Only the bot's reply may reach the topic.


def _reset_at_write_gate(monkeypatch, runner, authority, key):
    """Pause /new after publishing its route but before ending the old row."""
    import threading
    from gateway import session_runtime_workers

    published, resume = threading.Event(), threading.Event()
    store = runner.session_store
    finish = store._finish_route_transition
    tracked = session_runtime_workers.tracked_write
    resets = []

    def pause(*args, **kwargs):
        published.set()
        assert resume.wait(10)
        return finish(*args, **kwargs)

    async def intercept(owner, write, **kwargs):
        if owner is not authority or kwargs.get("prepare") is None or resets:
            return await tracked(owner, write, **kwargs)
        prepare = kwargs["prepare"]

        async def prepare_then_reset():
            commit = await prepare()
            resets.append(asyncio.create_task(runner.async_session_store.reset_session(key)))
            assert await asyncio.to_thread(published.wait, 5)

            def write_during_reset():
                try:
                    return commit()
                finally:
                    resume.set()

            return write_during_reset

        kwargs["prepare"] = prepare_then_reset
        return await tracked(owner, write, **kwargs)

    monkeypatch.setattr(store, "_finish_route_transition", pause)
    monkeypatch.setattr(session_runtime_workers, "tracked_write", intercept)
    return resets


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["origin", "keyed", "scheduled", "pinned", "ordinary"])
@pytest.mark.parametrize("transition", ["end", "reset", "write_gate"])
async def test_end_after_route_check_before_note_write(topic_gateway, monkeypatch, path, transition):
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    key, db = old.session_key, authority.db
    db.set_session_yolo(old.session_id, True)
    if path == "ordinary":
        db.append_message(old.session_id, "user", "previous QA turn")
    admit = authority.admit_automation

    async def end_before_write(*args, **kwargs):
        monkeypatch.setattr(authority, "admit_automation", admit)
        if transition == "reset":
            await runner.async_session_store.reset_session(key)
        else:
            db.end_session(old.session_id, "session_reset")
        return await admit(*args, **kwargs)

    resets = []
    if transition == "write_gate":
        resets = _reset_at_write_gate(monkeypatch, runner, authority, key)
    else:
        monkeypatch.setattr(authority, "admit_automation", end_before_write)
    if path == "pinned":
        def pinned():
            return relay.inject_message("note", session_key=key, expected_session_id=old.session_id,
                                        await_dispatch=True, correlation_id=CORR1).result(timeout=20)
        result = await asyncio.to_thread(pinned)
        if transition == "write_gate":
            fresh = await resets[0]
            assert fresh.session_id != old.session_id and not _rows(authority, fresh.session_id)
            assert not db.session_yolo_enabled(db.get_session(fresh.session_id))
        assert result.settled and not result.accepted and result.reason == "session_mismatch"
        assert not _rows(authority, old.session_id) and turns == sent == []
        return
    if path == "scheduled":
        assert await asyncio.to_thread(relay.inject_message, "note", session_key=key)
    else:
        result = (await asyncio.to_thread(_keyed, relay, key, "note", CORR1) if path == "keyed"
                  else await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1))
        assert result.accepted and result.session_id != old.session_id
    await async_wait_until(lambda: len(turns) == 1, timeout=10, what="replacement session turn")
    current = runner.session_store.peek_session_id(key)
    if transition == "write_gate":
        assert (await resets[0]).session_id == current
    assert current != old.session_id and not db.session_yolo_enabled(db.get_session(current))
    assert db.get_session(old.session_id)["ended_at"] and not _rows(authority, old.session_id)
    row, = _rows(authority, current)
    assert "provenance" not in row["payload"]["native_text_v1"]
    assert turns[0].internal and not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["origin", "keyed"])
async def test_note_waits_for_reset_row(topic_gateway, monkeypatch, path):
    import threading
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    store, key = runner.session_store, old.session_key
    published, resume, waiting = threading.Event(), threading.Event(), threading.Event()
    finish = store._finish_route_transition
    check = store.settled_live_route

    def pause(*args, **kwargs):
        published.set()
        assert resume.wait(10)
        return finish(*args, **kwargs)

    def observe(route):
        waiting.set()
        return check(route)

    monkeypatch.setattr(store, "_finish_route_transition", pause)
    monkeypatch.setattr(store, "settled_live_route", observe)
    reset = asyncio.create_task(runner.async_session_store.reset_session(key))
    try:
        assert await asyncio.to_thread(published.wait, 5)
        note = asyncio.create_task(asyncio.to_thread(_keyed, relay, key, "note", CORR1) if path == "keyed"
                                   else asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1))
        assert await asyncio.to_thread(waiting.wait, 5)
        done, _ = await asyncio.wait([note], timeout=0.25)
        assert not done and not turns
    finally:
        resume.set()
        fresh = await reset
    result = await note
    assert result.accepted and result.session_id == fresh.session_id != old.session_id
    await async_wait_until(lambda: len(turns) == 1, timeout=10, what="note after reset")
    assert len(_rows(authority, fresh.session_id)) == 1 and not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_retry_after_the_topic_was_rebound_adopts_nothing(topic_gateway, monkeypatch):
    """The ledger's identity includes the target: an admission the old conversation holds is not
    the new conversation's, so a refused retry reports its own refusal, not the old admission."""
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the wake")
    key = _topic_key(runner, source)
    fresh = await asyncio.to_thread(runner.session_store.get_or_create_session, source, force_new=True)
    assert fresh.session_id != first.session_id

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError("queue_full")

    monkeypatch.setattr(authority, "admit_automation", refuse)
    again = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not again.accepted and again.reason == "queue_full" and again.admission_id != first.admission_id
    assert runner.session_store.lookup_by_session_key(key).session_id == fresh.session_id


def _named_source(adapter):
    return adapter.build_source(chat_id="42", chat_name="Brian", chat_type="dm", user_id="42",
                                user_name="brian", thread_id="7")


@pytest.mark.asyncio
async def test_a_named_human_winning_the_race_still_takes_the_note(topic_gateway, monkeypatch):
    """Telegram sends chat and sender names; the wake's own route stores none. The note that lost the
    race to that human turn is admitted on the keyed lane against the human's committed source, as a
    plugin admission so it waits for background work instead of superseding it."""
    from gateway.platforms.event import MessageEvent
    from gateway.run_plugin_injection import _plugin_admission
    _runner, adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    named = _named_source(adapter)
    original = authority.admit_automation
    raced = []

    async def human_first(*args, **kwargs):
        if not raced:
            raced.append(True)
            await adapter.handle_message(MessageEvent(text="human", source=named, message_id="h1"))
            await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the human turn")
        return await original(*args, **kwargs)

    monkeypatch.setattr(authority, "admit_automation", human_first)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert result.accepted and result.reason == "adopted", result
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the note's turn")
    assert [event.text for event in turns] == ["human", "note"]
    rows = _rows(authority, authority.logical_owner(result.session_id))
    note = next(row for row in rows if row["admission_id"] == result.admission_id)
    assert _plugin_admission(note) and not _relay_rows(authority, result.session_id)
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_note_to_a_live_named_topic_waits_as_a_plugin_admission(topic_gateway):
    from gateway.platforms.event import MessageEvent
    from gateway.run_plugin_injection import _plugin_admission
    _runner, adapter, authority, relay, _desk, _source, _sent, turns = topic_gateway
    await adapter.handle_message(MessageEvent(text="human", source=_named_source(adapter), message_id="h1"))
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the human turn")
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert result.accepted
    rows = _rows(authority, authority.logical_owner(result.session_id))
    assert _plugin_admission(next(row for row in rows if row["admission_id"] == result.admission_id))


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["runtime_draining", "queue_full", "stale_epoch"])
async def test_a_refusal_on_the_keyed_lane_settles_the_delivery(topic_gateway, monkeypatch, reason):
    """The topic is a human's; the authority then refuses before inserting. The handle reports the
    refusal, not an indeterminate not_routed, and nothing was admitted."""
    from gateway.platforms.event import MessageEvent
    from hermes_state_runtime import RuntimeStoreError
    _runner, adapter, authority, relay, _desk, _source, _sent, turns = topic_gateway
    await adapter.handle_message(MessageEvent(text="human", source=_named_source(adapter), message_id="h1"))
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the human turn")
    owner = authority.logical_owner(next(iter(authority.sessions)))
    before = len(_rows(authority, owner))

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError(reason)

    monkeypatch.setattr(authority, "admit_automation", refuse)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.settled and result.reason == reason, result
    assert len(_rows(authority, owner)) == before and len(turns) == 1


@pytest.mark.asyncio
async def test_a_decline_removes_a_route_whose_row_was_never_written(topic_gateway, monkeypatch):
    """Row creation is best effort, so the route this wake opened may name a row that is not there.
    The untouched entry still goes back rather than staying as an empty route."""
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway

    async def lose_row_then_refuse(*args, **kwargs):
        entry = runner.session_store.lookup_by_session_key(_topic_key(runner, source))
        authority.db.discard_unused_session(entry.session_id)
        raise RuntimeStoreError("queue_full")

    monkeypatch.setattr(authority, "admit_automation", lose_row_then_refuse)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.settled and result.reason == "queue_full"
    assert runner.session_store.lookup_by_session_key(_topic_key(runner, source)) is None
    assert turns == [] and sent == []


def _keyed(relay, key, text, correlation_id):
    return relay.inject_message(text, session_key=key, await_dispatch=True,
                                correlation_id=correlation_id).result(timeout=20)


@pytest.mark.asyncio
async def test_a_keyed_note_after_a_named_human_won_the_wake_route_is_admitted(topic_gateway):
    """The wake's route stores a nameless origin; the human who then wrote there carries Telegram's
    names. A note injected by session key is compared with that committed source, not the stored one."""
    from gateway.platforms.event import MessageEvent
    from gateway.run_plugin_injection import _plugin_admission
    _runner, adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "first", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the wake")
    await adapter.handle_message(MessageEvent(text="human", source=_named_source(adapter), message_id="h1"))
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the human turn")
    result = await asyncio.to_thread(_keyed, relay, first.session_key, "keyed", CORR2)
    assert result.accepted and result.reason == "adopted", result
    await async_wait_until(lambda: len(turns) == 3, timeout=20, what="the keyed note")
    rows = _rows(authority, authority.logical_owner(result.session_id))
    assert _plugin_admission(next(row for row in rows if row["admission_id"] == result.admission_id))
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_named_human_who_opened_the_route_but_not_yet_committed_does_not_refuse_the_wake(topic_gateway):
    """The human's route open lands before the wake looks (an EMPTY route with names), their turn
    commits after: the nameless origin is the same route, so the wake is admitted, not refused."""
    runner, adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    named = _named_source(adapter)
    await asyncio.to_thread(runner.session_store.get_or_create_session, named)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert result.accepted and result.reason == "adopted", result
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the note")
    assert _session_count(authority) == 1
    assert len(_relay_rows(authority, result.session_id)) == 1
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_wake_retried_by_session_key_is_admitted_once(topic_gateway):
    """The wake's receipt was lost and relay now resolves the topic to its session key: the same
    correlation and text are the same admission, so one turn runs."""
    _runner, _adapter, authority, relay, _desk, _source, _sent, turns = topic_gateway
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the wake")
    again = await asyncio.to_thread(_keyed, relay, first.session_key, "note", CORR1)
    assert again.accepted and again.admission_id == first.admission_id, again
    other = await asyncio.to_thread(_keyed, relay, first.session_key, "other text", CORR1)
    assert not other.accepted and other.settled and other.reason == "admission_conflict"
    assert len(_rows(authority, authority.logical_owner(first.session_id))) == 1
    assert [event.text for event in turns] == ["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 3])
async def test_a_wake_refused_while_the_writer_is_locked_still_reclaims_its_route(topic_gateway, monkeypatch, failures):
    """The authority's automation write raises the raw sqlite lock error (no ledger patience): the
    delivery settles as refused, and the empty route goes back once the writer clears, however long
    that takes. The reclaim waits only briefly while it holds the route store's lock."""
    import sqlite3
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    locked = sqlite3.OperationalError("database is locked")

    async def refuse(*args, **kwargs):
        raise locked

    original = authority.db.discard_unused_session
    attempts = []

    def discard_when_writable(session_id, patience_s=None):
        attempts.append((session_id, patience_s))
        if len(attempts) <= failures:
            raise locked
        return original(session_id, patience_s=patience_s)

    monkeypatch.setattr(authority, "admit_automation", refuse)
    monkeypatch.setattr(authority.db, "discard_unused_session", discard_when_writable)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.settled and result.reason == "storage_busy", result
    await async_wait_until(lambda: runner.session_store.lookup_by_session_key(_topic_key(runner, source)) is None,
                           timeout=30, what="the reclaimed route")
    assert len(attempts) == failures + 1 and turns == [] and sent == []
    assert all(patience is not None and patience <= 1 for _id, patience in attempts), attempts


@pytest.mark.asyncio
async def test_a_declined_wake_whose_first_reclaim_meets_a_locked_writer_still_reclaims(topic_gateway, monkeypatch):
    """The refusal is not a lock, so the reclaim's own lock is the first one this wake meets."""
    import sqlite3
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    locked = sqlite3.OperationalError("database is locked")

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError("queue_full")

    original = authority.db.discard_unused_session
    attempts = []

    def discard_when_writable(session_id, patience_s=None):
        attempts.append(session_id)
        if len(attempts) == 1:
            raise locked
        return original(session_id, patience_s=patience_s)

    monkeypatch.setattr(authority, "admit_automation", refuse)
    monkeypatch.setattr(authority.db, "discard_unused_session", discard_when_writable)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.settled and result.reason == "queue_full"
    await async_wait_until(lambda: runner.session_store.lookup_by_session_key(_topic_key(runner, source)) is None,
                           timeout=30, what="the reclaimed route")
    assert len(attempts) == 2 and turns == []


@pytest.mark.asyncio
async def test_an_unrelated_storage_error_leaves_the_delivery_indeterminate(topic_gateway, monkeypatch):
    import sqlite3
    runner, _adapter, authority, relay, _desk, source, _sent, _turns = topic_gateway

    async def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(authority, "admit_automation", fail)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and not result.settled
    assert runner.session_store.lookup_by_session_key(_topic_key(runner, source)) is not None


async def _wake(relay, turns, correlation_id=CORR1, text="first"):
    first = await asyncio.to_thread(_inject, relay, text, correlation_id=correlation_id)
    await async_wait_until(lambda: len(turns) == 1, timeout=20, what="the wake")
    return first


@pytest.mark.asyncio
async def test_an_origin_wake_and_a_keyed_retry_overlapping_admit_the_note_once(topic_gateway, monkeypatch):
    """The keyed retry commits (under the plugin identity) after the origin wake looked at the ledger
    but before the wake's own write, and the keyed lane does not take the topic lock the wake holds:
    the wake's write sees its twin and is adopted from the ledger, never a second turn."""
    from gateway.session_relay_topic import _keyed_identity
    from hermes_cli.plugin_injection import active_delivery
    from hermes_state_runtime import admit_session_input
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    key = _topic_key(runner, source)
    original = authority.admit_automation
    twin = []

    async def keyed_retry_commits_first(*args, **kwargs):
        if not twin:
            owner = authority.logical_owner(runner.session_store.lookup_by_session_key(key).session_id)
            twin.append(admit_session_input(
                authority.db, epoch=authority.epoch, principal_id="automation:" + key, session_id=owner,
                request_id=_keyed_identity(key, active_delivery()),
                payload={"text": "note", "native_text_v1": {"automation": {"relay_topic": True}}})["admission_id"])
        return await original(*args, **kwargs)

    monkeypatch.setattr(authority, "admit_automation", keyed_retry_commits_first)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert result.accepted and result.admission_id == twin[0], result
    assert len(_rows(authority, authority.logical_owner(result.session_id))) == 1
    other = await asyncio.to_thread(_inject, relay, "other note", correlation_id=CORR1)
    assert not other.accepted and other.settled and other.reason == "admission_conflict"


@pytest.mark.asyncio
async def test_a_named_human_committing_during_a_keyed_note_does_not_refuse_it(topic_gateway, monkeypatch):
    """The keyed note read the route's nameless source; a named human turn commits before its write.
    The fallback lane re-reads the committed names instead of replaying the stale source."""
    from gateway.platforms.event import MessageEvent
    _runner, adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    first = await _wake(relay, turns)
    original = authority.admit_automation
    raced = []

    async def human_commits_first(*args, **kwargs):
        if not raced:
            raced.append(True)
            await adapter.handle_message(MessageEvent(text="human", source=_named_source(adapter), message_id="h1"))
            await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the human turn")
        return await original(*args, **kwargs)

    monkeypatch.setattr(authority, "admit_automation", human_commits_first)
    result = await asyncio.to_thread(_keyed, relay, first.session_key, "keyed", CORR2)
    assert result.accepted and result.reason == "adopted", result
    await async_wait_until(lambda: len(turns) == 3, timeout=20, what="the keyed note")
    assert [event.text for event in turns] == ["first", "human", "keyed"]
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_keyed_note_refused_before_any_insert_settles_the_delivery(topic_gateway, monkeypatch):
    import sqlite3
    from hermes_state_runtime import RuntimeStoreError
    _runner, _adapter, authority, relay, _desk, _source, _sent, turns = topic_gateway
    first = await _wake(relay, turns)
    count = len(_rows(authority, authority.logical_owner(first.session_id)))

    async def draining(*args, **kwargs):
        raise RuntimeStoreError("runtime_draining")

    async def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    async def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    original = authority.admit_automation
    for refusal, reason in ((draining, "runtime_draining"), (locked, "storage_busy")):
        monkeypatch.setattr(authority, "admit_automation", refusal)
        result = await asyncio.to_thread(_keyed, relay, first.session_key, "keyed", CORR2)
        assert not result.accepted and result.settled and result.reason == reason, result
    monkeypatch.setattr(authority, "admit_automation", broken)
    result = await asyncio.to_thread(_keyed, relay, first.session_key, "keyed", CORR2)
    assert not result.accepted and not result.settled, result  # a storage error may follow a commit
    monkeypatch.setattr(authority, "admit_automation", original)
    assert len(_rows(authority, authority.logical_owner(first.session_id))) == count
    again = await asyncio.to_thread(_keyed, relay, first.session_key, "keyed", CORR2)
    assert again.accepted  # the settled refusals left the correlation unused, so the retry runs


@pytest.mark.asyncio
async def test_a_keyed_wake_note_without_a_valid_correlation_is_refused(topic_gateway):
    """Without a correlation ID a retry has no identity and could run a second turn: a topic the
    relay wake owns refuses the note, while a topic with a human turn takes it as any plugin note."""
    from gateway.platforms.event import MessageEvent
    runner, adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    first = await _wake(relay, turns)
    owner = authority.logical_owner(first.session_id)
    for corr in (None, "not-a-correlation"):
        result = await asyncio.to_thread(_keyed, relay, first.session_key, "keyed", corr)
        assert not result.accepted and result.settled and result.reason == "invalid_correlation", result
    assert len(_rows(authority, owner)) == 1 and len(turns) == 1
    await adapter.handle_message(MessageEvent(text="human", source=source, message_id="h1"))
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the human turn")
    result = await asyncio.to_thread(_keyed, relay, first.session_key, "ordinary", None)
    assert result.accepted, result
    await async_wait_until(lambda: len(turns) == 3, timeout=20, what="the ordinary note")


@pytest.mark.asyncio
async def test_a_named_human_committing_before_the_lane_is_chosen_does_not_refuse_the_note(topic_gateway, monkeypatch):
    """The keyed note read the route's nameless source, then a named human committed, and only then
    is the topic classified: the ordinary admission uses the names committed by that point."""
    from gateway.platforms.event import MessageEvent
    runner, adapter, _authority, relay, _desk, _source, sent, turns = topic_gateway
    first = await _wake(relay, turns)
    original = runner._relay_topic_lane
    raced = []

    async def human_commits_then_classify(*args, **kwargs):
        if not raced:
            raced.append(True)
            await adapter.handle_message(MessageEvent(text="human", source=_named_source(adapter), message_id="h1"))
            await async_wait_until(lambda: len(turns) == 2, timeout=20, what="the human turn")
        return await original(*args, **kwargs)

    monkeypatch.setattr(runner, "_relay_topic_lane", human_commits_then_classify)
    result = await asyncio.to_thread(_keyed, relay, first.session_key, "keyed", CORR2)
    assert result.accepted and result.reason == "adopted", result
    await async_wait_until(lambda: len(turns) == 3, timeout=20, what="the keyed note")
    assert [event.text for event in turns] == ["first", "human", "keyed"]
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_the_reclaim_never_waits_on_the_writer_inside_the_route_lock(topic_gateway, monkeypatch):
    """A foreign writer holds state.db while the refused wake takes its route back: other routing
    lookups (which take the store lock) keep moving meanwhile."""
    import threading
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, _sent, _turns = topic_gateway
    store = runner.session_store
    original = authority.db.discard_unused_session
    probes = []

    def discard_while_lookups_proceed(session_id, patience_s=None):
        def lookup():
            with store._lock:
                pass
        thread = threading.Thread(target=lookup, daemon=True)
        thread.start()
        thread.join(timeout=5)
        probes.append(not thread.is_alive())
        return original(session_id, patience_s=patience_s)

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError("queue_full")

    monkeypatch.setattr(authority, "admit_automation", refuse)
    monkeypatch.setattr(authority.db, "discard_unused_session", discard_while_lookups_proceed)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.reason == "queue_full"
    assert probes == [True] and store.lookup_by_session_key(_topic_key(runner, source)) is None


@pytest.mark.asyncio
async def test_a_reclaim_is_durable_only_once_state_db_drops_the_route(topic_gateway, monkeypatch):
    """The routing save logs a state.db failure and goes on once sessions.json is written. The
    reclaim treats that as not done: a retry removes the stale binding from state.db, so a
    restart cannot load it back."""
    import sqlite3
    from hermes_state_runtime import RuntimeStoreError
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    store = runner.session_store
    key = _topic_key(runner, source)
    original = authority.db.apply_gateway_routing_delta
    failures = []

    def fail_once(upserts, removed, **kwargs):
        if list(removed) and not failures:  # the removal's save, not the route's creation
            failures.append(True)
            raise sqlite3.OperationalError("database is locked")
        return original(upserts, removed, **kwargs)

    async def refuse(*args, **kwargs):
        raise RuntimeStoreError("queue_full")

    monkeypatch.setattr(authority, "admit_automation", refuse)
    monkeypatch.setattr(authority.db, "apply_gateway_routing_delta", fail_once)
    result = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert not result.accepted and result.reason == "queue_full"
    await async_wait_until(
        lambda: authority.db.load_gateway_routing_entry(key, scope=store._routing_scope()) is None,
        timeout=30, what="the route leaving state.db")
    assert failures and store.lookup_by_session_key(key) is None
    from gateway.session import SessionStore
    reloaded = SessionStore(store.sessions_dir, store.config)
    reloaded._db = authority.db
    assert reloaded.lookup_by_session_key(key) is None
    assert turns == []

@pytest.mark.asyncio
async def test_mailbox_keyed_followup_after_wake(topic_gateway):
    # The mailbox owns keyed deduplication and only asks the gateway to schedule.
    _, _, authority, relay, _, _, sent, turns = topic_gateway
    first = await _wake(relay, turns)
    assert await asyncio.to_thread(relay.inject_message, "followup", session_key=first.session_key)
    await async_wait_until(lambda: len(turns) == 2, timeout=5, what="mailbox followup")
    assert turns[1].internal and turns[1].text == "followup"
    rows = _rows(authority, authority.logical_owner(first.session_id))
    assert len(rows) == 2
    envelope = rows[1]["payload"]["native_text_v1"]
    assert envelope["automation"]["relay_topic"] and "provenance" not in envelope
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_other_topic_save_during_refused_reclaim_preserves_admitted_note(topic_gateway):
    from gateway.session import SessionStore
    from gateway.session_envelope import restore_native_source

    runner, adapter, authority, relay, _, source, _, turns = topic_gateway
    store = runner.session_store
    entry, created = await asyncio.to_thread(store.open_route, source, touch_activity=False)
    assert created
    result = await asyncio.to_thread(_keyed, relay, entry.session_key, "other", CORR1)
    assert result.accepted
    await async_wait_until(lambda: len(turns) == 1, timeout=5, what="keyed admission")
    other = adapter.build_source(chat_id="42", chat_type="dm", user_id="42", thread_id="8")
    attempted = []

    def discard():
        attempted.append(store.get_or_create_session(other))
        return authority.db.discard_unused_session(entry.session_id)

    assert not await asyncio.to_thread(store.release_untouched_route, entry.session_key, entry.session_id, discard)
    assert attempted
    reloaded = SessionStore(store.sessions_dir, store.config)
    reloaded._db = authority.db
    runner.session_store = reloaded
    payload = _rows(authority, authority.logical_owner(entry.session_id))[0]["payload"]
    assert restore_native_source(payload, runner).thread_id == "7"
    assert reloaded.peek_session_id(entry.session_key) == entry.session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["origin", "keyed"])
async def test_note_joins_human_before_the_session_row_lands(topic_gateway, monkeypatch, path):
    import threading
    from gateway.platforms.event import MessageEvent

    runner, adapter, authority, relay, _, source, _, turns = topic_gateway
    store = runner.session_store
    key = _topic_key(runner, source)
    published, resume = threading.Event(), threading.Event()
    finish = store._finish_route_transition

    def delayed(*args, **kwargs):
        published.set()
        assert resume.wait(10)
        return finish(*args, **kwargs)

    monkeypatch.setattr(store, "_finish_route_transition", delayed)
    human = asyncio.create_task(adapter.handle_message(MessageEvent(text="human", source=source, message_id="h1")))
    assert await asyncio.to_thread(published.wait, 5)
    flight = store._inflight_sessions[key]
    wait = flight.event.wait

    def joined():
        resume.set()
        return wait(5)

    monkeypatch.setattr(flight.event, "wait", joined)
    try:
        result = (await asyncio.to_thread(_keyed, relay, key, "note", CORR1) if path == "keyed"
                  else await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1))
    finally:
        resume.set()
        await human
    assert result.accepted and result.session_id == store.peek_session_id(key)
    await async_wait_until(lambda: len(turns) == 2, timeout=10, what="both turns")
    assert sorted(event.text for event in turns) == ["human", "note"] and _session_count(authority) == 1


@pytest.mark.asyncio
async def test_human_joining_a_declined_wake_keeps_the_shared_route(topic_gateway, monkeypatch):
    import threading

    runner, _, authority, _, _, source, _, _ = topic_gateway
    store = runner.session_store
    key = _topic_key(runner, source)
    ready, joined, resume = threading.Event(), threading.Event(), threading.Event()
    create = store._get_or_create_session_impl

    def hold_creation(*args, **kwargs):
        result = create(*args, **kwargs)
        event = store._inflight_sessions[key].event
        wait = event.wait

        def delay_joiner():
            joined.set()
            assert wait(5) and resume.wait(5)

        monkeypatch.setattr(event, "wait", delay_joiner)
        ready.set()
        assert joined.wait(5)
        return result

    monkeypatch.setattr(store, "_get_or_create_session_impl", hold_creation)
    wake = asyncio.create_task(asyncio.to_thread(store.open_route, source, touch_activity=False))
    assert await asyncio.to_thread(ready.wait, 5)
    human = asyncio.create_task(asyncio.to_thread(store.get_or_create_session, source))
    try:
        entry, owned = await wake
        if owned:
            await asyncio.to_thread(store.release_untouched_route, key, entry.session_id,
                                    lambda: authority.db.discard_unused_session(entry.session_id))
    finally:
        resume.set()
    current = await human
    assert current.session_id == store.peek_session_id(key) == entry.session_id
    assert authority.db.get_session(current.session_id) is not None


@pytest.mark.asyncio
async def test_route_open_during_reclaim_never_adopts_the_doomed_row(topic_gateway, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    runner, _, authority, _, _, source, _, _ = topic_gateway
    store = runner.session_store
    entry, created = await asyncio.to_thread(store.open_route, source, touch_activity=False)
    assert created
    started, proceed = threading.Event(), threading.Event()

    def discard():
        started.set()
        assert proceed.wait(5)
        return authority.db.discard_unused_session(entry.session_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        removal = pool.submit(store.release_untouched_route, entry.session_key, entry.session_id, discard)
        assert await asyncio.to_thread(started.wait, 5)
        # Release the writer once the opener joins the removal or finishes independently.
        flight = store._inflight_sessions.get(entry.session_key)
        if flight is not None:
            wait = flight.event.wait

            def joining():
                proceed.set()
                return wait(5)

            monkeypatch.setattr(flight.event, "wait", joining)
        opening = pool.submit(store.get_or_create_session, source)
        opening.add_done_callback(lambda _: proceed.set())
        assert await asyncio.wrap_future(removal)
        current = await asyncio.wrap_future(opening)
    assert current.session_id != entry.session_id
    assert authority.db.get_session(current.session_id) is not None
    assert store.lookup_by_session_key(entry.session_key).session_id == current.session_id


def _change_route(store, key, transition, departed):
    """The route changes a topic note can straddle: a handoff releasing the topic, a failed switch
    rolling back onto the departed conversation, and /new."""
    if transition == "release":
        assert store.release_route(key, store.peek_session_id(key))
    elif transition == "restore":
        assert store.restore_route(departed, expected_session_id=store.peek_session_id(key))
    else:
        store.reset_session(key)


async def _quiesce(authority):
    """Until every session worker and runtime mutation the gateway started has finished, so a late
    or duplicate turn would already be recorded."""
    from gateway.session_runtime_workers import mutation_tasks

    while pending := [live.task for live in authority.sessions.values() if live.task and not live.task.done()] \
            + list(mutation_tasks(authority)):
        await asyncio.gather(*pending, return_exceptions=True)


def _route_change_at_commit(monkeypatch, runner, authority, key, change, order):
    """Run *change* once, right after this note's admission is prepared: ``before`` the guarded
    write, or ``during`` it (started once the write holds the route's flight, so it must wait)."""
    import threading
    from gateway import session_runtime_workers

    store, tracked, fired = runner.session_store, session_runtime_workers.tracked_write, []

    async def intercept(owner, write, **kwargs):
        if owner is not authority or kwargs.get("prepare") is None or fired:
            return await tracked(owner, write, **kwargs)
        prepare = kwargs["prepare"]

        async def prepare_then_change():
            commit = await prepare()
            fired.append(True)
            if order == "before":
                await asyncio.to_thread(change)
                return commit

            def commit_during_change():
                # A barrier, not a poll: once the write holds the route's flight the change starts,
                # and the write commits only after the change is blocked on that flight.
                errors, waiting = [], threading.Event()
                committing = threading.get_ident()
                original = store.exclusive_route

                @contextlib.contextmanager
                def barrier(route_key):
                    if route_key != key:
                        with original(route_key):
                            yield
                        return
                    if threading.get_ident() != committing:
                        waiting.set()
                        with original(route_key):
                            yield
                        return
                    with original(route_key):
                        changing.start()
                        assert waiting.wait(10), "the route change never reached the note's flight"
                        yield

                def run_change():
                    try:
                        change()
                    except BaseException as exc:  # surfaced on the test's thread below
                        errors.append(exc)

                changing = threading.Thread(target=run_change, daemon=True)
                store.exclusive_route = barrier
                try:
                    return commit()
                finally:
                    del store.exclusive_route
                    if changing.is_alive() or changing.ident is not None:
                        changing.join(10)
                    assert changing.ident is not None, "the note's write never took the route's flight"
                    assert not changing.is_alive(), "the route change never finished"
                    if errors:
                        raise errors[0]
            return commit_during_change

        kwargs["prepare"] = prepare_then_change
        return await tracked(owner, write, **kwargs)

    monkeypatch.setattr(session_runtime_workers, "tracked_write", intercept)
    return fired


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["origin", "keyed", "pinned"])
@pytest.mark.parametrize("order", ["before", "during"])
@pytest.mark.parametrize("transition", ["release", "restore", "reset"])
async def test_route_change_around_note_commit_never_loses_it(topic_gateway, monkeypatch, path, order, transition):
    """Every route change, not only /new, is serialized with a topic note's guarded write, and a note
    committed before the change follows the topic: it runs once, on the conversation the topic holds
    when it runs. A pinned note declines rather than enter another conversation."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    key, db = departed.session_key, authority.db
    db.set_session_yolo(departed.session_id, True)
    if transition == "restore":
        await runner.async_session_store.reset_session(key)  # a switch the rollback undoes
    pin = store.peek_session_id(key)
    fired = _route_change_at_commit(monkeypatch, runner, authority, key,
                                    lambda: _change_route(store, key, transition, departed), order)
    if path == "pinned":
        result = await asyncio.to_thread(lambda: relay.inject_message(
            "note", session_key=key, expected_session_id=pin, await_dispatch=True,
            correlation_id=CORR1).result(timeout=20))
    else:
        result = (await asyncio.to_thread(_keyed, relay, key, "note", CORR1) if path == "keyed"
                  else await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1))
    assert fired
    if path == "pinned" and not result.accepted:
        assert result.settled and result.reason == "session_mismatch"
        assert not _rows(authority, pin) and turns == [] and sent == []
        return
    assert result.accepted, result
    if path == "pinned" and order == "during":
        # Committed on the pinned conversation before the route left it: the pin keeps it there, so
        # it settles cancelled with its conversation's route gone and never runs anywhere else.
        await async_wait_until(lambda: [row["outcome"] for row in _rows(authority, pin)] == ["cancelled"],
                               timeout=15, what="the pinned note's settlement")
        assert turns == [] and not [item for item in sent if item[3] == 0]
        return
    await async_wait_until(lambda: len(turns) == 1, timeout=15, what="the note's one turn")
    current = store.peek_session_id(key)
    owner = authority.logical_owner(current)

    def settled():
        return [row for row in _rows(authority, owner) if row["status"] == "terminal"
                and row["outcome"] != "cancelled"]
    await async_wait_until(lambda: settled(), timeout=15, what="the note's settlement")
    await _quiesce(authority)
    for session_id in {pin, owner}:
        assert not list_session_admissions(db, session_id=session_id), session_id
    assert len(turns) == 1 and turns[0].internal
    ran = [row for row in _rows(authority, owner) if row["status"] != "queued"]
    assert [row["outcome"] for row in ran if row["outcome"] != "cancelled"] == ["completed"], ran
    if path == "pinned":
        assert owner == authority.logical_owner(pin)  # a pin never enters another conversation
    if transition != "restore" and current != departed.session_id:
        assert not db.session_yolo_enabled(db.get_session(current))
    for row in ran:
        assert "provenance" not in row["payload"].get("native_text_v1", {})
    assert not [item for item in sent if item[3] == 0]


class _DrainHold:
    """Holds every FIFO drain the authority would start until released, so a route change lands
    deterministically after a note committed and before any drain looks at it."""

    def __init__(self, monkeypatch, authority):
        self.original, self.held, self.open, self.holding = authority._schedule, [], set(), True
        monkeypatch.setattr(authority, "_schedule", self._schedule)

    def _schedule(self, ref):
        if self.holding and ref.session_id not in self.open:
            if ref not in self.held:
                self.held.append(ref)
            return
        self.original(ref)

    def release(self, owner=None):
        if owner is None:
            self.holding = False
        else:
            self.open.add(owner)
        refs = [ref for ref in self.held if owner is None or ref.session_id == owner]
        self.held = [ref for ref in self.held if ref not in refs]
        for ref in refs:
            self.original(ref)


async def _one_turn(authority, turns, sent):
    await async_wait_until(lambda: len(turns) == 1, timeout=15, what="the note's one turn")
    await _quiesce(authority)
    assert len(turns) == 1 and turns[0].internal  # a trusted note, never a human turn
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_handoff_release_after_commit_still_delivers_the_note(topic_gateway, monkeypatch):
    """Router loss 1: the topic's route is released (a handoff moved its conversation elsewhere)
    after the note committed and before its drain ran. The note belongs to the topic: it wakes the
    topic's next conversation once, and never pulls the handed-off conversation back into the topic."""
    runner, adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and turns == [] and hold.held
    key, owner = first.session_key, authority.logical_owner(first.session_id)
    # The handoff: topic 8 now routes to (and is bound to) the conversation, then topic 7 lets go.
    elsewhere = adapter.build_source(chat_id="42", chat_type="dm", user_id="42", thread_id="8")
    other_key = runner._session_key_for_source(elsewhere)
    await runner.async_session_store.get_or_create_session(elsewhere)
    moved = await asyncio.to_thread(runner.session_store.switch_session, other_key, first.session_id)
    assert moved is not None and moved.session_id == first.session_id
    authority.db.bind_telegram_topic(chat_id="42", thread_id="8", user_id="42", session_key=other_key,
                                     session_id=first.session_id, move_session=True)
    assert await asyncio.to_thread(runner.session_store.release_route, key, first.session_id)
    hold.release()
    await _one_turn(authority, turns, sent)
    current = runner.session_store.peek_session_id(key)
    assert current not in (None, first.session_id)  # never pulled back from the topic it moved to
    assert runner.session_store.peek_session_id(other_key) == first.session_id
    assert _topic_key(runner, turns[0].source) == key
    assert not _rows(authority, owner)  # moved, never copied or cancelled
    row, = _rows(authority, authority.logical_owner(current))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_note_into_an_older_topic_follows_a_reset_after_commit(topic_gateway, monkeypatch):
    """Router loss 2: a note into a topic an older session holds takes the keyed lane, whose
    internal snapshot of the session is not a caller pin. /new after commit moves it, not cancels it."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    authority.db.append_message(old.session_id, "user", "previous QA turn")
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == old.session_id
    fresh = await runner.async_session_store.reset_session(old.session_key)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert runner.session_store.peek_session_id(old.session_key) == fresh.session_id
    assert [row["outcome"] for row in _rows(authority, authority.logical_owner(fresh.session_id))] == ["completed"]


@pytest.mark.asyncio
async def test_a_transient_lock_while_a_note_moves_does_not_lose_it(topic_gateway, monkeypatch):
    """Router loss 3: each admission-ledger write the move needs meets one held writer. A held
    writer commits nothing, so it is retried, never read as a refusal of the note."""
    import sqlite3
    runner, _adapter, authority, relay, _desk, _source, sent, turns = topic_gateway
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and turns == [] and hold.held
    await runner.async_session_store.reset_session(first.session_key)
    db, execute, locked = authority.db, authority.db._execute_write, set()

    def flaky(write, *args, **kwargs):
        kind = getattr(write, "__qualname__", "").split(".")[0]
        if kind in {"prepare_owned_write", "admit_session_input", "_move_write"}:
            if kind not in locked:
                locked.add(kind)
                raise sqlite3.OperationalError("database is locked")
        return execute(write, *args, **kwargs)

    monkeypatch.setattr(db, "_execute_write", flaky)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert "_move_write" in locked  # the move itself met the held writer and was retried


@pytest.mark.asyncio
async def test_a_note_moved_then_moved_back_runs_once(topic_gateway, monkeypatch):
    """Router loss 4: the note leaves A for B (/new), then a failed switch restores A before B's
    drain runs. The same note returns to A and runs there once; neither copy is cancelled unrun."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id
    a = authority.logical_owner(departed.session_id)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    hold.release(a)
    await async_wait_until(lambda: not [row for row in _rows(authority, a) if row["status"] == "queued"],
                           timeout=15, what="the note leaving A")
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert store.peek_session_id(departed.session_key) == departed.session_id
    ran = [row for sid in {a, authority.logical_owner(fresh.session_id)} for row in _rows(authority, sid)]
    assert [row["outcome"] for row in ran if row["outcome"] != "cancelled"] == ["completed"]


@pytest.mark.asyncio
async def test_an_ended_topic_wake_drops_live_permissions_and_rebinds_the_topic(topic_gateway, monkeypatch):
    """A conversation the relay opens on an ended topic inherits neither the topic's live /yolo nor
    its binding: the binding names the new conversation, so no later turn heals back to the ended one."""
    from tools import approval
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    monkeypatch.setattr(runner, "_telegram_topic_mode_enabled", lambda source: True)
    key = _topic_key(runner, source)
    old = await runner.async_session_store.get_or_create_session(source)
    db = authority.db
    db.append_message(old.session_id, "user", "previous QA turn")
    await asyncio.to_thread(runner._record_telegram_topic_binding, source, old)
    approval.enable_session_yolo(key)
    db.end_session(old.session_id, "session_reset")
    try:
        first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
        assert first.accepted and first.session_id != old.session_id
        await _one_turn(authority, turns, sent)
        assert not approval.is_session_yolo_enabled(key)
        binding = db.get_telegram_topic_binding(chat_id="42", thread_id="7")
        assert binding and binding["session_id"] == first.session_id
    finally:
        approval.clear_session(key)


@pytest.mark.asyncio
async def test_a_route_change_after_the_drains_check_and_before_its_claim_keeps_the_note(topic_gateway, monkeypatch):
    """The drain checked the topic still routes to its conversation; /new lands before the claim
    commits. The claim refuses rather than start the note on the departed conversation, and the note
    then moves to the topic's new conversation and runs there once."""
    from gateway import session_envelope
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id and turns == []
    checked, original = [], session_envelope.check_native_route

    async def check_then_reset(runner_, payload, *args, **kwargs):
        result = await original(runner_, payload, *args, **kwargs)
        if not checked and (payload.get("native_text_v1") or {}).get("automation", {}).get("follows_topic"):
            checked.append(True)
            await runner.async_session_store.reset_session(departed.session_key)
        return result

    monkeypatch.setattr(session_envelope, "check_native_route", check_then_reset)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert checked
    current = runner.session_store.peek_session_id(departed.session_key)
    assert current != departed.session_id
    assert _topic_key(runner, turns[0].source) == departed.session_key
    assert not _rows(authority, authority.logical_owner(departed.session_id))
    row, = _rows(authority, authority.logical_owner(current))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_retry_on_the_new_conversation_then_a_rollback_runs_the_note_once(topic_gateway, monkeypatch):
    """A copy of the wake cancelled as a duplicate never blocks the live copy: A's note retires as
    B's twin after /new, then a failed switch restores A. B's copy moves back to A and runs once."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    a = authority.logical_owner(departed.session_id)
    assert first.accepted and first.session_id == departed.session_id
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    b = authority.logical_owner(fresh.session_id)
    retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert retry.accepted and retry.session_id == fresh.session_id
    hold.release(a)
    await async_wait_until(lambda: [row["outcome"] for row in _rows(authority, a)] == ["cancelled"],
                           timeout=15, what="A's copy retiring as B's twin")
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    hold.release()
    await _one_turn(authority, turns, sent)
    ran = [row for sid in {a, b} for row in _rows(authority, sid)]
    assert [row["outcome"] for row in ran if row["outcome"] != "cancelled"] == ["completed"], ran


@pytest.mark.asyncio
async def test_a_moving_note_never_overfills_the_destination_queue(topic_gateway, monkeypatch):
    """The move honours the destination FIFO's cap: at the cap it waits, then moves once there is
    room, so the queue never holds more than the cap and the note still runs."""
    import hermes_state_runtime
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    a = authority.logical_owner(departed.session_id)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    b = authority.logical_owner(fresh.session_id)
    second = await asyncio.to_thread(_inject, relay, "other note", correlation_id=CORR2)
    assert first.accepted and second.accepted and second.session_id == fresh.session_id
    monkeypatch.setattr(hermes_state_runtime, "ADMISSION_QUEUE_MAX", 1)
    outcomes, move = [], session_relay_topic._move_write

    def recorded(*args, **kwargs):
        outcomes.append(move(*args, **kwargs))
        return outcomes[-1]

    monkeypatch.setattr(session_relay_topic, "_move_write", recorded)
    hold.release(a)
    await async_wait_until(lambda: "full" in outcomes, timeout=15, what="the move meeting a full queue")
    assert len([row for row in _rows(authority, b) if row["status"] == "queued"]) == 1
    assert [row["status"] for row in _rows(authority, a)] == ["queued"]  # waiting, not refused
    hold.release()
    await async_wait_until(lambda: len(turns) == 2, timeout=20, what="both notes")
    await _quiesce(authority)
    assert sorted(turn.text for turn in turns) == ["note", "other note"]
    assert sorted(row["outcome"] for row in _rows(authority, b)) == ["completed", "completed"]
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("history", [True, False])
@pytest.mark.parametrize("handoff", [True, False])
async def test_a_pinned_note_on_a_released_topic_never_strands_the_next_note(topic_gateway, monkeypatch, handoff,
                                                                              history):
    """The topic's route is released, by a handoff or bare, while a pinned note and an unpinned
    note wait on it. Neither is stranded: the unpinned note runs once on the topic, and the pinned
    one runs only on its own conversation, else it is refused."""
    runner, adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    key = departed.session_key
    if history:  # an existing topic: its notes take the keyed lane
        authority.db.append_message(departed.session_id, "user", "previous QA turn")
    hold = _DrainHold(monkeypatch, authority)
    pinned = await asyncio.to_thread(lambda: relay.inject_message(
        "pinned", session_key=key, expected_session_id=departed.session_id, await_dispatch=True,
        correlation_id=CORR1).result(timeout=20))
    loose = await asyncio.to_thread(_inject, relay, "loose", correlation_id=CORR2)
    assert pinned.accepted and loose.accepted and loose.session_id == departed.session_id
    if handoff:
        elsewhere = adapter.build_source(chat_id="42", chat_type="dm", user_id="42", thread_id="8")
        other_key = runner._session_key_for_source(elsewhere)
        await runner.async_session_store.get_or_create_session(elsewhere)
        assert await asyncio.to_thread(runner.session_store.switch_session, other_key, departed.session_id)
        authority.db.bind_telegram_topic(chat_id="42", thread_id="8", user_id="42", session_key=other_key,
                                         session_id=departed.session_id, move_session=True)
    assert await asyncio.to_thread(runner.session_store.release_route, key, departed.session_id)
    hold.release()
    a = authority.logical_owner(departed.session_id)
    await async_wait_until(lambda: not [row for row in _rows(authority, a) if row["status"] != "terminal"],
                           timeout=15, what="both notes settling")
    await async_wait_until(lambda: "loose" in [turn.text for turn in turns], timeout=15, what="the loose note")
    await _quiesce(authority)
    assert all(_topic_key(runner, turn.source) == key for turn in turns)
    current = runner.session_store.peek_session_id(key)
    ran = [row for sid in {a, authority.logical_owner(current)} for row in _rows(authority, sid)]
    by_text = {row["payload"]["text"]: row for row in ran}
    assert by_text["loose"]["outcome"] == "completed"
    if by_text["pinned"]["outcome"] == "completed":
        assert by_text["pinned"]["target_session_id"] == a  # ran on its own conversation only
    else:
        assert by_text["pinned"]["outcome"] == "cancelled" and "pinned" not in [turn.text for turn in turns]
    if handoff:
        assert current not in (None, departed.session_id)
    assert not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_a_note_on_a_suspended_topic_moves_to_its_next_conversation(topic_gateway, monkeypatch):
    """/stop suspends the topic's conversation after the note committed. The note neither retries
    against the suspended route forever nor runs there: it opens the topic's next conversation once."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id
    assert await asyncio.to_thread(runner.session_store.suspend_session, departed.session_key)
    hold.release()
    await _one_turn(authority, turns, sent)
    current = runner.session_store.lookup_by_session_key(departed.session_key)
    assert current.session_id != departed.session_id and not current.suspended
    row, = _rows(authority, authority.logical_owner(current.session_id))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_late_topic_binding_never_reverses_a_newer_reset(topic_gateway, monkeypatch):
    """The relay binds the topic to the conversation it opened. A /new that rebinds the topic
    before that write lands wins: the late write is dropped, so no turn heals back to the ended one."""
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    monkeypatch.setattr(runner, "_telegram_topic_mode_enabled", lambda source: True)
    key = _topic_key(runner, source)
    bind, reset = session_relay_topic.bind_kept, []

    async def late(runner_, source_, entry):
        # /new lands (route then binding, as the slash command does) before the relay's write.
        fresh = await runner.async_session_store.reset_session(key)
        await asyncio.to_thread(runner._record_telegram_topic_binding, source, fresh)
        reset.append(fresh)
        await bind(runner_, source_, entry)

    monkeypatch.setattr(session_relay_topic, "bind_kept", late)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and reset
    binding = authority.db.get_telegram_topic_binding(chat_id="42", thread_id="7")
    assert binding and binding["session_id"] == reset[0].session_id != first.session_id
    await _one_turn(authority, turns, sent)


@pytest.mark.asyncio
async def test_a_retry_that_ran_after_a_reset_never_runs_again_after_a_rollback(topic_gateway, monkeypatch):
    """The note waits on A, /new moves the topic to B and the retry runs there. A failed switch then
    restores A: A's copy of the same wake never runs a second time."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    a = authority.logical_owner(departed.session_id)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    retry = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and retry.accepted and retry.session_id == fresh.session_id
    hold.release(authority.logical_owner(fresh.session_id))
    await _one_turn(authority, turns, sent)
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    hold.release()
    await async_wait_until(lambda: not [row for row in _rows(authority, a) if row["status"] == "queued"],
                           timeout=15, what="A's copy settling")
    await _quiesce(authority)
    assert len(turns) == 1
    assert [row["outcome"] for row in _rows(authority, a)] == ["cancelled"]


@pytest.mark.asyncio
async def test_a_rollback_before_the_retarget_keeps_the_note(topic_gateway, monkeypatch):
    """The head's route conflicted twice (/new moved the topic), then a failed switch restored A
    before the retarget read the route. The topic names A again: the note runs there, never cancelled."""
    from gateway import session_relay_topic
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    original, restored = session_relay_topic.retarget, []

    async def rollback_first(authority_, ref, row):
        if not restored:
            restored.append(await asyncio.to_thread(store.restore_route, departed,
                                                    expected_session_id=fresh.session_id))
        return await original(authority_, ref, row)

    monkeypatch.setattr(session_relay_topic, "retarget", rollback_first)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert restored == [True]
    row, = _rows(authority, authority.logical_owner(departed.session_id))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


def _after_route_check(monkeypatch, change):
    """Run *change* once, after the drain's route check of a relay note and before its claim."""
    from gateway import session_envelope
    checked, original = [], session_envelope.check_native_route

    async def check_then_change(runner_, payload, *args, **kwargs):
        result = await original(runner_, payload, *args, **kwargs)
        if not checked and "automation" in payload.get("native_text_v1", {}):
            checked.append(True)
            await change()
        return result

    monkeypatch.setattr(session_envelope, "check_native_route", check_then_change)
    return checked


@pytest.mark.asyncio
async def test_a_suspension_after_the_drains_check_never_runs_the_note_there(topic_gateway, monkeypatch):
    """/stop suspends the topic's conversation after the drain checked its route and before the
    claim: the note runs once on the topic's next conversation, never on the suspended one."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    assert first.accepted and first.session_id == departed.session_id

    async def suspend():
        assert await asyncio.to_thread(runner.session_store.suspend_session, departed.session_key)
    checked = _after_route_check(monkeypatch, suspend)
    hold.release()
    await _one_turn(authority, turns, sent)
    assert checked
    current = runner.session_store.lookup_by_session_key(departed.session_key)
    assert current.session_id != departed.session_id and not current.suspended
    assert not _rows(authority, authority.logical_owner(departed.session_id))
    row, = _rows(authority, authority.logical_owner(current.session_id))
    assert row["outcome"] == "completed" and row["admission_id"] == first.admission_id


@pytest.mark.asyncio
async def test_a_pinned_note_never_runs_after_a_reset_between_check_and_claim(topic_gateway, monkeypatch):
    """/new lands after the drain checked a pinned note's route and before its claim: the pin never
    runs on the departed conversation's topic. It is refused, and nothing runs."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    pinned = await asyncio.to_thread(lambda: relay.inject_message(
        "pinned", session_key=departed.session_key, expected_session_id=departed.session_id,
        await_dispatch=True, correlation_id=CORR1).result(timeout=20))
    assert pinned.accepted

    async def reset():
        await runner.async_session_store.reset_session(departed.session_key)
    checked = _after_route_check(monkeypatch, reset)
    hold.release()
    a = authority.logical_owner(departed.session_id)
    await async_wait_until(lambda: [row["outcome"] for row in _rows(authority, a)] == ["cancelled"],
                           timeout=15, what="the pinned note's refusal")
    await _quiesce(authority)
    assert checked and turns == [] and not [item for item in sent if item[3] == 0]


@pytest.mark.asyncio
async def test_other_text_under_an_accepted_correlation_never_replaces_the_note(topic_gateway, monkeypatch):
    """After /new, a retry under the same correlation ID with other text is refused: the accepted
    note keeps its place and runs once with its own text."""
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)
    first = await asyncio.to_thread(_inject, relay, "note", correlation_id=CORR1)
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    other = await asyncio.to_thread(_inject, relay, "other text", correlation_id=CORR1)
    assert first.accepted and not other.accepted and other.reason == "admission_conflict"
    assert not _rows(authority, authority.logical_owner(fresh.session_id))
    hold.release()
    await _one_turn(authority, turns, sent)
    assert turns[0].text == "note"


@pytest.mark.asyncio
async def test_a_retry_of_a_cancelled_pinned_note_is_not_adopted(topic_gateway, monkeypatch):
    """A pinned note is refused once /new moved its topic; a failed switch then restores its
    conversation. A retry of the same wake reports the cancellation, never a false adoption."""
    runner, _adapter, authority, relay, _desk, source, _sent, turns = topic_gateway
    store = runner.session_store
    departed = await runner.async_session_store.get_or_create_session(source)
    hold = _DrainHold(monkeypatch, authority)

    def pinned_inject():
        return relay.inject_message("pinned", session_key=departed.session_key,
                                    expected_session_id=departed.session_id, await_dispatch=True,
                                    correlation_id=CORR1).result(timeout=20)
    assert (await asyncio.to_thread(pinned_inject)).accepted
    fresh = await runner.async_session_store.reset_session(departed.session_key)
    hold.release()
    a = authority.logical_owner(departed.session_id)
    await async_wait_until(lambda: [row["outcome"] for row in _rows(authority, a)] == ["cancelled"],
                           timeout=15, what="the pinned note's refusal")
    assert await asyncio.to_thread(store.restore_route, departed, expected_session_id=fresh.session_id)
    again = await asyncio.to_thread(pinned_inject)
    assert not again.accepted and again.reason != "adopted"
    await _quiesce(authority)
    assert turns == []
