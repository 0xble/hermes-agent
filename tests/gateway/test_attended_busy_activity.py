"""Preserve human receipt time and identity across busy admission, spooling and replay."""
import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import run as gateway_run
from gateway.reply_latency import is_genuine_user_message, record_received, stamp_received
from gateway.config import GatewayConfig
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import Platform, SessionSource, SessionStore


CONFIG = {"model": {
    "default": "default", "provider": "nous", "idle_revert_minutes": 15,
    "attended": {"model": "opus", "provider": "anthropic", "reasoning_effort": "high"},
}}


@pytest.fixture
def busy_activity(monkeypatch):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    runner._draining = False
    runner._busy_text_mode = "interrupt"
    runner._background_tasks = set()
    adapter = SimpleNamespace(_pending_messages={})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._delivery_adapter_for = lambda _source: adapter
    event = MessageEvent(text="please also check this", source=SessionSource(
        platform=Platform.TELEGRAM, chat_id="123", user_id="owner",
    ))
    key = runner._session_key_for_source(event.source)
    state = runner._session_state(key)
    state.turn.agent = Mock()
    state.turn.started_ts = 0
    state.turn.busy_ack_ts = 0
    runner.session_store = SimpleNamespace()
    runner._async_session_store = SimpleNamespace(
        _store=runner.session_store,
        lookup_by_session_key=AsyncMock(return_value=SimpleNamespace(
            session_key=key, created_at="created", updated_at="updated",
        )),
    )
    runner._is_user_authorized_for_source = lambda _source: True
    # The production helper accepts an optional charge for bot-loop accounting; keep the fixture
    # compatible with both the human one-argument path and the charged bot path.
    runner._admit_bot_message_for_source = lambda source, *, charge=None: True
    runner._route_plaintext_approval_while_busy = AsyncMock(return_value=False)
    runner._session_has_compression_in_flight = AsyncMock(return_value=False)
    runner._hm_busy_slash_or_photo = AsyncMock(return_value=(False, None))
    runner._hm_is_registered_command = lambda _event: False
    runner._relay_fyi_passive_enabled = lambda _source=None: False
    runner._agent_has_active_subagents = lambda _agent: False
    runner._steer_running_agent = Mock(return_value=True)
    runner._fold_into_running_turn = Mock()
    runner._hm_busy_interrupt = AsyncMock()
    runner._queue_or_replace_pending_event = Mock(return_value=True)
    runner._enqueue_fifo = Mock(return_value=True)
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: CONFIG)
    monkeypatch.setenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", "false")
    return runner, event, key, state


async def _receive(fixture, path, mode, monkeypatch):
    runner, event, key, state = fixture
    runner._busy_input_mode = mode
    if path == "adapter_text_queue":
        runner._busy_text_mode = "queue"
    if path == "grace":
        state.turn.started_ts = time.time()
    if path.startswith("adapter"):
        result = await runner._handle_active_session_busy_message(event, key)
        if path == "adapter_text_queue":
            if event.internal and event.allow_gateway_control:
                assert result is True
                runner._queue_or_replace_pending_event.assert_called_once_with(key, event)
                assert getattr(event, "_gateway_accepted", False) is True
                runner._steer_running_agent.assert_not_called()
                runner._hm_busy_interrupt.assert_not_awaited()
            else:
                assert result is False
                runner._queue_or_replace_pending_event.assert_not_called()
    elif path == "command":
        record_received(event)  # the mocked admission path normally records this receipt
        runner._hm_admit_event = AsyncMock(return_value=(event, event.source, event.internal))
        runner._quick_command_alias_text = lambda _event: None
        runner._hm_estop_gate = lambda *_args: None
        runner._hm_pending_reply_intercepts = AsyncMock(return_value=None)
        runner._hm_dispatch_idle_commands = AsyncMock(return_value=(True, "status"))
        runner._hm_evict_idle_stale_agent = Mock()
        runner._is_session_running = Mock(return_value=False)
        assert await runner._handle_admitted_message(event) == "status"
    else:
        await runner._hm_handle_running_session_message(event, event.source, key)


BUSY_PATHS = [(path, mode) for path in ("adapter", "runner") for mode in ("queue", "steer", "interrupt")]
BUSY_PATHS += [("grace", "interrupt"), ("adapter_text_queue", "queue"),
               ("command", "queue")]


