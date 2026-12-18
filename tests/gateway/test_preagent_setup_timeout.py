"""Pre-agent setup bound and PENDING busy-ack (#138358 complementary).

A turn wedged in session-resolve / turn-prepare / agent:start hooks never reaches
the inactivity watchdog. Follow-ups against a PENDING sentinel were queued with
no user-visible notice.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner, _AGENT_PENDING_SENTINEL
from gateway.session import SessionSource
from gateway.session_state import SessionState, TurnState


KEY = "agent:main:telegram:dm:138358-preagent"


def _source() -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="138358",
        chat_type="dm",
        user_id="user-138358",
        user_name="reporter",
    )


def _event(text: str = "hello after cron") -> MessageEvent:
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=_source(), message_id="m1")


def _bare_runner() -> GatewayRunner:
    runner = object.__new__(GatewayRunner)
    runner.hooks = SimpleNamespace(emit=AsyncMock())
    return runner


@pytest.mark.asyncio
async def test_hung_preagent_resolve_is_cancelled_and_notified(monkeypatch, caplog):
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()  # an await nothing ever completes
        raise AssertionError("hung resolve should have been cancelled")

    runner._hmwa_resolve_session = _hang

    with caplog.at_level("ERROR", logger="gateway.run"):
        started = time.monotonic()
        result = await GatewayRunner._handle_message_with_agent(
            runner, _event(), _source(), KEY, 1,
        )
        elapsed = time.monotonic() - started

    assert elapsed < 2.0
    assert "Turn setup stalled" in result
    assert "Please resend" in result
    assert "Pre-agent setup timed out" in caplog.text
    assert KEY in caplog.text
    runner.hooks.emit.assert_not_awaited()


@pytest.mark.asyncio
async def test_preagent_timeout_zero_does_not_bound_setup(monkeypatch):
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0")
    runner = _bare_runner()
    seen = asyncio.Event()

    async def _quick(*_args, **_kwargs):
        seen.set()

    runner._hmwa_resolve_session = _quick
    result = await GatewayRunner._handle_message_with_agent(
        runner, _event(), _source(), KEY, 1,
    )
    assert seen.is_set()
    assert result is None


@pytest.mark.asyncio
async def test_pending_followup_acks_after_stall_timeout(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_STALL_TIMEOUT", "60")
    monkeypatch.setenv("HERMES_GATEWAY_BUSY_ACK_ENABLED", "true")
    runner = _bare_runner()
    runner._draining = False
    runner._hm_busy_slash_or_photo = AsyncMock(return_value=(False, None))
    runner._effective_busy_input_mode = lambda _source: "interrupt"
    runner._hm_busy_telegram_grace_queue = lambda *_args, **_kwargs: False
    runner._hm_merge_pending_for_source = lambda *_args, **_kwargs: None
    runner._peek_session_state = lambda session_key: SessionState(
        turn=TurnState(
            agent=_AGENT_PENDING_SENTINEL,
            started_ts=time.time() - 400,
            busy_ack_ts=0.0,
        ),
    )
    runner._session_state = runner._peek_session_state

    result = await GatewayRunner._hm_handle_running_session_message(
        runner, _event("later"), _source(), KEY,
    )
    assert "Still starting this turn" in result
    assert "6 min" in result
    assert "queued" in result.lower()
    # /stop discards the queued follow-ups too (_hm_stop_owner_turn): the ack must say so, like
    # the running-turn ack's "use /stop to cancel everything".
    assert "/stop to cancel it and everything queued" in result


@pytest.mark.asyncio
async def test_fresh_pending_followup_stays_silent(monkeypatch):
    monkeypatch.setenv("HERMES_SESSION_STALL_TIMEOUT", "300")
    runner = _bare_runner()
    runner._draining = False
    runner._hm_busy_slash_or_photo = AsyncMock(return_value=(False, None))
    runner._effective_busy_input_mode = lambda _source: "interrupt"
    runner._hm_busy_telegram_grace_queue = lambda *_args, **_kwargs: False
    merged = []
    runner._hm_merge_pending_for_source = lambda *_args, **_kwargs: merged.append(True)
    runner._peek_session_state = lambda session_key: SessionState(
        turn=TurnState(
            agent=_AGENT_PENDING_SENTINEL,
            started_ts=time.time() - 5,
            busy_ack_ts=0.0,
        ),
    )
    runner._session_state = runner._peek_session_state

    result = await GatewayRunner._hm_handle_running_session_message(
        runner, _event("later"), _source(), KEY,
    )
    assert result is None
    assert merged == [True]


@pytest.mark.asyncio
async def test_setup_timeout_sends_no_notice_to_a_bot_peer(monkeypatch):
    """A known bot would read the notice as a new request and restart the exchange."""
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    runner._hmwa_resolve_session = _hang
    bot = SessionSource(platform=Platform.TELEGRAM, chat_id="138358", chat_type="dm",
                        user_id="bot-1", user_name="peer", is_bot=True)
    result = await GatewayRunner._handle_message_with_agent(runner, _event(), bot, KEY, 1)
    assert result is None


# Setup-timeout resend notice by turn origin (#8069): two automated turns in one Telegram topic, a
# session-relay note (admission 282798) and a loop tick (283165), each told the owner to resend a
# message he never sent. Only a turn carrying a person's input can be resent.

_RELAY_FOOTER = "[relay from=hermes:default/20261020_123507_b40fbf0d receipt=r-1 task=t-1]"


def _relay_note() -> MessageEvent:
    """A session-relay note as its admission restores it (``restore_native`` automation branch)."""
    return MessageEvent(
        text=f"[inter-session note id=r-1 from hermes:default/x]\nstatus\n{_RELAY_FOOTER}",
        message_type=MessageType.TEXT, source=_source(), internal=True, allow_gateway_control=False,
        message_id='["plugin","session-relay","k","r-1"]',
        metadata={"gateway_session_id": "s-1"},
    )


def _loop_tick() -> MessageEvent:
    """A loop wake as its admission restores it (synthetic descriptor with the wake stamps)."""
    return MessageEvent(
        text="check the queue", message_type=MessageType.TEXT, source=_source(), internal=True,
        allow_gateway_control=False, reply_expected=False, message_id='["loop-tick","k","t-1"]',
        metadata={"loop_wakeup": True, "hermes_loop_wakeup": True, "loop_wakeup_tick": 264},
    )


async def _timed_out_setup(monkeypatch, event: MessageEvent, source: SessionSource = None):
    from gateway.session_results import execution_result
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    runner._hmwa_resolve_session = _hang
    captured: dict = {}
    token = execution_result.set(captured)
    try:
        reply = await GatewayRunner._handle_message_with_agent(runner, event, source or _source(), KEY, 1)
    finally:
        execution_result.reset(token)
    return reply, captured


@pytest.mark.asyncio
@pytest.mark.parametrize("make_event", [_relay_note, _loop_tick], ids=["relay_note", "loop_tick"])
async def test_setup_timeout_of_an_automated_turn_asks_nobody_to_resend(monkeypatch, caplog, make_event):
    with caplog.at_level("ERROR", logger="gateway.run"):
        reply, captured = await _timed_out_setup(monkeypatch, make_event())
    assert reply is None
    # Still a visible failure for its owner: the error log and a failed admission result.
    assert "Pre-agent setup timed out" in caplog.text
    assert captured["result"]["failed"] is True and captured["result"]["completed"] is False


@pytest.mark.asyncio
async def test_setup_timeout_of_a_person_message_still_asks_them_to_resend(monkeypatch):
    reply, captured = await _timed_out_setup(monkeypatch, _event())
    assert "Please resend" in reply
    assert captured["result"]["failed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("make_head", [_relay_note, _loop_tick], ids=["relay_note", "loop_tick"])
async def test_setup_timeout_of_an_automated_turn_carrying_a_person_message_asks_to_resend(monkeypatch, make_head):
    """A person's follow-up merged into the wake's pending slot is lost with it."""
    head = make_head()
    head._hermes_absorbed_events = [_event("are you there?")]
    reply, _ = await _timed_out_setup(monkeypatch, head)
    assert "Please resend" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [True, False], ids=["crash", "drain"])
@pytest.mark.parametrize("kind", ["relay", "mixed", "literal"])
async def test_restart_preserves_resend_authorship_separately_from_progress(tmp_path, monkeypatch, crash, kind):
    from gateway.config import GatewayConfig
    from gateway.session import SessionEntry, SessionStore

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    runner = _bare_runner()
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    runner.session_store = store
    runner._reply_is_private = lambda event: False
    entry = store.get_or_create_session(_source())
    key = entry.session_key
    event = _event(f"{_RELAY_FOOTER}\nstatus")
    if kind == "mixed":
        event = _loop_tick()
        event.remember_merged_authorship(_event())
    elif kind == "literal":
        event = _event("/help with prod instead")
        event.allow_gateway_control = False
    try:
        assert await runner._mark_durable_active_turn(event, key)
        if crash:
            assert store.recover_interrupted_turns() == 1
        else:
            runner._restart_requested = True
            runner._restart_resume_skipped = lambda session_key: False
            runner._running_agents = {key: object()}
            runner._session_state(key).turn.event = event
            assert await runner._mark_running_sessions_resume_pending("drain") == [key]
        saved = SessionEntry.from_dict(entry.to_dict())
        assert saved.resume_pending
        resumed = runner._build_startup_resume_event(
            _source(), saved.resume_turn_id, human=saved.resume_human, person_input=saved.resume_person_input,
        )
        assert runner._quiet_turn_progress(resumed) is (kind != "relay")
        reply, _ = await _timed_out_setup(monkeypatch, resumed)
        assert ("Please resend" in (reply or "")) is (kind != "relay")
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_setup_timeout_of_a_resumed_person_turn_asks_to_resend(monkeypatch):
    """The restart auto-resume of a person's interrupted turn is internal but still theirs."""
    resumed = MessageEvent(text="", message_type=MessageType.TEXT, source=_source(), internal=True)
    resumed._resume_human = True
    reply, _ = await _timed_out_setup(monkeypatch, resumed)
    assert "Please resend" in reply


