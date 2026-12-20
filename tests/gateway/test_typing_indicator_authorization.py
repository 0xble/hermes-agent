"""A sender the authorization gate will drop never sees a typing indicator (#149024).

``BasePlatformAdapter._process_message_background`` starts the typing refresh *before*
``_handle_message``, and the runner authorizes inside that handler. With Signal linked as
a secondary device on the owner's own number, every contact who messages the owner reaches
the adapter, so ``sendTyping`` went out to that contact — as the owner — and only then was
the message dropped. These tests drive the real turn path with a stubbed refresh loop, so
they assert "was the indicator started", not timing.
"""

import asyncio
import contextlib
import contextvars
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_busy import GatewayBusySessionMixin
from gateway.run_goals import GatewayGoalsMixin
from gateway.session import SessionSource, build_session_key

_OWNER = "signal-owner-uuid"
_STRANGER = "signal-contact-uuid"


class _StubAdapter(BasePlatformAdapter):
    async def connect(self, *, is_reconnect: bool = False):
        pass

    async def disconnect(self):
        pass

    async def send(self, chat_id, text, **kwargs):
        pass

    async def get_chat_info(self, chat_id):
        return {}


class _StubRunner:
    """The one seam this fix reads: the runner's authorization verdict."""

    def __init__(self, *, authorized=True, raises=None):
        self.authorized = authorized
        self.raises = raises
        self.sources = []

    def _is_user_authorized_for_source(self, source):
        self.sources.append(source)
        if self.raises is not None:
            raise self.raises
        return self.authorized


class _MessageHandlerRunner(_StubRunner):
    """A runner wired as the adapter's message handler, with no ``gateway_runner``."""

    async def _handle_message(self, event):
        pass


def _event(*, internal=False, user_id=_STRANGER):
    source = SessionSource(
        platform=Platform.SIGNAL, chat_id=user_id, chat_type="dm", user_id=user_id,
    )
    return MessageEvent(text="hello", message_type=MessageType.TEXT, source=source, internal=internal)


async def _turn_body(_event):
    """Yield once so a typing task spawned by the turn runs one step before its cancellation."""
    await asyncio.sleep(0)


def _adapter(*, runner=None, handler=None):
    adapter = _StubAdapter(
        PlatformConfig(enabled=True, token="t", typing_indicator=True), Platform.SIGNAL,
    )
    adapter._message_handler = handler or AsyncMock(side_effect=_turn_body)
    adapter._keep_typing = AsyncMock(return_value=None)  # the refresh loop itself: not under test
    if runner is not None:
        adapter.gateway_runner = runner
    return adapter


async def _drive_turn(adapter, event):
    key = build_session_key(event.source)
    adapter._active_sessions[key] = asyncio.Event()
    await adapter._process_message_background(event, key)


@pytest.mark.asyncio
async def test_unauthorized_sender_never_sees_typing():
    """The reported leak: the contact got ``sendTyping`` as the owner before the drop."""
    runner = _StubRunner(authorized=False)
    adapter = _adapter(runner=runner)

    await _drive_turn(adapter, _event())

    # The reported defect: the refresh loop ran for a sender the handler then dropped.
    assert adapter._keep_typing.await_count == 0
    assert runner.sources
    # Only the indicator is withheld: the turn still runs so the handler can log/report it.
    assert adapter._message_handler.await_count == 1


@pytest.mark.asyncio
async def test_authorized_sender_still_gets_typing():
    runner = _StubRunner(authorized=True)
    adapter = _adapter(runner=runner)

    await _drive_turn(adapter, _event(user_id=_OWNER))

    assert runner.sources
    assert adapter._keep_typing.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("follow_up", [False, True])
async def test_unauthorized_sender_gets_no_typing_stop_either(follow_up):
    """The turn's cleanup stops typing too (Signal: ``sendTyping`` with ``stop``): none for a dropped sender,
    including the queued follow-up hand-off."""
    adapter = _adapter(runner=_StubRunner(authorized=False))
    adapter.stop_typing = AsyncMock()
    event, queued = _event(), _event()
    key = build_session_key(event.source)

    async def _turn(current):
        if follow_up and current is event:  # a second message from the same sender arrives mid-turn
            adapter._pending_messages[key] = queued
        await asyncio.sleep(0)

    adapter._message_handler = AsyncMock(side_effect=_turn)
    await _drive_turn(adapter, event)
    await asyncio.gather(*adapter._background_tasks)  # the follow-up's drain turn, cleanup included

    assert adapter._message_handler.await_count == (2 if follow_up else 1)
    assert adapter.stop_typing.await_count == 0