@pytest.mark.asyncio
@pytest.mark.parametrize("path,mode", BUSY_PATHS)
@pytest.mark.parametrize("kind", ["human", "relay", "goal", "process", "bot"])
async def test_only_human_receipts_are_stamped_without_blocking(busy_activity, monkeypatch, path, mode, kind):
    runner, event, key, state = busy_activity
    if path == "command":
        event.text = "/status"
    match kind:
        case "relay":
            event.text = "[relay from=hermes:default/other]\nFYI"
            event.metadata = {"notification_origin": "relay_delivery"}
        case "goal":
            event.internal = True
        case "process":
            event.metadata = {"kind": "process_notification"}
        case "bot":
            event.source.is_bot = True
    before = time.time()
    await _receive(busy_activity, path, mode, monkeypatch)
    received = time.time()
    stamp = getattr(event, "_attended_activity_received_at", None)
    if kind != "human":
        assert stamp is None
        return
    assert before <= stamp <= received
    assert stamp_received(event) == stamp
    if path == "grace":
        runner._hm_busy_interrupt.assert_not_awaited()


def test_turn_marker_preserves_updated_instant_during_dst_fallback(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo

    from gateway import session_lifecycle

    instant = datetime(2026, 11, 1, 1, 20, fold=1, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="dst-turn", user_id="owner")
    stores = []
    try:
        with monkeypatch.context() as local:
            local.setenv("TZ", "America/Los_Angeles")
            time.tzset()
            touched = datetime.fromtimestamp(instant)
            local.setattr(session_lifecycle, "_now", lambda: touched)
            writer = SessionStore(tmp_path / "sessions", GatewayConfig())
            stores.append(writer)
            key = writer.get_or_create_session(source).session_key
            token = writer.mark_turn_active(key)
            assert token
            reader = SessionStore(tmp_path / "sessions", GatewayConfig())
            stores.append(reader)
            entry = reader.lookup_by_session_key(key)
            assert entry is not None and entry.active_turn_token == token
            assert entry.updated_at.timestamp() == instant
            assert entry.updated_at.fold == 1
    finally:
        time.tzset()
        for store in stores:
            store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["idle", "busy", "startup", "reconnect", "compression", "orphan"])