@pytest.mark.asyncio
async def test_setup_timeout_of_a_header_first_relay_on_the_owner_account_asks_nobody(monkeypatch):
    """A relay sent through the owner's own account with its header first (the idle /queue and
    /steer payload shape) is a relay note, not the owner's message."""
    note = _event(f"{_RELAY_FOOTER}\nstatus update for the topic")
    reply, captured = await _timed_out_setup(monkeypatch, note)
    assert reply is None
    assert captured["result"]["failed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["debounce", "pending"])
@pytest.mark.parametrize("first,second,human", [
    (f"{_RELAY_FOOTER}\nupdate", "check this", True),
    ("check this", f"update\n{_RELAY_FOOTER}", True),
    (f"{_RELAY_FOOTER}\nupdate", f"{_RELAY_FOOTER}\nnext", False),
])
async def test_merged_timeout_preserves_authorship(monkeypatch, mode, first, second, human):
    from gateway.platforms.base import BasePlatformAdapter, merge_pending_message_event
    from copy import copy
    from gateway.session_envelope import _adapter_event, _native_payload, restore_native

    head, tail = _event(first), _event(second)
    tail.message_id = "m2"
    if mode == "debounce":
        eligible = BasePlatformAdapter._can_merge_text_debounce_events(None, head, tail)
        assert eligible == (not second.endswith(_RELAY_FOOTER))
        head.absorb_debounced_text(tail)
    else:
        merge_pending_message_event({KEY: head}, KEY, tail, merge_text=True)
    runner = _bare_runner()
    runner.session_store = SimpleNamespace(_generate_session_key=lambda source: KEY)
    encoded = dict(head.source.to_dict(), is_bot=False)
    frozen = _adapter_event(head, source=copy(head.source))
    restored = restore_native(_native_payload(runner, frozen, None, encoded_source=encoded))
    for event in (head, restored):
        reply, _ = await _timed_out_setup(monkeypatch, event)
        assert ("Please resend" in (reply or "")) is human


def _connector_source() -> SessionSource:
    return SessionSource(platform=Platform.SLACK, chat_id="C1", chat_type="channel", user_id="U1",
                         user_name="person", delivered_via_upstream_relay=True)


@pytest.mark.asyncio
async def test_setup_timeout_of_a_person_message_over_the_upstream_connector_asks_to_resend(monkeypatch):
    """The upstream connector carries a person's ordinary Slack or Discord message too."""
    src = _connector_source()
    event = MessageEvent(text="can you check the deploy?", message_type=MessageType.TEXT, source=src,
                         message_id="m2")
    reply, _ = await _timed_out_setup(monkeypatch, event, src)
    assert "Please resend" in reply


@pytest.mark.asyncio
async def test_setup_timeout_of_a_relay_note_over_the_upstream_connector_asks_nobody(monkeypatch):
    src = _connector_source()
    event = MessageEvent(text=f"status\n{_RELAY_FOOTER}", message_type=MessageType.TEXT, source=src,
                         message_id="m3")
    reply, _ = await _timed_out_setup(monkeypatch, event, src)
    assert reply is None


@pytest.mark.asyncio
async def test_setup_timeout_of_a_loop_tick_a_person_steered_during_setup_asks_to_resend(tmp_path, monkeypatch):
    """A person's session.steer accepted while the claimed loop tick was still in setup is latched
    for an agent the turn never adopts and discarded at settlement, so it is lost with the turn."""
    from gateway import session_finite
    from gateway.session_busy_controls import correct
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit

    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()
    monkeypatch.setattr(runner, "session_authority", authority, raising=False)  # active_authority's legacy slot

    async def _hang(*_args, **_kwargs):
        await asyncio.Event().wait()

    runner._hmwa_resolve_session = _hang
    replies = {}

    async def execute(authority, ref, row):
        generation = authority._handle(REF).execution_generation
        if row["request_id"] == "steered":
            steered = await correct(SimpleNamespace(authority=authority, actor=ACTOR), REF,
                                    {"session_id": "s", "text": "actually stop and check prod",
                                     "execution_generation": generation}, verb="steer")
            assert steered["status"] == "queued"
        tick = _loop_tick()
        tick._outbox_admission_id = f"admission:{row['admission_id']}:{generation}"
        if row["request_id"] == "steered":
            displaced = _loop_tick()
            displaced._outbox_admission_id = f"admission:previous:{generation - 1}"
            replies["displaced"] = await GatewayRunner._handle_message_with_agent(
                runner, displaced, displaced.source, "route", 1)
        replies[row["request_id"]] = await GatewayRunner._handle_message_with_agent(
            runner, tick, tick.source, "route", 1)
        return "done"
    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)

    with db:
        for request_id in ("steered", "unsteered"):
            await _submit(authority, request_id)
            await asyncio.wait_for(authority.sessions["s"].task, 5)
    assert "Please resend" in replies["steered"]
    assert replies["displaced"] is None
    assert replies["unsteered"] is None, "the latch belonged to the earlier generation only"