@pytest.mark.asyncio
async def test_authorized_sender_still_gets_typing_stop():
    adapter = _adapter(runner=_StubRunner(authorized=True))
    adapter.stop_typing = AsyncMock()

    await _drive_turn(adapter, _event(user_id=_OWNER))

    assert adapter.stop_typing.await_count >= 1


@pytest.mark.asyncio
async def test_internal_event_skips_the_authorization_probe():
    """Background-process notices are admitted without an allowlist: no probe, indicator kept."""
    runner = _StubRunner(authorized=False)
    adapter = _adapter(runner=runner)

    await _drive_turn(adapter, _event(internal=True))

    assert runner.sources == []
    assert adapter._keep_typing.await_count == 1


@pytest.mark.asyncio
async def test_runner_is_resolved_through_the_message_handler():
    """An adapter built outside ``_create_adapter`` has no ``gateway_runner``; its handler owns one."""
    runner = _MessageHandlerRunner(authorized=False)
    adapter = _adapter(handler=runner._handle_message)

    await _drive_turn(adapter, _event())

    assert runner.sources
    assert adapter._keep_typing.await_count == 0


@pytest.mark.asyncio
async def test_adapter_without_a_runner_keeps_typing():
    adapter = _adapter()

    await _drive_turn(adapter, _event())

    assert adapter._keep_typing.await_count == 1


@pytest.mark.asyncio
async def test_authorization_probe_error_keeps_typing():
    """Fail open: a broken verdict must not be the reason a conversation loses its indicator."""
    adapter = _adapter(runner=_StubRunner(raises=OSError("config backend unavailable")))

    await _drive_turn(adapter, _event())

    assert adapter._keep_typing.await_count == 1


class _ReactingAdapter(_StubAdapter):
    """Records the processing hooks: Signal/Telegram/Discord send 👀/✅ reactions from them."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.hook_calls = []

    async def on_processing_start(self, event):
        self.hook_calls.append("start")

    async def on_processing_complete(self, event, outcome):
        self.hook_calls.append("complete")


def _reacting_adapter(runner):
    adapter = _ReactingAdapter(
        PlatformConfig(enabled=True, token="t", typing_indicator=True), Platform.SIGNAL,
    )
    adapter._message_handler = AsyncMock(side_effect=_turn_body)
    adapter._keep_typing = AsyncMock(return_value=None)
    adapter.gateway_runner = runner
    return adapter


@pytest.mark.asyncio
async def test_unauthorized_sender_gets_no_processing_reactions():
    """The same pre-admission leak through the lifecycle hooks: 👀 before the drop, ✅ after."""
    adapter = _reacting_adapter(_StubRunner(authorized=False))

    await _drive_turn(adapter, _event())

    assert adapter.hook_calls == []
    assert adapter._message_handler.await_count == 1


@pytest.mark.asyncio
async def test_authorized_sender_keeps_processing_reactions():
    runner = _StubRunner(authorized=True)
    adapter = _reacting_adapter(runner)

    await _drive_turn(adapter, _event(user_id=_OWNER))

    assert adapter.hook_calls == ["start", "complete"]
    assert len(runner.sources) == 1  # one verdict per event, shared by typing and both hooks


class _LaunchScopedRunner(_StubRunner):
    """Admits the sender only inside the launch-profile scope the standalone handler runs under
    (``_standalone_scoped``): ambient ``os.environ`` is stale or foreign once multi-profile hosting is on."""

    _in_launch_scope = contextvars.ContextVar("in_launch_scope", default=False)

    @classmethod
    @contextlib.contextmanager
    def _standalone_launch_scope(cls):
        token = cls._in_launch_scope.set(True)
        try:
            yield
        finally:
            cls._in_launch_scope.reset(token)

    def _is_user_authorized_for_source(self, source):
        self.sources.append(source)
        return self._in_launch_scope.get()


@pytest.mark.asyncio
async def test_probe_reads_the_scope_the_handler_authorizes_under():
    """An admitted sender keeps typing and reactions when the launch scope and ambient env disagree."""
    adapter = _reacting_adapter(_LaunchScopedRunner())

    await _drive_turn(adapter, _event(user_id=_OWNER))

    assert adapter._keep_typing.await_count == 1
    assert adapter.hook_calls == ["start", "complete"]


class _ClassifyingRunner(_StubRunner, GatewayGoalsMixin):
    """The real typed turn-origin classification the proxy path's ``quiet_activity`` gates on."""

    # The production runner gets this from the busy-session mixin; without it a goal continuation
    # would raise inside the classifier and fail open to an attended turn.
    _is_goal_continuation_event = staticmethod(GatewayBusySessionMixin._is_goal_continuation_event)

    def __init__(self):
        _StubRunner.__init__(self, authorized=True)