async def test_drain_arrival_records_receipt_before_spool_and_preserves_it_on_replay(
    tmp_path, monkeypatch, path,
):
    from gateway.run_pending_recovery import _claim_recovered_followup
    from gateway.session import AsyncSessionStore
    from gateway.shutdown_flush import recover_pending_spool
    from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: CONFIG)
    runner, adapter = make_restart_runner()
    source = make_restart_source()
    key = runner._session_key_for_source(source)
    store = SessionStore(tmp_path / "sessions", runner.config)
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    entry = store.get_or_create_session(source)
    runner._draining = path in {"idle", "busy"}
    runner._is_user_authorized_for_source = lambda _source: True
    # The production helper accepts an optional charge for bot-loop accounting; keep the fixture
    # compatible with both the human one-argument path and the charged bot path.
    runner._admit_bot_message_for_source = lambda source, *, charge=None: True
    runner._scale_to_zero_note_real_inbound = lambda: None
    runner._hm_pre_gateway_dispatch_hook = AsyncMock(side_effect=lambda event, _source: event)
    original = MessageEvent(text="human drain arrival", source=source, user_id=source.user_id)
    queued = []
    try:
        before = time.time()
        if path == "idle":
            assert not runner._is_session_running(key)
            assert await runner._handle_admitted_message(original) is None
        elif path == "busy":
            runner._session_state(key).turn.agent = Mock()
            assert await runner._handle_active_session_busy_message(original, key) is True
        elif path in {"startup", "reconnect"}:
            runner._startup_restore_in_progress = path == "startup"
            runner._reconnect_restore_keys = {key: 1} if path == "reconnect" else {}
            assert await runner._hm_admit_event(original) is None
            assert runner._startup_restore_queue == [original]
        else:
            assert await runner._hm_admit_event(original) == (original, source, False)
            if path == "compression":
                runner._session_has_compression_in_flight = AsyncMock(return_value=True)
                runner._start_compression_deferred_drain = Mock()
                assert await runner._defer_compression_locked_event(key, original)
            else:
                older = MessageEvent(text="older queued input", source=source)
                runner._rescue_orphaned_overflow = lambda *_args: older
                assert runner._hm_rescue_orphaned_fifo(original, source, False, key)[0] is older
        received = time.time()
        receipt = getattr(original, "_attended_activity_received_at", None)
        assert receipt is not None and before <= receipt <= received
        assert adapter.sent == []
        if path in {"startup", "reconnect"}:
            assert runner._persist_shutdown_pending_messages() == 1
            assert runner._startup_restore_queue == []
        else:
            assert adapter._pending_messages[key] is original
            assert runner._persist_shutdown_pending_messages() == 1
        spool, = (tmp_path / "pending_messages").glob("*.json")
        payload = json.loads(spool.read_text())
        assert payload["data"]["_attended_activity_received_at"] == receipt
        if path in {"startup", "reconnect"}:
            assert payload["reason"] == "restore_shutdown"

        def claim(recovered_key, session_id, data, spool):
            return _claim_recovered_followup(
                runner, recovered_key, session_id, data, spool, source, source.user_id, queued,
            )

        count, held = recover_pending_spool(
            persistence=store,
            session_resolver=lambda _key, **_kwargs: (entry.session_id, store),
            deferred_followup=claim,
        )
        assert count == 1 and not held
        replay, = queued
        assert is_genuine_user_message(replay)
        assert replay._attended_activity_received_at == receipt
        monkeypatch.setattr("gateway.run_inbound.time.time", lambda: receipt + 600)
        assert stamp_received(replay) == receipt
    finally:
        await asyncio.gather(*list(runner._background_tasks), return_exceptions=True)
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["startup", "reconnect", "compression", "orphan"])
@pytest.mark.parametrize("sender", ["unauthorized", "rejected-bot", "admitted-bot", "human"])
async def test_admission_buffers_only_publish_authorized_human_receipts(
    tmp_path, monkeypatch, path, sender,
):
    from gateway.session import AsyncSessionStore
    from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_load_gateway_config", lambda: CONFIG)
    runner, adapter = make_restart_runner()
    owner = make_restart_source(chat_type="group", thread_id="topic")
    key = runner._session_key_for_source(owner)
    store = SessionStore(tmp_path / "sessions", runner.config)
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    store.get_or_create_session(owner)
    previous = time.time() - 600
    source = make_restart_source(chat_type="group", thread_id="topic")
    source.user_id = "stranger" if sender == "unauthorized" else owner.user_id
    source.is_bot = sender in {"rejected-bot", "admitted-bot"}
    assert runner._session_key_for_source(source) == key
    runner._is_user_authorized_for_source = Mock(side_effect=lambda source: source.user_id == owner.user_id)
    runner._admit_bot_message_for_source = Mock(return_value=sender != "rejected-bot")
    runner._scale_to_zero_note_real_inbound = lambda: None
    runner._hm_pre_gateway_dispatch_hook = AsyncMock(side_effect=lambda event, _source: event)
    runner._normalize_source_for_session_key = lambda source: source
    runner._intake_adapter_for = lambda _source: adapter
    runner._startup_restore_in_progress = path == "startup"
    runner._reconnect_restore_keys = {key: 1} if path == "reconnect" else {}
    event = MessageEvent(text="shared-topic input", source=source, user_id=source.user_id)

    async def handle(replayed):
        await runner._handle_admitted_message(replayed)
        replayed._gateway_accepted = adapter._pending_messages.get(key) is replayed

    adapter.handle_message = AsyncMock(side_effect=handle)
    try:
        admitted = await runner._hm_admit_event(event)
        receipt = getattr(event, "_attended_activity_received_at", None)
        if path in {"startup", "reconnect"}:
            assert admitted is None
            assert runner._startup_restore_queue == [event]
        elif admitted is not None:
            if path == "compression":
                runner._session_has_compression_in_flight = AsyncMock(return_value=True)
                runner._start_compression_deferred_drain = Mock()
                assert await runner._defer_compression_locked_event(key, event)
            else:
                older = MessageEvent(text="older input", source=owner)
                runner._rescue_orphaned_overflow = lambda *_args: older
                assert runner._hm_rescue_orphaned_fifo(event, source, False, key)[0] is older
        await asyncio.gather(*list(runner._background_tasks))
        monkeypatch.setattr("gateway.run_inbound.time.time", lambda: previous + 1200)
        runner._draining = True
        runner._startup_restore_in_progress = False
        runner._reconnect_restore_keys = {}
        if path in {"startup", "reconnect"}:
            assert await runner._drain_startup_restore_queue() == (sender in {"human", "admitted-bot"})
            adapter.handle_message.assert_awaited_once_with(event)
            assert runner._startup_restore_queue == []
        elif admitted is not None:
            await runner._handle_admitted_message(event)
        await asyncio.gather(*list(runner._background_tasks))
        if sender == "human":
            assert receipt is not None
            assert event._attended_activity_received_at == receipt
            assert event._reply_latency_receipt_id
        else:
            assert getattr(event, "_reply_latency_receipt_id", None) is None
        if sender == "unauthorized":
            runner._admit_bot_message_for_source.assert_not_called()
        assert adapter.sent == []
    finally:
        await asyncio.gather(*list(runner._background_tasks), return_exceptions=True)
        scheduler = getattr(runner, "_replay_scheduler", None)
        if scheduler is not None:
            await scheduler.close()
        store.close_all_db_handles()


