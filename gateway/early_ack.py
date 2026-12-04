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


def arm_early_ack(runner: Any, event: Any, session_key: str, run_generation: int | None) -> asyncio.Task | None:
    """Schedule the acknowledgement for a bound human turn; the caller cancels it when the turn ends."""
    receipt = getattr(event, "_reply_latency_receipt", None)
    if (receipt is None or receipt.started_at is None or receipt.early_ack_sent
            or receipt.identity.get("origin") != "user"):
        return None
    from gateway.bot_peer_notices import automatic_notices_allowed
    if not automatic_notices_allowed(getattr(event, "source", None)):
        return None
    return asyncio.create_task(_ack_when_quiet(runner, event, receipt, session_key, run_generation))


async def cancel_early_ack(task: asyncio.Task | None) -> None:
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        if (current := asyncio.current_task()) is not None and current.cancelling():
            raise
    except Exception:
        logger.debug("Early acknowledgement task failed", exc_info=True)


def _enabled(platform: Any) -> bool:
    from gateway.display_config import resolve_display_setting
    from gateway.run import _load_gateway_config, _platform_config_key
    return bool(resolve_display_setting(_load_gateway_config(), _platform_config_key(platform), "early_ack", True))


def _still_owns_turn(runner: Any, receipt: Any, session_key: str, run_generation: int | None) -> bool:
    if receipt.visible or receipt.early_ack_sent:
        return False
    # A drain or restart notice already told the chat what is happening.
    if getattr(runner, "_draining", False) or getattr(runner, "_restart_requested", False):
        return False
    if not runner._is_session_running(session_key):
        return False
    return run_generation is None or runner._is_session_run_current(session_key, run_generation)


async def _wait_until(deadline: float) -> None:
    await asyncio.sleep(max(0.0, deadline - time.time()))


async def _ack_when_quiet(runner: Any, event: Any, receipt: Any, session_key: str,
                          run_generation: int | None) -> None:
    await _wait_until(receipt.started_at + EARLY_ACK_SECONDS)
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
    try:
        with outbound_class(OUTBOUND_NOTICE), delivery_scope(receipt, _DELIVERY_KIND):
            result = await adapter.send(source.chat_id, text, reply_to=runner._busy_reply_to(event, anchor),
                                        metadata=metadata)
        record_first_reply(receipt, text, result, kind=_DELIVERY_KIND)
        logger.info("Sent early acknowledgement for session %s after %.0fs",
                    session_key, time.time() - receipt.started_at)
    except asyncio.CancelledError:
        raise
    except Exception:
        # A notice must never fail or cancel the user's turn. The attempt remains consumed so
        # a flaky transport cannot produce duplicate acknowledgements later.
        logger.debug("Early acknowledgement delivery failed for session %s", session_key, exc_info=True)