def _origin_event(*, internal=False, allow_control=True, reply_expected=None, resume_human=False,
                  heartbeat=None, goal_continuation=False):
    event = _event(internal=internal)
    if goal_continuation:
        event.metadata = {"goal_continuation": True}
    event.allow_gateway_control = allow_control
    event.reply_expected = reply_expected
    if resume_human:
        event._resume_human = True
    if heartbeat:
        event._heartbeat_session_id = heartbeat
    return event


# (event kwargs, shows typing + processing chrome)
_ORIGINS = {
    "person": (dict(), True),
    "restart_resume_of_a_persons_turn": (dict(internal=True, allow_control=False, resume_human=True), True),
    "owed_reply_on_a_machine_turn": (dict(internal=True, allow_control=False, reply_expected=True), True),
    "internal_notice": (dict(internal=True), False),
    "cron_or_kanban_wake": (dict(internal=True, allow_control=False), False),
    "relayed_message": (dict(allow_control=False), False),
    "goal_continuation": (dict(goal_continuation=True), False),
    "synthetic_with_reply_expected_false": (dict(internal=True, allow_control=False, reply_expected=False), False),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", _ORIGINS)
async def test_machine_turns_show_no_typing_or_processing_chrome(origin):
    """Attended turns and owed replies keep typing and 👀/✅; synthetic turns show none of it."""
    kwargs, shown = _ORIGINS[origin]
    adapter = _reacting_adapter(_ClassifyingRunner())
    adapter.stop_typing = AsyncMock()

    await _drive_turn(adapter, _origin_event(**kwargs))

    assert adapter._keep_typing.await_count == (1 if shown else 0)
    assert adapter.hook_calls == (["start", "complete"] if shown else [])
    assert (adapter.stop_typing.await_count >= 1) is shown
    assert adapter._message_handler.await_count == 1  # the turn itself still runs


@pytest.mark.asyncio
async def test_scheduled_heartbeat_stays_quiet():
    adapter = _reacting_adapter(_ClassifyingRunner())

    await _drive_turn(adapter, _origin_event(heartbeat="hb-1"))

    assert adapter._keep_typing.await_count == 0


@pytest.mark.asyncio
async def test_turn_origin_is_decided_once_per_event():
    """A person folded into a running machine turn later flips ``reply_expected``; the turn's start and
    complete hooks must still agree (no ✅ without its 👀)."""
    adapter = _reacting_adapter(_ClassifyingRunner())
    event = _origin_event(internal=True, allow_control=False)

    async def _turn(current):
        current.reply_expected = True  # a person's message is absorbed mid-turn

    adapter._message_handler = AsyncMock(side_effect=_turn)
    await _drive_turn(adapter, event)

    assert adapter._keep_typing.await_count == 0
    assert adapter.hook_calls == []


@pytest.mark.asyncio
async def test_classifier_error_keeps_typing():
    class _Broken(_StubRunner):
        def _quiet_turn_progress(self, event):
            raise RuntimeError("classifier unavailable")

    adapter = _reacting_adapter(_Broken(authorized=True))

    await _drive_turn(adapter, _event(internal=True))

    assert adapter._keep_typing.await_count == 1
    assert adapter.hook_calls == ["start", "complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize("origin,shown", [
    ("machine_wake", False),
    ("person", True),
    ("owed_reply_on_a_machine_turn", True),
])
async def test_queued_followup_typing_ping_follows_turn_origin(origin, shown):
    """A follow-up drained behind a busy session restarts typing only for an attended turn."""
    from types import SimpleNamespace
    from tests.gateway.test_goal_mutation_continuations import _runner

    runner, adapter, source, key, entry = _runner()
    event = MessageEvent(text="next", source=source, message_id="queued-1")
    if origin != "person":
        event.internal = True
        event.allow_gateway_control = False
    if origin == "owed_reply_on_a_machine_turn":
        event.reply_expected = True
    adapter.send_typing = AsyncMock()
    runner._run_agent = AsyncMock(return_value={"final_response": "next", "messages": []})
    runner._refresh_agent_cache_message_count = AsyncMock()
    runner._prepare_profile_scoped_inbound_message_text = AsyncMock(side_effect=lambda **kw: kw["event"].text)
    runner._pinned_channel_inputs = lambda key, prompt, source, **kwargs: (prompt, source)
    runner._persist_prompt_pins = AsyncMock()
    ctx = SimpleNamespace(
        source=source, session_id=entry.session_id, session_key=key, run_generation=1,
        _interrupt_depth=0, history=[], _status_thread_metadata={}, context_prompt=None,
        result_holder=[None], _post_delivery_adapter=adapter, channel_prompt=None,
    )

    await runner._run_agent_queued_followup(
        ctx, adapter, event.text, event, "partial", {"interrupted": True, "messages": []}, None)

    assert adapter.send_typing.await_count == (1 if shown else 0)
    assert runner._run_agent.await_args.kwargs["quiet_progress"] is (not shown)