def _native_round_trip(tmp_path, monkeypatch, follower):
    """A loop tick with *follower* merged into its pending slot, through the native codec the durable
    FIFO restores it with: the absorbed inputs survive only as their projections."""
    from gateway.platforms.base import merge_pending_message_event
    from gateway.session_envelope import restore_native, snapshot_native
    from tests.gateway.test_unknown_automation_settles import _runner
    from tests.gateway.test_unknown_synthetic_settles import _codec, _producer

    store, runner = _runner(tmp_path, monkeypatch, [])
    _codec(runner)
    try:
        pending = {"route": _producer("loop_wakeup")}
        merge_pending_message_event(pending, "route", follower, merge_text=True)
        return restore_native(snapshot_native(runner, pending["route"]), runner)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("stamped", [False, True], ids=["unstamped_person", "stamped_person"])
async def test_setup_timeout_of_a_restored_loop_tick_carrying_a_person_message_asks_to_resend(
        tmp_path, monkeypatch, stamped):
    from gateway.reply_latency import stamp_received
    from tests.gateway.test_unknown_synthetic_settles import _human
    person = _human()
    if stamped:
        assert stamp_received(person) is not None
    restored = _native_round_trip(tmp_path, monkeypatch, person)
    assert not getattr(restored, "_hermes_absorbed_events", None), "the codec keeps projections only"
    reply, _ = await _timed_out_setup(monkeypatch, restored, restored.source)
    assert "Please resend" in reply


@pytest.mark.asyncio
async def test_setup_timeout_of_a_restored_all_automation_merge_asks_nobody(tmp_path, monkeypatch):
    from tests.gateway.test_unknown_synthetic_settles import _producer
    restored = _native_round_trip(tmp_path, monkeypatch, _producer("goal"))
    reply, captured = await _timed_out_setup(monkeypatch, restored, restored.source)
    assert reply is None
    assert captured["result"]["failed"] is True


@pytest.mark.asyncio
async def test_setup_timeout_of_a_leftover_steer_replayed_as_its_own_turn_asks_to_resend(monkeypatch):
    """A person's literal leftover steer (``_carry_over_event``) parked for the next dispatch: the
    claim it was latched for is gone, so only the event itself says a person wrote it."""
    runner = _bare_runner()
    runner._pinned_channel_inputs = lambda key, prompt, source, internal: (None, source)
    runner._session_state = lambda key: SimpleNamespace(turn=SimpleNamespace(running_event=lambda: None))
    steer = GatewayRunner._carry_over_event(runner, KEY, _source(), "/help with prod instead")
    assert steer.allow_gateway_control is False
    reply, _ = await _timed_out_setup(monkeypatch, steer)
    assert "Please resend" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize("text,owed", [
    (f"{_RELAY_FOOTER}\nstatus update for the topic", False),
    ("can you check the deploy?", True),
], ids=["header_first_relay", "person"])
async def test_setup_timeout_after_skill_enrichment_keeps_the_ingress_verdict(monkeypatch, text, owed):
    """A new session's auto-loaded skill is prepended to ``event.text`` before the lease wait, which
    moves a header-first relay's header off the first line."""
    from gateway.session_results import execution_result
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "0.05")
    runner = _bare_runner()
    event = _event(text)

    async def _enrich_then_hang(event_arg, *_args, **_kwargs):
        event_arg.text = "[IMPORTANT: The \"x\" skill is auto-loaded.]\n\nskill body\n\n" + event_arg.text
        await asyncio.Event().wait()

    runner._hmwa_resolve_session = _enrich_then_hang
    token = execution_result.set({})
    try:
        reply = await GatewayRunner._handle_message_with_agent(runner, event, _source(), KEY, 1)
    finally:
        execution_result.reset(token)
    assert ("Please resend" in (reply or "")) is owed


