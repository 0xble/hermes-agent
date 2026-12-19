"""Ledger admission for payloads safely unsent by cron's standalone fallback."""
from __future__ import annotations

import functools
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cron.scheduler_delivery import _TargetDelivery

logger = logging.getLogger("cron.scheduler")
_PRE_SEND_LIVE_REJECTIONS = frozenset({"Not connected"})


def queue_for_live_reconnect(
    t: _TargetDelivery, content: str, media_files: list, delivery_errors: list,
    *, copy_blocks: list[str] | None = None, in_flight: bool = False,
) -> bool:
    """Hand a payload the live lane rejected as reconnect-only (``send_path_degraded``) and the
    standalone lane then failed to send to the delivery ledger, as a failed reconnect-only row
    owned by the adapter that rejected it: the post-reconnect sweep redelivers it (#125363). Only
    reached after standalone failed, so nothing was sent and a replay cannot duplicate. The ledger
    carries text only; dropped attachments are reported."""
    queued = False
    try:
        from hermes_cli import profiles
        from gateway.delivery_ledger import (
            compute_obligation_id, is_reconnect_only, ledger_enabled, mark_failed, record_obligation)
        if not (is_reconnect_only(t.live_error)
                or (t.live_retryable is True and t.live_error in _PRE_SEND_LIVE_REJECTIONS)) or not ledger_enabled():
            return False
        session_key = f"cron:{t.platform_name}:{t.chat_id}" + (f":{t.thread_id}" if t.thread_id else "")
        job_ref = f"job:{t.job.get('id', '?')}"
        # Recurring jobs can produce identical messages before a single reconnect.
        if execution_id := t.job.get("execution_id"):
            job_ref += f":execution:{execution_id}"
        # One row per logical message, so a replay that lands some and fails one retries only
        # that one. Copy rows keep their markers so replay re-extracts and sends them plain.
        rows = [(job_ref, content)] if content else []
        from gateway.copy_blocks import wrap_copy_block
        rows += [(f"{job_ref}#copy{index}", wrap_copy_block(block))
                 for index, block in enumerate(copy_blocks or [])]
        for message_ref, queued_content in rows:
            obligation_id = compute_obligation_id(session_key, message_ref, queued_content)
            record_obligation(
                obligation_id=obligation_id, session_key=session_key, platform=t.platform_name,
                chat_id=str(t.chat_id), thread_id=t.thread_id, content=queued_content,
                routing_metadata={"profile": profiles.get_active_profile_name()},
                adapter_profile=getattr(getattr(t.transport, "adapter", None), "_owner_profile", None))
            queued = True
            mark_failed(obligation_id, str(t.live_error))
    except Exception:
        logger.warning("Job '%s': could not queue %s for post-reconnect redelivery",
                       t.job.get("id"), t.where, exc_info=True)
        return queued
    # Cron runs off the gateway loop, so wake the in-process drain when available. The rows are
    # already durable, so a failed wake-up only delays redelivery to the post-reconnect sweep.
    try:
        adapter = getattr(t.transport, "adapter", None)
        schedule = getattr(getattr(adapter, "gateway_runner", None), "_schedule_flood_redelivery", None)
        loop = getattr(t, "loop", None)
        if callable(schedule) and loop is not None:
            loop.call_soon_threadsafe(
                functools.partial(schedule, t.platform_name,
                                  profile=getattr(adapter, "_owner_profile", None)))
    except Exception:
        logger.warning("Job '%s': queued %s but could not wake the redelivery drain",
                       t.job.get("id"), t.where, exc_info=True)
    row_count = len(rows)
    from gateway.delivery_ledger import is_reconnect_only
    if is_reconnect_only(t.live_error):
        row_label = "row" if row_count == 1 else "rows"
        note = f"queued {row_count} delivery {row_label} for {t.where} for redelivery once the live adapter reconnects"
    elif row_count == 1 and content:
        note = f"queued text for {t.where} for redelivery once the live adapter reconnects"
    else:
        row_label = "row" if row_count == 1 else "rows"
        note = f"queued {row_count} delivery {row_label} for {t.where} for redelivery once the live adapter reconnects"
    if media_files:
        note += f" ({len(media_files)} attachment(s) not queued)"
    elif rows and not in_flight:
        # Every unsent byte is in the ledger, which redelivers it: a deferral, not a lost result.
        # A part that timed out mid-send is neither queued nor known delivered, so it still alerts.
        t.job.setdefault("_delivery_deferred_targets", []).append(t.where)
    logger.warning("Job '%s': %s", t.job.get("id"), note)
    delivery_errors.append(note)
    return queued
