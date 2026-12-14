"""Soft preemption of machine-origin turns by a typed user message, including the pending-agent window."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

logger = logging.getLogger("gateway.run")
_REASON = "gateway user turn preemption"


def stamp_preemption_target(agent: Any, ctx: Any) -> None:
    """Record the turn context a soft preemption is aimed at, before ``interrupt()``."""
    agent._gateway_preempt_ctx = ctx


def settle_stale_preemption(agent: Any, ctx: Any) -> None:
    """A turn about to run on *agent* keeps a soft preemption only if it was aimed at this turn.

    The machine turn's finalizer clears interrupts before the gateway releases the slot, so a
    preemption landing in that window sits on the cached agent and would break the next (user)
    turn at its first iteration check with no API call. The stamp is always consumed.
    """
    target = getattr(agent, "_gateway_preempt_ctx", None)
    if hasattr(agent, "_gateway_preempt_ctx"):
        del agent._gateway_preempt_ctx
    from agent.interrupt_control import interrupt_issuer
    clear = getattr(agent, "clear_interrupt", None)
    if clear is not None and interrupt_issuer(agent) == "gateway_user_turn_preemption" and (
            ctx is None or target is not ctx):
        clear()


async def _wait_for_events(events: list[Any], timeout: float) -> bool:
    """Wait for the first real state event; True only when the bound expired with none set."""
    waits = [asyncio.create_task(event.wait()) for event in events if event is not None]
    if not waits:
        return False
    try:
        done, _ = await asyncio.wait(set(waits), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        return not done
    finally:
        for waiter in waits:
            waiter.cancel()
        await asyncio.gather(*waits, return_exceptions=True)

def _eligible_machine_waiter(runner: Any, event: Any, holder: Any) -> bool:
    """Keep relay, agent-origin, internal, and non-machine holders on queue semantics."""
    from gateway.response_filters import is_agent_origin_text
    if event is None or is_agent_origin_text(getattr(event, "text", None)):
        return False
    is_user_turn = getattr(runner, "_is_user_turn_event", None)
    if (not is_user_turn(event)) if callable(is_user_turn) else getattr(event, "internal", False):
        return False
    return bool(getattr(getattr(holder, "event", None), "internal", False))

async def _send_queued_ack(runner: Any, event: Any, quick_key: str) -> None:
    from gateway.run_turn_lease_wait import lease_wait_notice
    await lease_wait_notice(runner, quick_key, event)


async def preempt_machine_holder(runner: Any, event: Any, quick_key: str, holder: Any, timeout: float) -> None:
    """Yield an internal lease holder, waiting (bounded by ``timeout``) for publication."""
    from gateway.meeting_lane import busy_input_mode
    from gateway.run import _AGENT_PENDING_SENTINEL
    if not _eligible_machine_waiter(runner, event, holder) or await busy_input_mode(runner, event, quick_key) == "steer":
        return

    def live_agent() -> Any:
        state = runner._peek_session_state(holder.owner_key)
        turn = getattr(state, "turn", None)
        agent = getattr(turn, "agent", None)
        return state, turn, (None if agent is _AGENT_PENDING_SENTINEL else agent)

    def holds() -> bool:
        current = getattr(runner, "_current_session_run_generation", lambda _key: holder.generation)
        return (holder.lease.holder is holder and not holder.released
                and int(holder.generation) == int(current(holder.owner_key)))

    if not holds():
        return
    state, turn, agent = live_agent()
    if agent is None:
        if await _wait_for_events([getattr(turn, "agent_published_event", None), holder.released_event], timeout):
            await _send_queued_ack(runner, event, quick_key)
        if not holds():
            return
        state, turn, agent = live_agent()
    if agent is None or runner._agent_has_active_subagents(agent):
        return
    compression_check = getattr(runner, "_session_has_compression_in_flight", None)
    if callable(compression_check) and await compression_check(quick_key):
        return
    adapter = runner._delivery_adapter_for(event.source)
    _, turn, current = live_agent()
    if (adapter is None or not holds() or current is not agent
            or getattr(turn, "agent_published_generation", holder.generation) != holder.generation):
        return
    try:
        stamp_preemption_target(agent, getattr(turn, "ctx", None))
        agent.interrupt(None, tool_reason=_REASON)
    except Exception:
        logger.debug("Cold-path machine-turn preemption failed", exc_info=True)
        return
    if not getattr(event, "_gateway_busy_ack_sent", False):
        from agent.i18n import t
        from agent.notice_style import ContextNotice
        notice = ContextNotice(t("gateway.busy.ack", head=t("gateway.busy.interrupting_head"), detail="",
                                 tail=t("gateway.busy.interrupting_tail")))
        notice._temporary = True  # type: ignore[attr-defined]
        await runner._send_busy_ack_reply(event, adapter, notice)


async def preempt_queued_machine_turn(
    runner: Any, event: Any, source: Any, quick_key: str, state: Any, turn: Any, generation: int,
    running_agent: Any, running_event: Any, *, ack: bool, queued: Callable[[], bool],
) -> None:
    """Yield only after the adapter slot or durable FIFO owns the whole event."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    from gateway.run_turn_lease_wait import lease_wait_max_seconds
    adapter = runner._delivery_adapter_for(source)
    if adapter is None:
        return
    pending = running_agent is _AGENT_PENDING_SENTINEL

    def owns_target() -> bool:
        return (queued() and not runner._voice_cancelled(event)
                and runner._peek_session_state(quick_key) is state and state.turn is turn
                and turn.running_event() is running_event
                and int(runner._current_session_run_generation(quick_key)) == int(generation)
                and runner._human_preempts_autonomous_turn(event, state))

    def outcome(mode: str, subagents: bool = False, compression: bool = False) -> Any:
        return runner._BusySteerOutcome(
            effective_mode=mode, demoted_for_subagents=subagents, demoted_for_compression=compression,
            steered=False, redirected=False)

    if pending and await _wait_for_events([turn.agent_published_event, turn.turn_ended_event], lease_wait_max_seconds()):
        # Never published within the bound: behave exactly as plain queue mode (no interrupt, one ack).
        if ack and owns_target():
            await runner._busy_interrupt_and_ack(event, quick_key, adapter, state, running_agent, outcome("queue"))
        return

    def current() -> Any:
        """Return the published agent only while this exact turn still owns the slot."""
        agent = turn.agent
        if not owns_target() or agent is None or agent is _AGENT_PENDING_SENTINEL:
            return None
        if pending:
            return agent if (turn.agent_published_generation == generation
                             and turn.agent_published_agent is agent) else None
        return agent if agent is running_agent else None

    agent = current()
    if agent is None:
        return

    def should_ack() -> bool:
        return ack and (not runner._pending_event_audio_paths(event) or runner._busy_steer_ack_enabled(event, quick_key))

    # Even a soft interrupt signals tool workers. Wait off the receive path and
    # check ownership again after every await, including the compression probe.
    while True:
        compression = bool(await runner._session_has_compression_in_flight(quick_key))
        if current() is not agent or runner._draining or getattr(agent, "_interrupt_requested", False) is True:
            return
        subagents = bool(runner._agent_has_active_subagents(agent))
        if subagents or compression:
            if should_ack():
                await runner._busy_interrupt_and_ack(
                    event, quick_key, adapter, state, agent, outcome("queue", subagents, compression))
            return
        if getattr(agent, "_executing_tools", False) is not True:
            break
        while getattr(agent, "_executing_tools", False) is True:
            await asyncio.sleep(0.1)
            if current() is not agent or runner._draining or runner._agent_has_active_subagents(agent):
                return
    try:
        stamp_preemption_target(agent, getattr(turn, "ctx", None))
        agent.interrupt(None, tool_reason=_REASON)
    except Exception:
        logger.debug("Queued machine-turn preemption failed", exc_info=True)
        return
    if not should_ack():
        return
    preempted = outcome("interrupt")
    preempted.machine_preempted = True  # type: ignore[attr-defined]
    await runner._busy_interrupt_and_ack(event, quick_key, adapter, state, agent, preempted)