def _merged_round_trip(head: MessageEvent, tail: MessageEvent, mode: str) -> MessageEvent:
    """*tail* merged into *head* by a queue-mode debounce or a pending slot, then frozen, admitted
    and restored through the native codec the durable FIFO uses."""
    from copy import copy
    from gateway.platforms.base import merge_pending_message_event
    from gateway.session_envelope import _adapter_event, _native_payload, restore_native

    if mode == "debounce":
        from tests.gateway.test_text_batch_flush_invariants import _Adapter
        assert _Adapter()._can_merge_text_debounce_events(head, tail)
        head.absorb_debounced_text(tail)
    else:
        merge_pending_message_event({KEY: head}, KEY, tail, merge_text=True)
    runner = _bare_runner()
    runner.session_store = SimpleNamespace(_generate_session_key=lambda source: KEY)
    encoded = dict(head.source.to_dict(), is_bot=False)
    frozen = _adapter_event(head, source=copy(head.source))
    return restore_native(_native_payload(runner, frozen, None, encoded_source=encoded))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["debounce", "pending"])
@pytest.mark.parametrize("first,second,human", [
    (f"{_RELAY_FOOTER}\nupdate", "check this", True),
    ("check this", f"{_RELAY_FOOTER}\nupdate", True),
    (f"{_RELAY_FOOTER}\nupdate", f"{_RELAY_FOOTER}\nnext", False),
], ids=["relay_then_person", "person_then_relay", "relay_then_relay"])
async def test_merged_timeout_preserves_authorship(monkeypatch, mode, first, second, human):
    """Joining text moves a header-first relay's header off an edge (or a person's text off the
    last line), and the codec projects an unstamped follower to no producer descriptor whether a
    person or a relay wrote it: the merge's own verdict decides, live and after restore."""
    head, tail = _event(first), _event(second)
    tail.message_id = "m2"
    if mode == "pending" and first == "check this":
        # A footer-last relay can join a pending slot but is ineligible for debounce.
        tail.text = f"update\n{_RELAY_FOOTER}"
    restored = _merged_round_trip(head, tail, mode)
    for event in (head, restored):
        reply, _ = await _timed_out_setup(monkeypatch, event)
        assert ("Please resend" in (reply or "")) is human


