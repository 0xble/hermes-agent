"""One short acknowledgement when a person's turn has shown nothing 30 s after it started.

The clock is the turn's own reply-latency receipt: it exists only for genuine human input
(cron, relay, Kanban, process and other synthetic turns never get one), it records the
``agent_start`` instant, and it flips ``visible`` on the first confirmed send of any kind.
A turn that has already posted text or progress, or that has ended, stopped or been
superseded, gets nothing. The periodic ``long_running_notifications`` heartbeat is a different
contract: it starts after turn setup, repeats, and reads as a status card.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

EARLY_ACK_SECONDS = 30.0
_DELIVERY_KIND = "ack_send"


def arm_early_ack(runner: Any, event: Any, session_key: str, run_generation: int | None) -> None:
    """Schedule the acknowledgement on the turn's receipt, not the shared session slot."""
    from gateway.reply_latency import current_receipt

    receipt = current_receipt()
    if (receipt is None or receipt.started_at is None or receipt.visible or receipt.early_ack_sent
            or receipt.early_ack_task is not None
            or receipt.identity.get("origin") != "user"):
        return
    from gateway.bot_peer_notices import automatic_notices_allowed
    from gateway.config import Platform
    source = getattr(event, "source", None)
    # A local viewer's adapter reports success without showing anything, which would log an
    # acknowledgement nobody saw as the turn's first visible message.
    if getattr(source, "platform", None) == Platform.LOCAL or not automatic_notices_allowed(source):
        return
    # Convert the wall-clock start to a delay once, so a clock step cannot move the deadline.
    delay = max(0.0, receipt.started_at + EARLY_ACK_SECONDS - time.time())
    task = asyncio.create_task(_ack_when_quiet(runner, event, receipt, session_key, run_generation, delay))
    retain = getattr(runner, "_retain_background_task", None)
    receipt.early_ack_task = retain(task) if callable(retain) else task


def cancel_early_ack(receipt: Any) -> None:
    """End a receipt's timer without putting optional I/O on the turn's unwind path."""
    if receipt is not None and receipt.early_ack_task is not None:
        receipt.early_ack_task.cancel()
        receipt.early_ack_task = None


def _enabled(platform: Any) -> bool:
    from gateway.display_config import resolve_display_setting
    from gateway.run import _load_gateway_config, _platform_config_key
    return bool(resolve_display_setting(_load_gateway_config(), _platform_config_key(platform), "early_ack", True))


async def _wait(delay: float) -> None:
    await asyncio.sleep(delay)


def _still_owns_turn(runner: Any, receipt: Any, session_key: str, run_generation: int | None) -> bool:
    # An answer or question already on its way counts: the ack must not land right after it.
    if receipt.visible or receipt.early_ack_sent or receipt.sends_in_flight:
        return False
    # A drain or restart notice already told the chat what is happening.
    if getattr(runner, "_draining", False) or getattr(runner, "_restart_requested", False):
        return False
    if not runner._is_session_running(session_key):
        return False
    return run_generation is None or runner._is_session_run_current(session_key, run_generation)


async def _ack_when_quiet(runner: Any, event: Any, receipt: Any, session_key: str,
                          run_generation: int | None, delay: float) -> None:
    try:
        await _wait(delay)
        await _send_if_quiet(runner, event, receipt, session_key, run_generation)
    except Exception:
        # Fail open even if notice preparation fails before reaching the adapter.
        logger.debug("Early acknowledgement failed for session %s", session_key, exc_info=True)


async def _send_if_quiet(runner: Any, event: Any, receipt: Any, session_key: str,
                         run_generation: int | None) -> None:
    source = event.source
    if not _still_owns_turn(runner, receipt, session_key, run_generation):
        return
    if not await asyncio.to_thread(_enabled, source.platform):
        return
    adapter = runner._delivery_adapter_for(source)
    if adapter is None or not _still_owns_turn(runner, receipt, session_key, run_generation):
        return
    from agent.i18n import t
    from gateway.platforms.base import OUTBOUND_NOTICE, outbound_class
    from gateway.reply_latency import delivery_scope, record_first_reply
    from gateway.run import _interim_metadata, _non_conversational_metadata

    text = t("gateway.progress.early_ack")
    anchor = runner._reply_anchor_for_event(event)
    # Interim: a stream-is-the-message adapter must not seal the turn's stream with this line.
    metadata = _interim_metadata(_non_conversational_metadata(
        runner._thread_metadata_for_source(source, anchor), platform=source.platform))
    receipt.early_ack_sent = True  # one attempt per turn, even when the send fails
    with outbound_class(OUTBOUND_NOTICE), delivery_scope(receipt, _DELIVERY_KIND):
        result = await adapter.send(source.chat_id, text, reply_to=runner._busy_reply_to(event, anchor),
                                    metadata=metadata)
    if record_first_reply(receipt, text, result, kind=_DELIVERY_KIND) is None:
        logger.debug("Early acknowledgement was not confirmed for session %s", session_key)
