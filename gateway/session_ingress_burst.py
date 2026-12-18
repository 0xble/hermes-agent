"""Busy same-sender bursts become one shared-runtime admission.

Main merged a busy photo burst into the pending slot and debounced queue-mode text from one sender
(``BasePlatformAdapter._queue_text_debounce``) so a thought split over two messages ran as one
turn. The authority FIFO admits each input as it arrives, so the burst is held here for main's
bounded window first, then committed once through ``dispatch_shared_busy``. Every absorbed caller
returns only after that commit, with its acceptance copied from it (committed before ACK), and
input that arrives later never commits before the burst. An adapter declaring
``serial_receive_loop`` (Signal, IRC, ...) delivers a chat's next input only after this returns, and
returning triggers no acknowledgement, so its caller returns once the input is held, as main
returned once merged. Its reader still never runs ahead of what it returned on: a chat holds at
most one uncommitted burst (the next one waits for that commit, main's backpressure), and a
command first waits until every earlier input of that reader has committed (``burst_gate``).
"""
import asyncio
import contextvars
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
import logging
import time

from gateway.platforms.event import MessageEvent, MessageType
from hermes_cli.observability.shared_metrics_busy import note_busy_merged, settle_busy_arrival, stamp_busy_arrival

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class _Burst:
    head: MessageEvent
    done: asyncio.Future
    first_ts: float
    last_ts: float
    timer: asyncio.Task | None = None
    commit: asyncio.Task | None = None
    absorbed: list = field(default_factory=list)
    charges: list = field(default_factory=list)
    # The head's ingress context, holding its off-loop authorization secrets. The commit runs in
    # it whoever flushes the burst (its timer, a command, an internal completion).
    context: contextvars.Context | None = None


def _kind(adapter, event):
    if event.message_type == MessageType.PHOTO and not event.internal:
        return 'photo'
    return 'text' if adapter._is_queue_text_debounce_candidate(event) else None


def _state(adapter, name):
    return adapter.__dict__.setdefault(name, {})


def _serial(adapter):
    return getattr(adapter, 'serial_receive_loop', False)


def _authorized(runner, event, session_key):
    """User and bot-budget gates for one external busy input, under its authorization profile."""
    if not runner._is_user_authorized_for_source(event.source):
        logger.warning(
            "Dropping message from unauthorized user in active session: "
            "user=%s (%s), platform=%s, session=%s", event.source.user_id, event.source.user_name,
            event.source.platform.value if event.source.platform else "unknown", session_key,
        )
        return False
    if not getattr(event, '_bot_loop_admitted', False):
        charge = object() if event.source.is_bot else None
        if not runner._admit_bot_message_for_source(event.source, **({'charge': charge} if charge is not None else {})):
            return False
        if charge is not None:
            event._busy_bot_loop_charge = (
                runner._bot_loop_guard_instance(), runner._bot_loop_guard_conversation(event.source), charge)
        event._bot_loop_admitted = True
    return True


def holds_busy_burst(adapter, session_key):
    """A burst is held or committing: later input for the route must queue behind it."""
    return any(session_key in adapter.__dict__.get(name, ()) for name in ('_shared_bursts', '_shared_burst_commits'))


@asynccontextmanager
async def hold_burst_for_control(adapter, event, session_key):
    """Keep this chat's lifecycle burst pending until the command is accepted or refused."""
    from hermes_cli.commands import is_interrupt_then_dispatch
    bursts = adapter.__dict__.get('_shared_bursts', {})
    cmd = event.get_command() if bursts and _serial(adapter) else None
    burst = bursts.get(session_key) if cmd and is_interrupt_then_dispatch(cmd) else None
    if burst is None:
        yield False
        return
    burst.timer.cancel()
    try:
        await _wait_for_serial_inputs(adapter, except_burst=burst)
        yield True
    finally:
        if bursts.get(session_key) is burst:
            if getattr(event, '_interrupt_accepted', False) is True:
                discard_busy_burst(adapter, session_key)
            else:
                await asyncio.shield(_flush(adapter, session_key, burst))


async def _wait_for_serial_inputs(adapter, *, except_burst=None):
    """Settle earlier serial-reader input, except a lifecycle burst awaiting its verdict."""
    for key, burst in list(adapter.__dict__.get('_shared_bursts', {}).items()):
        if burst is not except_burst:
            _flush(adapter, key, burst)
    if pending := list(adapter.__dict__.get('_shared_burst_commits', {}).values()):
        await asyncio.wait(pending)
    if held := list(adapter.__dict__.get('_uncommitted_inputs', ())):
        await asyncio.wait(held)