@pytest.mark.asyncio
@pytest.mark.parametrize("human", [True, False])
async def test_adapter_batch_timeout_follows_original_authors(monkeypatch, human):
    from tests.gateway.test_text_batch_flush_invariants import _Adapter

    adapter = _Adapter()
    adapter.release.set()
    adapter._enqueue_text_event(_event(f"{_RELAY_FOOTER}\nstatus" if human else f"status\n{_RELAY_FOOTER}"))
    adapter._enqueue_text_event(_event("check this" if human else f"{_RELAY_FOOTER}\nnext"))
    await asyncio.gather(*adapter._pending_text_batch_tasks.values())
    batch, = adapter.dispatched
    reply, _ = await _timed_out_setup(monkeypatch, batch)
    assert ("Please resend" in (reply or "")) is human


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["rewrite", "shutdown"])
async def test_mixed_timeout_keeps_person_across_event_rebuild(monkeypatch, path):
    from dataclasses import replace
    from gateway.platforms.base import merge_pending_message_event
    from gateway.run_pending_recovery import _recovered_followup_event
    from gateway.shutdown_flush import _serialise_value

    if path == "rewrite":
        event = _event(f"{_RELAY_FOOTER}\nstatus")
        event.absorb_debounced_text(_event("check this"))
        rebuilt = replace(event, text=event.text + "\ncontext")
    else:
        event = _loop_tick()
        merge_pending_message_event({KEY: event}, KEY, _event("check this"), merge_text=True)
        rebuilt = _recovered_followup_event(_serialise_value(event), event.source, event.source.user_id)
    reply, _ = await _timed_out_setup(monkeypatch, rebuilt)
    assert "Please resend" in (reply or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("trail", ["omitted", "unknown"])
async def test_setup_timeout_of_a_legacy_automation_row_without_a_trail(tmp_path, monkeypatch, trail):
    """A producer's automation row never absorbs a native merge, so an older build's row that
    omitted the empty trail is nobody's (``is_unattended``); a native row's absent trail stays
    unknown and may hold a person."""
    from gateway.session_envelope import restore_native, snapshot_native
    from tests.gateway.test_unknown_automation_settles import _runner
    from tests.gateway.test_unknown_synthetic_settles import _codec, _producer

    store, runner = _runner(tmp_path, monkeypatch, [])
    _codec(runner)
    try:
        payload = snapshot_native(runner, _producer("loop_wakeup"))
    finally:
        store.close_all_db_handles()
    envelope = payload["native_text_v1"]
    envelope.pop("absorbed_synthetic", None)
    if trail == "omitted":
        envelope["automation"] = {"identity": '["loop-tick","k","t-1"]', "owner": "s"}
    restored = restore_native(payload)
    assert getattr(restored, "_native_absorbed_synthetic", "absent") is None
    reply, captured = await _timed_out_setup(monkeypatch, restored, restored.source)
    assert ("Please resend" in (reply or "")) is (trail == "unknown")
    assert captured["result"]["failed"] is True


async def _restart_then_timeout(runner, store, entry, key, monkeypatch, crash: bool):
    """Interrupt the running turn (a crash or a drain), resume it from the stored marker, and time
    out the resumed setup. Returns the resumed event and its reply."""
    from gateway.session import SessionEntry
    if crash:
        assert store.recover_interrupted_turns() == 1
    else:
        runner._restart_requested = True
        runner._restart_resume_skipped = lambda session_key: False
        runner._running_agents = {key: object()}
        assert await runner._mark_running_sessions_resume_pending("drain") == [key]
    saved = SessionEntry.from_dict(entry.to_dict())
    assert saved.resume_pending
    resumed = runner._build_startup_resume_event(
        _source(), saved.resume_turn_id, human=saved.resume_human, person_input=saved.resume_person_input,
    )
    reply, _ = await _timed_out_setup(monkeypatch, resumed)
    return resumed, reply


def _marked_store(tmp_path, monkeypatch):
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    runner = _bare_runner()
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    runner.session_store = store
    runner._reply_is_private = lambda event: False
    runner._draining = False
    entry = store.get_or_create_session(_source())
    return runner, store, entry, entry.session_key


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [True, False], ids=["crash", "drain"])
@pytest.mark.parametrize("opener_kind,follow_up_kind", [("person", "relay"), ("loop", "person")])
async def test_restart_resend_follows_the_running_in_band_follow_up(tmp_path, monkeypatch, crash, opener_kind, follow_up_kind):
    """A queued follow-up runs in-band under the opener's marker: who can resend is the follow-up's
    author, while the marker's ownership and attended progress stay the opener's."""
    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    opener = _event("deploy status?") if opener_kind == "person" else _loop_tick()
    follow_up = _event(f"{_RELAY_FOOTER}\nstatus") if follow_up_kind == "relay" else _event("are you there?")
    try:
        assert await runner._mark_durable_active_turn(opener, key)
        turn = runner._session_state(key).turn
        turn.event = opener
        token = store._entries[key].active_turn_token
        human = store._entries[key].active_turn_human
        with turn.running_follow_up(follow_up):
            assert await runner._rotate_durable_active_turn(key, False, _source(), follow_up, None)
            assert store._entries[key].active_turn_token == token
            assert store._entries[key].active_turn_human is human
            resumed, reply = await _restart_then_timeout(runner, store, entry, key, monkeypatch, crash)
        assert runner._quiet_turn_progress(resumed) is (opener_kind != "person")
        assert ("Please resend" in (reply or "")) is (follow_up_kind == "person")
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [True, False], ids=["crash", "drain"])
@pytest.mark.parametrize("steer_kind", ["person", "relay"])
async def test_restart_after_a_steer_into_an_adopted_automated_turn(tmp_path, monkeypatch, crash, steer_kind):
    """steer -> adoption -> restart -> setup timeout: a person's accepted steer makes the loop tick
    theirs to resend; a relay's /steer leaves it automation."""
    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    tick = _loop_tick()
    agent = SimpleNamespace()
    steer = _event("actually check prod") if steer_kind == "person" else _event(f"{_RELAY_FOOTER}\nnote")
    try:
        assert await runner._mark_durable_active_turn(tick, key)
        turn = runner._session_state(key).turn
        turn.event, turn.agent = tick, agent
        assert runner._fold_into_running_turn(agent, key, steer) is turn
        await asyncio.gather(*list(getattr(runner, "_background_tasks", ())))
        assert store._entries[key].active_turn_person_input is (steer_kind == "person")
        _, reply = await _restart_then_timeout(runner, store, entry, key, monkeypatch, crash)
        assert ("Please resend" in (reply or "")) is (steer_kind == "person")
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_late_steer_write_cannot_restore_a_stale_resend_verdict(tmp_path, monkeypatch):
    """A person's steer schedules its marker write in the background; an automated in-band
    follow-up then re-judges the marker. Even when the steer's write reaches the store last, the
    marker keeps the follow-up's verdict, so a restart asks nobody to resend the relay."""
    import threading

    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    tick, agent = _loop_tick(), SimpleNamespace()
    follow_up = _event(f"{_RELAY_FOOTER}\nstatus")
    automated_written = threading.Event()
    write = store.update_turn_person_input

    def steer_lands_last(session_key, token, person_input):
        if person_input:
            automated_written.wait(timeout=5)
        result = write(session_key, token, person_input)
        if not person_input:
            automated_written.set()
        return result

    store.update_turn_person_input = steer_lands_last
    try:
        assert await runner._mark_durable_active_turn(tick, key)
        turn = runner._session_state(key).turn
        turn.event, turn.agent = tick, agent
        assert runner._fold_into_running_turn(agent, key, _event("actually check prod")) is turn
        with turn.running_follow_up(follow_up):
            assert await runner._rotate_durable_active_turn(key, False, _source(), follow_up, None)
            await asyncio.gather(*list(getattr(runner, "_background_tasks", ())))
            assert store._entries[key].active_turn_person_input is False
            _, reply = await _restart_then_timeout(runner, store, entry, key, monkeypatch, True)
        assert "Please resend" not in (reply or "")
    finally:
        store.close_all_db_handles()


