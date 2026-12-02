"""Own editable status messages and their cleanup for one gateway turn."""

import asyncio
import logging
import uuid
from collections import defaultdict
from contextlib import suppress

logger = logging.getLogger("gateway.run")


def card_ids(ctx, result):
    """The message ids a progress/status send leaves in the chat, or why it left none to clean up.

    A split send reports its last chunk as ``message_id`` and the earlier ones in
    ``continuation_message_ids``: every one is a card the turn must delete.
    """
    if not ctx._cleanup_progress:
        return [], "cleanup_off"
    if result is None:
        return [], "no_result"
    raw = getattr(result, "raw_response", None)
    ids = [str(i) for i in (*(getattr(result, "continuation_message_ids", None) or ()),
                            getattr(result, "message_id", None)) if i]
    if ids:
        return list(dict.fromkeys(ids)), ""
    if not getattr(result, "success", False):
        return [], "send_failed"
    if isinstance(raw, dict) and raw.get("skipped"):
        return [], "provider_skipped"
    return [], "deferred_to_outbox" if getattr(result, "deferred", False) else "no_message_id"


def log_card_send(ctx, event_type, result, outcome, reason):
    """One line per card send, so a card left in the chat can be traced to what happened to its id."""
    logger.info(
        "Progress card send: session=%s generation=%s event=%s success=%s message_id=%s outcome=%s reason=%s error=%.120s",
        ctx.session_key, ctx.run_generation, event_type,
        None if result is None else bool(getattr(result, "success", False)),
        getattr(result, "message_id", None), outcome, reason or "-", getattr(result, "error", None) or "-",
    )


def track_progress_card(ctx, result, event_type):
    """Remember a delivered progress/status card for end-of-turn cleanup and log its outcome."""
    ids, reason = card_ids(ctx, result)
    for mid in ids:
        ctx.track_cleanup_id(mid)
    log_card_send(ctx, event_type, result, "tracked" if ids else "skipped", reason)


async def send_scoped_status(receipt, adapter, chat_id, event_type, content, metadata):
    """Keep worker callbacks and owned status cards on the same confirmation scope."""
    from gateway.run import _send_or_update_status_coro
    from gateway.reply_latency import delivery_scope, record_first_reply

    with delivery_scope(receipt, "progress_send"):
        result = await _send_or_update_status_coro(adapter, chat_id, event_type, content, metadata)
    record_first_reply(receipt, content, result, kind="progress_send")
    return result


class StatusDelivery:
    """Fence status updates to their originating turn, topic and transport."""

    def __init__(self, ctx, current_adapter):
        self.ctx = ctx
        self.current_adapter = current_adapter
        self.token = uuid.uuid4().hex
        self.closed = False
        self.cleaned = False
        self.owners = {}
        self.tasks = set()
        self.locks = defaultdict(asyncio.Lock)

    def live(self, adapter):
        return not self.closed and self.ctx._run_still_current() and self.current_adapter() is adapter

    def track(self, result, adapter, event_type="status"):
        ids, reason = card_ids(self.ctx, result)
        for mid in ids:
            if self.cleaned:
                # The transport accepted the send but the final was delivered before its receipt.
                task = asyncio.create_task(self.delete(adapter, mid))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            else:
                self.owners[mid] = adapter
                self.ctx.track_cleanup_id(mid)
        outcome = ("cleaned-late-deleted" if self.cleaned else "tracked") if ids else "skipped"
        log_card_send(self.ctx, event_type, result, outcome, reason)

    async def delete(self, adapter, mid):
        with suppress(Exception):
            await asyncio.wait_for(adapter.delete_message(self.ctx.source.chat_id, mid), 5)

    async def send(self, adapter, chat_id, event_type, content, metadata):
        async with self.locks[event_type]:
            if not self.live(adapter):
                log_card_send(self.ctx, event_type, None, "skipped", "not_live")
                return
            # The token prevents a later turn reusing an earlier turn's editable bubble.
            # Thread identity additionally partitions the adapter's status cache.
            receipt = getattr(self.ctx, "_reply_latency_receipt", None)
            result = await send_scoped_status(
                receipt, adapter, chat_id, f"{self.token}:{event_type}", content,
                dict(metadata) if metadata else None,
            )
            self.track(result, adapter, event_type)
            return result