def schedule_machine_preemption(
    runner: Any, event: Any, source: Any, quick_key: str, state: Any, turn: Any, generation: int,
    running_agent: Any, *, admitted: bool = False, ack: bool = True,
) -> None:
    """Classic slots are already admitted. Durable rows must wait for commit.

    Never before the commit: the cut turn's drain claims the next FIFO head, and a person's row still
    in flight (a held writer, a slow capture) is not there yet, so the queued goal continuations
    behind the cut one would run first. Admission itself never waits on this.
    """
    running_event = turn.running_event()

    def launch(queued) -> asyncio.Task:
        task = asyncio.create_task(preempt_queued_machine_turn(
            runner, event, source, quick_key, state, turn, generation, running_agent, running_event,
            ack=ack, queued=queued))
        retain = getattr(runner, "_retain_background_task", None)
        if callable(retain):
            retain(task)
        else:
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        return task

    if admitted:
        adapter = runner._delivery_adapter_for(source)

        def in_fifo():
            head = getattr(adapter, '_pending_messages', {}).get(quick_key)
            target = getattr(event, '_hermes_absorbed_into', event)
            return target is head or any(item is target for item in (runner._overflow_queue(quick_key) or ()))

        launch(in_fifo)
        return
    event._preempt_on_admission = launch