class _SteerReceiver:
    """A running agent whose steer reports acceptance only (the legacy control shape)."""

    def steer(self, text, *, human=True):
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [True, False], ids=["crash", "drain"])
@pytest.mark.parametrize("steer_kind", ["person", "relay"])
async def test_restart_after_a_slash_steer_into_an_automated_turn(tmp_path, monkeypatch, crash, steer_kind):
    """The real ``/steer`` command path: a relay's header follows the slash command, so only the
    stripped payload reads as a relay note. It leaves the loop tick automation through a restart."""
    from gateway.config import GatewayConfig
    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    runner.config = GatewayConfig()
    runner._release_clarify_owning_turn = AsyncMock()
    runner._steer_active_subagents = lambda agent, text, human=True: False
    runner._agent_has_active_subagents = lambda agent: False
    tick, agent = _loop_tick(), _SteerReceiver()
    payload = "actually check prod" if steer_kind == "person" else f"{_RELAY_FOOTER}\nnote"
    steer = _event(f"/steer {payload}")
    try:
        assert await runner._mark_durable_active_turn(tick, key)
        turn = runner._session_state(key).turn
        turn.event, turn.agent = tick, agent
        ack = await runner._busy_steer_command(steer, key, _source())
        assert (ack is None) is (steer_kind == "relay"), ack  # accepted: a person's gets the ack, a relay's none
        await asyncio.gather(*list(getattr(runner, "_background_tasks", ())))
        assert store._entries[key].active_turn_person_input is (steer_kind == "person")
        _, reply = await _restart_then_timeout(runner, store, entry, key, monkeypatch, crash)
        assert ("Please resend" in (reply or "")) is (steer_kind == "person")
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("opener_kind,follow_up_kind", [("person", "relay"), ("loop", "person")])
async def test_a_crash_after_the_pre_drain_mark_keeps_the_in_band_follow_ups_verdict(
        tmp_path, monkeypatch, opener_kind, follow_up_kind):
    """The running turn is marked for resume before the drain; an in-band follow-up then runs
    under the same marker and the process dies before the second pass. Crash recovery keeps that
    same-turn resume marker, so it must carry the follow-up's verdict, not the opener's."""
    from gateway.session import SessionEntry
    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    opener = _event("deploy status?") if opener_kind == "person" else _loop_tick()
    follow_up = _event(f"{_RELAY_FOOTER}\nstatus") if follow_up_kind == "relay" else _event("are you there?")
    try:
        assert await runner._mark_durable_active_turn(opener, key)
        turn = runner._session_state(key).turn
        turn.event = opener
        runner._restart_requested = True
        runner._restart_resume_skipped = lambda session_key: False
        runner._running_agents = {key: object()}
        assert await runner._mark_running_sessions_resume_pending("drain") == [key]
        with turn.running_follow_up(follow_up):
            assert await runner._rotate_durable_active_turn(key, False, _source(), follow_up, None)
            store.recover_interrupted_turns()  # killed during the drain: the next boot recovers
        saved = SessionEntry.from_dict(entry.to_dict())
        assert saved.resume_pending
        resumed = runner._build_startup_resume_event(
            _source(), saved.resume_turn_id, human=saved.resume_human, person_input=saved.resume_person_input,
        )
        assert runner._quiet_turn_progress(resumed) is (opener_kind != "person")
        reply, _ = await _timed_out_setup(monkeypatch, resumed)
        assert ("Please resend" in (reply or "")) is (follow_up_kind == "person")
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
async def test_a_person_steer_latched_before_the_turn_event_survives_adoption_and_restart(tmp_path, monkeypatch):
    """A person's session.steer latched for the claim before its inbound event reached the turn
    slot: setup succeeds, adoption delivers the steer, then the process crashes. The marker written
    during setup already makes the loop tick the person's to resend."""
    from gateway import session_finite
    from gateway.config import GatewayConfig
    from gateway.session import SessionEntry, SessionStore
    from gateway.session_busy_controls import correct
    from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit

    db, authority = _authority(tmp_path, monkeypatch)
    runner = _bare_runner()
    monkeypatch.setattr(runner, "session_authority", authority, raising=False)
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    runner.session_store = store
    runner._reply_is_private = lambda event: False
    entry = store.get_or_create_session(_source())
    key = entry.session_key
    verdicts = {}

    async def _resolve_and_mark(event, source):
        # Turn prepare marks the turn once it holds the lease; the test ends setup there.
        assert await runner._mark_durable_active_turn(event, key)

    runner._hmwa_resolve_session = _resolve_and_mark

    async def execute(authority, ref, row):
        generation = authority._handle(REF).execution_generation
        if row["request_id"] == "steered":
            steered = await correct(SimpleNamespace(authority=authority, actor=ACTOR), REF,
                                    {"session_id": "s", "text": "actually stop and check prod",
                                     "execution_generation": generation}, verb="steer")
            assert steered["status"] == "queued"
        tick = _loop_tick()
        tick._outbox_admission_id = f"admission:{row['admission_id']}:{generation}"
        await GatewayRunner._handle_message_with_agent(runner, tick, tick.source, "route", 1)
        authority.adopt_agent("s", generation, SimpleNamespace(steer=lambda text, human=True: True))
        verdicts[row["request_id"]] = store._entries[key].active_turn_person_input
        return "done"
    monkeypatch.setattr(session_finite, "execute_finite_admission", execute)

    try:
        with db:
            await _submit(authority, "steered")
            await asyncio.wait_for(authority.sessions["s"].task, 5)
            assert verdicts["steered"] is True
            assert store.recover_interrupted_turns() == 1
            saved = SessionEntry.from_dict(entry.to_dict())
            resumed = runner._build_startup_resume_event(
                _source(), saved.resume_turn_id, human=saved.resume_human, person_input=saved.resume_person_input,
            )
            reply, _ = await _timed_out_setup(monkeypatch, resumed)
            assert "Please resend" in reply
            await _submit(authority, "unsteered")
            await asyncio.wait_for(authority.sessions["s"].task, 5)
            assert verdicts["unsteered"] is False, "the latch belonged to the earlier generation only"
    finally:
        store.close_all_db_handles()

def _leftover_steer(runner, *kinds: str) -> str:
    """A leftover steer as the agent hands it back (``pending_steer``): each steer wrapped by
    ``_steer_text_with_origin``, joined by newlines (``_drain_leftover_steer``)."""
    from gateway.config import GatewayConfig
    runner.config = GatewayConfig()
    texts = {"person": "actually check prod", "relay": f"{_RELAY_FOOTER}\nnote", "footer_relay": f"status\n{_RELAY_FOOTER}"}
    return "\n".join(runner._steer_text_with_origin(texts[kind], _event()) for kind in kinds)


@pytest.mark.asyncio
@pytest.mark.parametrize("kinds", [("relay",), ("person",), ("relay", "person"), ("relay", "relay"),
                                   ("person", "footer_relay"), ("footer_relay",)],
                         ids=["relay", "person", "relay+person", "relay+relay", "person+footer_relay", "footer_relay"])
