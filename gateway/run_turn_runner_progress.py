"""Typed tool-progress classification and per-turn send acceptance."""

from typing import Any

from gateway.platforms.base import OUTBOUND_PROGRESS, OUTBOUND_TOOL_PROGRESS, SendResult, outbound_class


class _ToolProgressLine(str):
    """A real tool-call event, kept distinct from cosmetic thinking text."""


async def send_progress_text(state: Any, ctx: Any, text: str) -> SendResult:
    """Protect only the first accepted tool send, including durable or partial acceptance."""
    kind = (OUTBOUND_TOOL_PROGRESS if isinstance(text, _ToolProgressLine)
            and not state.tool_progress_sent else OUTBOUND_PROGRESS)
    from gateway.reply_latency import delivery_scope, record_first_reply
    receipt = getattr(ctx, "_reply_latency_receipt", None)
    with outbound_class(kind), delivery_scope(receipt, "progress_send"):
        result = await state.adapter.send(
            chat_id=ctx.source.chat_id, content=text, reply_to=ctx._progress_reply_to, metadata=ctx._progress_metadata,
        )
    record_first_reply(receipt, text, result, kind="progress_send")
    if kind == OUTBOUND_TOOL_PROGRESS and (result.success or (result.raw_response or {}).get("partial_overflow")):
        state.tool_progress_sent = True
    return result


async def edit_progress_message(state: Any, ctx: Any, message_id: str, content: str) -> SendResult:
    kwargs = {"chat_id": ctx.source.chat_id, "message_id": message_id, "content": content}
    if getattr(state.adapter, "REQUIRES_EDIT_FINALIZE", False):
        kwargs["finalize"] = True
    if state._edit_accepts_metadata:
        kwargs["metadata"] = ctx._progress_metadata
    from gateway.reply_latency import delivery_scope, record_first_reply
    receipt = getattr(ctx, "_reply_latency_receipt", None)
    with outbound_class(OUTBOUND_PROGRESS), delivery_scope(receipt, "progress_edit"):
        result = await state.adapter.edit_message(**kwargs)
    record_first_reply(receipt, content, result, kind="progress_edit")
    if result.success and not (result.raw_response or {}).get("skipped"):
        state.retry_wait = 0.0
    if (result.raw_response or {}).get("skipped"):
        state.skipped_edits += 1
    return result