async def burst_gate(adapter, event, session_key):
    """Queue shared-runtime input behind an existing burst; wait for commits before a serial command."""
    if adapter._shared_runtime_owns_input(event):
        return holds_busy_burst(adapter, session_key)
    if event.get_command() and _serial(adapter):
        await _wait_for_serial_inputs(adapter)
    return False


async def dispatch_busy_burst(adapter, event, session_key):
    """``dispatch_shared_busy`` for one busy input, merging a same-sender PHOTO+PHOTO or
    queue-mode TEXT+TEXT burst first."""
    runner = getattr(adapter._message_handler, '__self__', None) or adapter.gateway_runner
    if event.internal or not callable(getattr(runner, '_schedule_attended_user_activity', None)):
        return await _dispatch_busy_burst(adapter, runner, event, session_key)
    # The authorization profile's secrets load off the event loop once, here. Every gate this input
    # reaches, including the handler's re-check in the commit and observer tasks that copy this
    # context, reuses them, so a serial reader never waits on an inline load.
    from gateway.run import prepared_authorization_scope
    async with prepared_authorization_scope(runner, event.source):
        return await _dispatch_busy_burst(adapter, runner, event, session_key)


async def _dispatch_busy_burst(adapter, runner, event, session_key):
    from gateway.platforms.base import merge_pending_message_event
    from gateway.session_ingress import dispatch_shared_busy
    # This lane returns before the runner's busy handler. Authorize each original input before
    # it can merge into an authorized head, and stamp before any burst/backpressure wait.
    schedule = getattr(runner, '_schedule_attended_user_activity', None)
    if callable(schedule) and not event.internal:
        # Keep internal work on the handler's existing automation admission. An external input's
        # allow_gateway_control flag alone never bypasses the scoped user/bot gates.
        if not _authorized(runner, event, session_key):
            return
        from gateway.run import _async_profile_runtime_scope

        def profile_scope():  # resolved and hydrated in the stamp task, off this receive path
            home = runner._resolve_profile_home_for_source(event.source)
            return runner._async_scope_or_null(_async_profile_runtime_scope, home)
        schedule(event, event.source, session_key, profile_scope=profile_scope)
    stamp_busy_arrival(adapter, event)
    kind, bursts = _kind(adapter, event), _state(adapter, '_shared_bursts')
    while (burst := bursts.get(session_key)) is not None:
        if kind is not None and kind == _kind(adapter, burst.head) and adapter._can_merge_text_debounce_events(
                burst.head, event):
            merge_pending_message_event({session_key: burst.head}, session_key, event, merge_text=kind == 'text')
            burst.absorbed.append(event)
            if getattr(event, '_busy_bot_loop_charge', None) is not None:
                burst.charges.append(event._busy_bot_loop_charge)
            note_busy_merged(burst.head, event)
            burst.last_ts = time.monotonic()
            _arm(adapter, session_key, burst)
            return await _accepted(adapter, burst, event)
        # A different sender, kind or quote: the held burst commits first. Its commit is now the route's
        # tail, and this input takes its place behind it NOW, before anything is awaited, so a later
        # arrival cannot start a burst that commits ahead of this one.
        _flush(adapter, session_key, burst)
    previous = _state(adapter, '_shared_burst_commits').get(session_key)
    if kind is not None and previous is not None and not previous.done() and _serial(adapter):
        await asyncio.wait({previous})  # one uncommitted burst per chat: the reader waits, as on main
        return await _dispatch_busy_burst(adapter, runner, event, session_key)  # a burst may have started
    if kind is None:
        if previous is not None:
            await asyncio.wait({previous})
        return await dispatch_shared_busy(adapter, event, session_key)
    now = time.monotonic()
    burst = bursts[session_key] = _Burst(event, asyncio.get_running_loop().create_future(), now, now,
                                         context=contextvars.copy_context())
    if getattr(event, '_busy_bot_loop_charge', None) is not None:
        burst.charges.append(event._busy_bot_loop_charge)
    _arm(adapter, session_key, burst)
    return await _accepted(adapter, burst, event)


async def _accepted(adapter, burst, event):
    if _serial(adapter):
        return  # waiting out the hold window here would keep the burst's next input unread
    await asyncio.shield(burst.done)  # raises the merged admission's own refusal
    event._gateway_accepted = burst.head._gateway_accepted


def _track(adapter, task):
    adapter._background_tasks.add(task)
    task.add_done_callback(adapter._background_tasks.discard)
    return task