async def test_setup_timeout_of_an_undelivered_steer_replayed_as_its_own_turn(monkeypatch, kinds):
    """A steer that arrived after the last tool batch comes back as ``pending_steer``, wrapped in its
    gateway origin block, which buries a relay's header. Replayed as its own turn it is the person's
    to resend only when a person wrote some of it."""
    runner = _bare_runner()
    monkeypatch.setattr(runner, "_pinned_channel_inputs", lambda key, prompt, source, internal: (None, source), raising=False)
    monkeypatch.setattr(runner, "_session_state",
                        lambda key: SimpleNamespace(turn=SimpleNamespace(running_event=lambda: None)), raising=False)
    leftover = GatewayRunner._carry_over_event(runner, KEY, _source(), _leftover_steer(runner, *kinds))
    reply, _ = await _timed_out_setup(monkeypatch, leftover)
    assert ("Please resend" in (reply or "")) is ("person" in kinds)


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [True, False], ids=["crash", "drain"])
@pytest.mark.parametrize("kinds", [("relay",), ("relay", "person"), ("person", "footer_relay")],
                         ids=["relay", "relay+person", "person+footer_relay"])
async def test_restart_after_an_undelivered_steer_runs_in_band(tmp_path, monkeypatch, crash, kinds):
    """The leftover steer runs in-band under the loop tick's marker: the marker follows its author."""
    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    monkeypatch.setattr(runner, "_pinned_channel_inputs", lambda key, prompt, source, internal: (None, source), raising=False)
    tick = _loop_tick()
    try:
        assert await runner._mark_durable_active_turn(tick, key)
        turn = runner._session_state(key).turn
        turn.event = tick
        leftover = runner._carry_over_event(key, _source(), _leftover_steer(runner, *kinds))
        with turn.running_follow_up(leftover):
            assert await runner._rotate_durable_active_turn(key, False, _source(), leftover, None)
            assert store._entries[key].active_turn_person_input is ("person" in kinds)
            _, reply = await _restart_then_timeout(runner, store, entry, key, monkeypatch, crash)
        assert ("Please resend" in (reply or "")) is ("person" in kinds)
    finally:
        store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [True, False], ids=["crash", "drain"])
@pytest.mark.parametrize("opener_kind,follow_up_kind", [("person", "relay"), ("loop", "person")])
async def test_shutdown_between_rotation_and_follow_up_scope_keeps_the_follow_ups_verdict(
        tmp_path, monkeypatch, crash, opener_kind, follow_up_kind):
    """Production rotates the marker before it installs the follow-up as the running event
    (``run_turn_execution``): a shutdown in that gap marks the session from the opener's slot and
    must still carry the follow-up's verdict, through a drain or a kill during it."""
    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    opener = _event("deploy status?") if opener_kind == "person" else _loop_tick()
    follow_up = _event(f"{_RELAY_FOOTER}\nstatus") if follow_up_kind == "relay" else _event("are you there?")
    try:
        assert await runner._mark_durable_active_turn(opener, key)
        turn = runner._session_state(key).turn
        turn.event = opener
        assert await runner._rotate_durable_active_turn(key, False, _source(), follow_up, None)
        assert turn.running_event() is opener
        runner._restart_requested = True
        runner._restart_resume_skipped = lambda session_key: False
        runner._running_agents = {key: object()}
        assert await runner._mark_running_sessions_resume_pending("drain") == [key]
        if crash:  # killed during the drain: the next boot keeps the pre-drain same-token marker
            store.recover_interrupted_turns()
        from gateway.session import SessionEntry
        saved = SessionEntry.from_dict(entry.to_dict())
        assert saved.resume_pending
        resumed = runner._build_startup_resume_event(
            _source(), saved.resume_turn_id, human=saved.resume_human, person_input=saved.resume_person_input,
        )
        reply, _ = await _timed_out_setup(monkeypatch, resumed)
        assert runner._quiet_turn_progress(resumed) is (opener_kind != "person")
        assert ("Please resend" in (reply or "")) is (follow_up_kind == "person")
    finally:
        store.close_all_db_handles()


class _SteerBuffer:
    """The agent's real steer buffer and leftover drain (``InterruptControlMixin``)."""

    def __new__(cls):
        import threading
        from agent.interrupt_control import InterruptControlMixin
        agent = type("_Buffered", (InterruptControlMixin,), {})()
        agent._pending_steer, agent._pending_steer_lock = None, threading.Lock()
        return agent


def _wrapped_relay_then_plain_steer(runner, plain_human: bool):
    """A relay /steer (wrapped by the busy path, which submits it with ``human=True``) and a plain
    ``session.steer`` (unwrapped), both undelivered: the turn hands them back joined."""
    agent = _SteerBuffer()
    assert agent.steer(_leftover_steer(runner, "relay"), human=True)
    assert agent.steer("actually check prod", human=plain_human)
    return agent, agent._drain_leftover_steer()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["replay", "fifo"])