@pytest.mark.parametrize("receipt", [None, True, False, "123", {}, [], float("nan"), float("inf"), -float("inf"), 123, 123.5])
def test_recovered_receipt_requires_a_finite_number(receipt):
    from gateway.run_pending_recovery import _claim_recovered_followup
    from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

    runner, _adapter = make_restart_runner()
    source = make_restart_source()
    queued = []
    data = {"text": "human input", "_attended_activity_received_at": receipt}
    assert _claim_recovered_followup(runner, "key", "session", data, None, source, source.user_id, queued)
    replay, = queued
    valid = type(receipt) in (int, float) and receipt in (123, 123.5)
    assert getattr(replay, "_attended_activity_received_at", None) == (receipt if valid else None)
    assert is_genuine_user_message(replay) is valid


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["shutdown_follow_up", "drain_deferred", "turn_lease_wait"])
@pytest.mark.parametrize("recorded_receipt", [True, False], ids=["original-receipt", "legacy-spool"])
async def test_replayed_followup_never_counts_as_new_activity(
    busy_activity, tmp_path, monkeypatch, reason, recorded_receipt,
):
    from gateway.run_pending_recovery import _claim_recovered_followup
    from gateway.session import AsyncSessionStore
    from gateway.shutdown_flush import flush_pending_to_file, recover_pending_spool

    runner, original, key, state = busy_activity
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions", runner.config)
    receipt = datetime.fromtimestamp(time.time() - 600).timestamp()
    original._attended_activity_received_at = receipt
    original._drain_deferred = reason == "drain_deferred"
    entry = store.get_or_create_session(original.source)
    assert entry.session_key == key
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    queued = []
    try:
        if reason == "turn_lease_wait":
            from gateway.run_turn_lease_wait import preserve_lease_wait
            preserve_lease_wait(runner, key, entry.session_id, original)
        else:
            assert flush_pending_to_file({key: original}, reason=reason) == 1
        path, = (tmp_path / "pending_messages").glob("*.json")
        if not recorded_receipt:
            payload = json.loads(path.read_text())
            payload["data"].pop("_attended_activity_received_at", None)
            # Ordering/flush time is not proof of a human arrival.
            payload["ts"] = time.time()
            path.write_text(json.dumps(payload))

        def claim(recovered_key, session_id, data, spool):
            return _claim_recovered_followup(
                runner, recovered_key, session_id, data, spool,
                original.source, original.source.user_id, queued,
            )

        count, held = recover_pending_spool(
            persistence=store,
            session_resolver=lambda _key, **_kwargs: (entry.session_id, store),
            deferred_followup=claim,
        )
        assert count == 1 and not held
        replay = queued.pop()
        assert stamp_received(replay) == (receipt if recorded_receipt else None)
    finally:
        store.close_all_db_handles()


def test_relay_and_internal_events_are_not_human_receipts():
    assert is_genuine_user_message(SimpleNamespace(text="hello", internal=False, metadata={}))
    assert not is_genuine_user_message(SimpleNamespace(text="hello\n[relay from=a receipt=b]", internal=False, metadata={}))
    assert not is_genuine_user_message(SimpleNamespace(text="[CRON job]", internal=False, metadata={}))
    assert not is_genuine_user_message(SimpleNamespace(text="wake", internal=True, metadata={}))
    assert not is_genuine_user_message(SimpleNamespace(text="edit", internal=False, metadata={"edited": True}))