def _arm(adapter, session_key, burst):
    if burst.timer is not None:
        burst.timer.cancel()
    delay = max(0.0, min(burst.last_ts + adapter._busy_text_debounce_seconds,
                         burst.first_ts + adapter._busy_text_hard_cap_seconds) - time.monotonic())

    async def fire():
        await asyncio.sleep(delay)
        await asyncio.shield(_flush(adapter, session_key, burst))
    burst.timer = _track(adapter, asyncio.create_task(fire()))


def _flush(adapter, session_key, burst):
    """Start committing ``burst`` (once), after any earlier commit for the route."""
    if burst.commit is None:
        bursts, tails = _state(adapter, '_shared_bursts'), _state(adapter, '_shared_burst_commits')
        if bursts.get(session_key) is burst:
            del bursts[session_key]
        if burst.timer is not asyncio.current_task():
            burst.timer.cancel()
        burst.commit = tails[session_key] = _track(adapter, asyncio.create_task(
            _commit(adapter, session_key, burst, tails.get(session_key)), context=burst.context))
        burst.commit.add_done_callback(lambda task: tails.get(session_key) is task and tails.pop(session_key))
        burst.commit.add_done_callback(partial(_settle, burst))
    return burst.commit


async def _commit(adapter, session_key, burst, previous):
    from gateway.session_ingress import dispatch_shared_busy
    if previous is not None:
        await asyncio.wait({previous})
    try:
        # Durable: this task is what the chat's next burst, a command barrier and /restart wait on, so
        # it ends once the row is committed, not when its FIFO position is fixed behind a capture.
        await dispatch_shared_busy(adapter, burst.head, session_key, durable=True)
    except Exception:
        if not _serial(adapter):
            raise  # every absorbed caller sees it (``_settle``)
        # No caller waits on a serial reader's burst: log it as its receive loop would have.
        logger.exception('[%s] Busy burst for %s was not queued', adapter.name, session_key)


def _settle(burst, task):
    """Every absorbed caller sees the merged admission's outcome, refusal or cancellation."""
    if burst.done.done():
        return
    if task.cancelled():
        burst.done.cancel()
    elif task.exception() is not None:
        burst.done.set_exception(task.exception())
    else:
        burst.done.set_result(None)


def _undurable(adapter):
    """Inputs the reader already returned on that are not committed yet: held bursts, burst commits
    and busy inputs released before their commit (``session_ingress._hold_until_committed``)."""
    pending = [burst.done for burst in adapter.__dict__.get('_shared_bursts', {}).values()]
    pending += [*adapter.__dict__.get('_shared_burst_commits', {}).values(),
                *adapter.__dict__.get('_uncommitted_inputs', ())]
    return [future for future in pending if not future.done()]


async def when_returned_inputs_durable(adapter, persist):
    """Run ``persist()`` once every input a serial reader returned on is committed: a reader that
    saves its own receive cursor after the call returns (Buzz) must not advance it past a held burst,
    or a restart in the hold window loses it. Inline when nothing is pending; otherwise one tracked
    task per adapter, so the reader reads on (a lost cursor write only replays inputs admission
    already holds). ``persist`` carries the cursor as of this call; while that task waits, a newer
    call replaces it, and the task picks the newest in the same step that saw nothing pending, so
    an input that arrives during the write's I/O is never in it."""
    if getattr(adapter, '_durable_persist', None) is not None:
        adapter._durable_persist = persist
        return
    if not _undurable(adapter):
        await persist()
        return
    adapter._durable_persist = persist

    async def later():
        try:
            while pending := _undurable(adapter):
                await asyncio.wait(pending)
        finally:
            latest = adapter.__dict__.pop('_durable_persist', None)
        await latest()
    _track(adapter, asyncio.create_task(later()))


def fence_held_burst(adapter, session_key, epoch):
    """A reset may still be awaiting confirmation when the timer starts admission.
    Keep the old epoch on that input; Cancel leaves the epoch unchanged.
    """
    burst = adapter.__dict__.get('_shared_bursts', {}).get(session_key)
    if burst is not None:
        burst.head._burst_stop_epoch = epoch


def discard_busy_burst(adapter, session_key):
    """``/stop`` / ``/new`` drop a held burst as main dropped its debounce buffer; nothing was ACKed."""
    burst = adapter.__dict__.get('_shared_bursts', {}).pop(session_key, None)
    if burst is not None:
        burst.timer.cancel()
        for guard, conversation, charge in burst.charges:
            guard.refund(conversation, charge)
        for event in (burst.head, *burst.absorbed):
            event.__dict__.pop('_busy_bot_loop_charge', None)
            event._bot_loop_admitted = False
        settle_busy_arrival(burst.head, discarded=True)
        burst.done.done() or burst.done.set_result(None)
