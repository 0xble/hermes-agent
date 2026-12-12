"""Own editable status messages and their cleanup for one gateway turn."""

import asyncio
import inspect
import logging
import uuid
from collections import defaultdict
from contextlib import contextmanager
from types import SimpleNamespace

logger = logging.getLogger("gateway.run")


def card_ids(result):
    """Collect confirmed IDs, including the visible prefix of a failed split send."""
    if result is None:
        return []
    raw = getattr(result, "raw_response", None)
    raw = raw if isinstance(raw, dict) else {}
    ids = [*(raw.get("message_ids") or ()), *(raw.get("delivered_message_ids") or ()),
           *(getattr(result, "continuation_message_ids", None) or ()), getattr(result, "message_id", None),
           *(raw.get("continuation_message_ids") or ()), raw.get("last_message_id")]
    return list(dict.fromkeys(str(mid) for mid in ids if isinstance(mid, (str, int)) and mid))


def _skip_reason(ctx, result, ids):
    if not ctx._cleanup_progress:
        return "cleanup_off"
    if ids:
        return ""
    if result is None:
        return "no_result"
    raw = getattr(result, "raw_response", None)
    if isinstance(raw, dict) and raw.get("skipped"):
        return "provider_skipped"
    if getattr(result, "deferred", False):
        return "deferred_to_outbox"
    return "no_message_id" if getattr(result, "success", False) else "send_failed"


def log_card_send(ctx, event_type, result, outcome, reason, ids=()):
    """One line per card send, so a card left in the chat can be traced to what happened to its id.

    Diagnostics must never break the send they describe, so turn identity is read leniently.
    """
    logger.info(
        "Progress card send: session=%s generation=%s event=%s success=%s message_id=%s outcome=%s reason=%s message_ids=%s",
        getattr(ctx, "session_key", None), getattr(ctx, "run_generation", None), event_type,
        None if result is None else bool(getattr(result, "success", False)),
        getattr(result, "message_id", None), outcome, reason or "-", ",".join(ids) or "-",
    )


@contextmanager
def observe_card_send(ctx, event_type, *, adapter=None, edited_id=None):
    """Record a send that never returns a receipt without changing its exception.

    A split edit interrupted after some continuations landed carries their ids on the exception
    (``delivered_message_ids``), so cleanup still owns those messages.
    """
    try:
        yield
    except (asyncio.CancelledError, Exception) as exc:
        ids = tuple(getattr(exc, "delivered_message_ids", None) or ())
        reason = "cancelled_in_flight" if isinstance(exc, asyncio.CancelledError) else type(exc).__name__
        if ids:
            partial = SimpleNamespace(success=False, message_id=None, raw_response={"delivered_message_ids": ids})
            track_progress_card(ctx, partial, event_type, adapter=adapter, edited_id=edited_id)
        else:
            log_card_send(ctx, event_type, None, "skipped", reason)
        raise


def track_progress_card(ctx, result, event_type, *, adapter=None, edited_id=None):
    """Remember a delivered progress/status card for end-of-turn cleanup and log its outcome."""
    ids = [mid for mid in card_ids(result) if mid != edited_id]
    if edited_id is not None and not ids:
        return  # An in-place edit is not a new card send.
    delivery = getattr(ctx, "_status_delivery", None)
    if delivery is not None and adapter is not None:
        delivery.track(result, adapter, event_type, ids=ids)
        return
    reason = _skip_reason(ctx, result, ids)
    if not reason:
        for mid in ids:
            if mid not in ctx._cleanup_msg_ids:
                ctx.track_cleanup_id(mid)
    log_card_send(ctx, event_type, result, "skipped" if reason else "tracked", reason, ids)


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

    def track(self, result, adapter, event_type="status", *, ids=None):
        ids = card_ids(result) if ids is None else ids
        reason = _skip_reason(self.ctx, result, ids)
        if reason:
            log_card_send(self.ctx, event_type, result, "skipped", reason, ids)
            return
        if self.cleaned:
            # Final delivery already drained the turn. Keep transport waits off the sender.
            task = asyncio.create_task(self._delete_late_cards(result, adapter, event_type, ids))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
            return
        for mid in ids:
            self.owners[mid] = adapter
            if mid not in self.ctx._cleanup_msg_ids:
                self.ctx.track_cleanup_id(mid)
        log_card_send(self.ctx, event_type, result, "tracked", "", ids)

    async def _delete_late_cards(self, result, adapter, event_type, ids):
        chat_id = self.ctx.source.chat_id

        async def delete(mid):
            try:
                deleted = await asyncio.wait_for(adapter.delete_message(chat_id, mid), 5)
                return "" if deleted else "delete_refused"
            except Exception as exc:  # health: allow BLE001 -- record each failure in the send outcome
                return type(exc).__name__

        async def delete_all():
            # A long split spends one batch request, like the end-of-turn cleanup, not one per id.
            batch_delete = getattr(adapter, "delete_messages", None)
            if len(ids) > 1 and inspect.iscoroutinefunction(batch_delete):
                try:
                    outcome = await asyncio.wait_for(batch_delete(chat_id, list(ids)), 5)
                except Exception as exc:  # health: allow BLE001 -- record each failure in the send outcome
                    return [type(exc).__name__] * len(ids)
                return ["" if outcome.get(str(mid)) or outcome.get(mid) else "delete_refused" for mid in ids]
            return await asyncio.gather(*(delete(mid) for mid in ids))

        reason = "delete_cancelled"
        try:
            failures = await delete_all()
            reason = ",".join(f"{mid}:{why}" for mid, why in zip(ids, failures) if why)
            if len(ids) == 1:
                reason = failures[0]
        finally:
            outcome = "cleaned-late-delete-failed" if reason else "cleaned-late-deleted"
            log_card_send(self.ctx, event_type, result, outcome, reason, ids)

    async def send(self, adapter, chat_id, event_type, content, metadata):
        async with self.locks[event_type]:
            if not self.live(adapter):
                log_card_send(self.ctx, event_type, None, "skipped", "not_live")
                return
            # The token prevents a later turn reusing an earlier turn's editable bubble.
            # Thread identity additionally partitions the adapter's status cache.
            receipt = getattr(self.ctx, "_reply_latency_receipt", None)
            with observe_card_send(self.ctx, event_type):
                result = await send_scoped_status(
                    receipt, adapter, chat_id, f"{self.token}:{event_type}", content,
                    dict(metadata) if metadata else None,
                )

            self.track(result, adapter, event_type)
            return result