@pytest.mark.parametrize("plain_human", [True, False], ids=["person", "automation"])
async def test_setup_timeout_of_a_wrapped_relay_and_a_plain_steer_follows_each_submitter(monkeypatch, path, plain_human):
    """The plain steer joins the relay's wrapped body, whose first line still reads as a relay note:
    only the submissions say whether a person wrote some of it."""
    runner = _bare_runner()
    agent, leftover = _wrapped_relay_then_plain_steer(runner, plain_human)
    state = SimpleNamespace(turn=SimpleNamespace(running_event=lambda: None, agent=agent))
    monkeypatch.setattr(runner, "_pinned_channel_inputs", lambda key, prompt, source, internal: (None, source), raising=False)
    monkeypatch.setattr(runner, "_session_state", lambda key: state, raising=False)
    if path == "replay":
        event = GatewayRunner._carry_over_event(runner, KEY, _source(), leftover)
    else:
        queued = []
        monkeypatch.setattr(runner, "_enqueue_fifo", lambda key, event, adapter: queued.append(event), raising=False)
        runner._merge_leftover_steer({"pending_steer": leftover}, object(), _source(), KEY, None, "queued")
        (event,) = queued
    reply, _ = await _timed_out_setup(monkeypatch, event)
    assert ("Please resend" in (reply or "")) is plain_human


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [True, False], ids=["crash", "drain"])
async def test_restart_after_a_wrapped_relay_and_a_person_steer_run_in_band(tmp_path, monkeypatch, crash):
    """Run in-band under a loop tick's marker, the joined leftover keeps the person's verdict: the
    rotation must not overwrite it with the relay's."""
    runner, store, entry, key = _marked_store(tmp_path, monkeypatch)
    monkeypatch.setattr(runner, "_pinned_channel_inputs", lambda key, prompt, source, internal: (None, source), raising=False)
    tick = _loop_tick()
    try:
        assert await runner._mark_durable_active_turn(tick, key)
        turn = runner._session_state(key).turn
        turn.event = tick
        turn.agent, leftover_text = _wrapped_relay_then_plain_steer(runner, True)
        leftover = runner._carry_over_event(key, _source(), leftover_text)
        with turn.running_follow_up(leftover):
            assert await runner._rotate_durable_active_turn(key, False, _source(), leftover, None)
            assert store._entries[key].active_turn_person_input is True
            turn.agent = None
            _, reply = await _restart_then_timeout(runner, store, entry, key, monkeypatch, crash)
        assert "Please resend" in (reply or "")
    finally:
        store.close_all_db_handles()


def _buffered_leftover(runner, *kinds: str):
    """Undelivered steers in the agent's real buffer, as the turn hands them back: ``person`` and
    ``relay``/``footer_relay`` go through the busy path's origin wrapper, ``plain_bot`` is an
    unwrapped automation ``session.steer`` (``human=False``)."""
    agent = _SteerBuffer()
    for kind in kinds:
        if kind == "plain_bot":
            assert agent.steer("check the queue", human=False)
        else:
            assert agent.steer(_leftover_steer(runner, kind), human=True)
    return agent, agent._drain_leftover_steer()


@pytest.mark.asyncio
@pytest.mark.parametrize("kinds", [("relay",), ("plain_bot",), ("person", "footer_relay"), ("person",)],
                         ids=["relay", "plain_bot", "person+footer_relay", "person"])
async def test_setup_timeout_of_a_leftover_steer_spooled_by_a_drain_follows_its_submitters(
        tmp_path, monkeypatch, kinds):
    """A drain spools a leftover steer that has no other pending input as a fresh event; the
    shutdown path must stamp who wrote it while the agent still holds the submissions, or recovery
    in a DM reads the wrapped text as the owner's (or a footer-last relay as automation)."""
    import json
    from gateway.run_pending_recovery import _recovered_followup_event
    from tests.gateway.test_shutdown_followup_restart import _setup

    runner, adapter, entry, source = _setup(tmp_path, monkeypatch)
    agent, leftover = _buffered_leftover(runner, *kinds)
    runner._session_state(entry.session_key).turn.agent = agent
    runner._draining = True
    monkeypatch.setattr("gateway.run._dequeue_pending_event", lambda adapter, key: None)
    runner._promote_queued_event = lambda key, adapter, event: event
    assert await runner._run_agent_drain_pending(
        {"final_response": "done", "pending_steer": leftover}, adapter, source, entry.session_key) == (None, None)
    [spool] = list((tmp_path / "pending_messages").glob("*.json"))
    data = json.loads(spool.read_text())["data"]
    recovered = _recovered_followup_event(data, source, source.user_id)
    reply, _ = await _timed_out_setup(monkeypatch, recovered, source)
    assert ("Please resend" in (reply or "")) is ("person" in kinds)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["replay", "fifo"])
@pytest.mark.parametrize("first,second,human", [
    (f"status\n{_RELAY_FOOTER}", f"{_RELAY_FOOTER}\nnext", False),
    (f"{_RELAY_FOOTER}\nstatus", "check this", True),
], ids=["relay_batch", "relay_then_person_batch"])
async def test_setup_timeout_of_an_undelivered_adapter_batch_steer_follows_the_batch(
        monkeypatch, path, first, second, human):
    """An adapter batch records its authors before joining, which moves each relay header off an
    edge. Steered into a busy turn with ``human=True`` (pacing) and handed back undelivered, the
    batch keeps that verdict, not one read from the joined body's edges."""
    from tests.gateway.test_text_batch_flush_invariants import _Adapter

    adapter = _Adapter()
    adapter.release.set()
    adapter._enqueue_text_event(_event(first))
    adapter._enqueue_text_event(_event(second))
    await asyncio.gather(*adapter._pending_text_batch_tasks.values())
    batch, = adapter.dispatched
    runner = _bare_runner()
    from gateway.config import GatewayConfig
    runner.config = GatewayConfig()
    agent = _SteerBuffer()
    monkeypatch.setattr(runner, "_needs_separate_reply", lambda key, agent, event: False, raising=False)
    assert GatewayRunner._try_agent_verb(runner, agent, "steer", batch.text, KEY, event=batch)
    leftover = agent._drain_leftover_steer()
    state = SimpleNamespace(turn=SimpleNamespace(running_event=lambda: None, agent=agent))
    monkeypatch.setattr(runner, "_pinned_channel_inputs", lambda key, prompt, source, internal: (None, source), raising=False)
    monkeypatch.setattr(runner, "_session_state", lambda key: state, raising=False)
    if path == "replay":
        event = GatewayRunner._carry_over_event(runner, KEY, _source(), leftover)
    else:
        queued = []
        monkeypatch.setattr(runner, "_enqueue_fifo", lambda key, event, adapter: queued.append(event), raising=False)
        runner._merge_leftover_steer({"pending_steer": leftover}, object(), _source(), KEY, None, "queued")
        (event,) = queued
    reply, _ = await _timed_out_setup(monkeypatch, event)
    assert ("Please resend" in (reply or "")) is human