class _SendingAdapter(_StubAdapter):
    """Records outbound sends: the turn-failure notice goes out through ``send``."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent = []

    async def send(self, chat_id, content=None, **kwargs):
        self.sent.append((chat_id, content))


async def _fail_before_admission(_event):
    raise ImportError("cannot import name 'x' from 'gateway.session_ingress'")


def _failing_adapter(runner):
    adapter = _SendingAdapter(
        PlatformConfig(enabled=True, token="t", typing_indicator=True), Platform.SIGNAL,
    )
    adapter._message_handler = AsyncMock(side_effect=_fail_before_admission)
    adapter._keep_typing = AsyncMock(return_value=None)
    adapter.gateway_runner = runner
    return adapter


@pytest.mark.asyncio
async def test_unauthorized_sender_gets_no_turn_failure_notice():
    """A handler that raises before its own gate runs must not answer a sender the gate drops."""
    adapter = _failing_adapter(_StubRunner(authorized=False))

    await _drive_turn(adapter, _event())

    assert adapter._message_handler.await_count == 1
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_authorized_sender_still_gets_turn_failure_notice():
    adapter = _failing_adapter(_StubRunner(authorized=True))

    await _drive_turn(adapter, _event(user_id=_OWNER))

    assert [chat for chat, _ in adapter.sent] == [_OWNER]

@pytest.mark.asyncio
@pytest.mark.parametrize("allowed_by", ["receiving", "routed"])
async def test_queued_failure_notice_uses_receiving_allowlist(tmp_path, allowed_by):
    from gateway.session_identity import RoutingIdentity, receiving_bridge_home
    from gateway.session_ingress import busy_acceptance, dispatch_shared_busy

    class RoutedRunner(_StubRunner):
        def _is_user_authorized_for_source(self, source):
            home = receiving_bridge_home(source) or tmp_path / source.profile
            return home == tmp_path / allowed_by

    async def accept(event):
        busy_acceptance.get().set_result(None)
        return "queued reply"

    adapter = _failing_adapter(RoutedRunner())
    adapter._message_handler = accept
    adapter._send_final_text = AsyncMock(side_effect=OSError("delivery failed"))
    event = _event(user_id=_OWNER)
    event.source.profile = "routed"
    event.source._identity = RoutingIdentity(
        "receiving", "routed", tmp_path / "receiving", tmp_path / "routed",
    )
    await dispatch_shared_busy(adapter, event, build_session_key(event.source))
    await asyncio.gather(*adapter._background_tasks)

    adapter._send_final_text.assert_awaited_once()
    assert [chat for chat, _ in adapter.sent] == ([_OWNER] if allowed_by == "receiving" else [])
