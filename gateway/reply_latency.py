"""Local receipt-to-delivery records, independent of opt-in shared telemetry.

Keep correlation on the event and its stream consumer, not the chat: multiple
threads and queued turns can be in flight on the same adapter at once.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from agent import turn_timing
from agent.turn_timing import TurnTiming
from gateway.platforms.event import turn_origin_for_event

logger = logging.getLogger(__name__)


@dataclass
class ReplyReceipt:
    identity: dict[str, Any]
    started: bool = False
    replied: bool = False
    visible: bool = False
    admitted: bool = False
    admitted_at: float | None = None
    last_delivery_at: float | None = None
    last_delivery_kind: str | None = None
    last_delivery_text: str = ""
    log_dir: Path | None = None
    timing: TurnTiming | None = None
    # A machine or eventless execution has no inbound of its own. It binds a carrier that logs
    # nothing, so its deliveries still reach human inputs folded into it (``join_running_turn``).
    carrier: bool = False
    joined_at: float | None = None  # set on a steered or redirected input when it joins a turn
    joined: list[ReplyReceipt] = field(default_factory=list)


_current: contextvars.ContextVar[ReplyReceipt | None] = contextvars.ContextVar(
    "gateway_reply_receipt", default=None)
_delivery_kind: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "gateway_reply_delivery_kind", default=None)
# Receipts whose first_reply is already logged, live or recovered. A recovery builds a fresh
# ReplyReceipt per outbox row, so this is the only thing stopping a second event for one input.
_ANSWERED: OrderedDict[str, None] = OrderedDict()
_ANSWERED_MAX = 4096


def _emit(receipt: ReplyReceipt, event: str, timestamp: float, **details: Any) -> None:
    if receipt.carrier:
        return
    try:
        if event in {"received", "agent_start", "first_reply"}:
            fields = ("profile", "platform", "chat_id", "thread_id", "turn_id", "message_id", "origin")
            logger.info("gateway_reply_latency %s", json.dumps(
                {**{key: receipt.identity[key] for key in fields}, "event": event, "timestamp": timestamp},
                separators=(",", ":"), sort_keys=True))
        from gateway.reply_latency_sink import emit, log_directory
        emit(receipt.log_dir or log_directory(),
             {**receipt.identity, "event": event, "timestamp": timestamp, **details}, time.time())
    except Exception:
        logger.debug("Could not emit reply latency record", exc_info=True)


_RELAY_HEADER_RE = re.compile(r"\[relay from=[^\s\]]+ receipt=[^\s\]]+(?: task=[^\s\]]+)?\]")

# Mirrors ~/.hermes/plugins/ask-tracking/capture.py.  Keep these local so the
# gateway remains usable without the optional plugin installed.
_AUTOMATION_PREFIXES = (
    "[System:", "[CONTEXT COMPACTION", "[Conversation Summary", "[PRIOR CONTEXT —",
    "[STILL IN PROGRESS —", "[GOAL WAKEUP", "[Goal wakeup", "[LOOP TICK", "[Loop tick",
    "[CRON", "[Cron", "[RELAY", "[Relay", "[Continuing toward your standing goal]",
    "[Process completed", "[Process failed", "[Background process", "[DELEGATION RESULT",
    "[ASYNC DELEGATION ", "[IMPORTANT:", "[System note", "[SYSTEM NOTE",
    "[INTERNAL NOTIFICATION", "[HERMES PROCESS NOTIFICATION", "[/loop", "[Loop wakeup",
    "Review the conversation above and consider saving to memory",
    "Review the conversation above and update the skill library",
)
_AUTOMATION_LINE_MARKERS = (
    "[relay from=", "[/HERMES PROCESS NOTIFICATION]", "[HERMES PROCESS NOTIFICATION",
    "[INTERNAL NOTIFICATION", "[System note:",
)
_AUTOMATION_KINDS = {
    "async_delegation", "async_delegation_complete", "automation", "background_review", "compaction",
    "context_summary", "cron", "delegation", "delegation_complete", "delegation_notification",
    "goal", "goal_wakeup", "internal", "internal_notification", "loop", "loop_tick", "notification",
    "process", "process_complete", "process_notification", "relay", "relay_delivery", "relay_fyi",
    "subagent", "system", "synthetic",
}


def is_genuine_user_message(event: Any) -> bool:
    """Return true only for a genuine human receipt eligible for reply latency tracking."""
    if event is None or bool(getattr(event, "internal", False)):
        return False
    if bool(getattr(getattr(event, "source", None), "is_bot", False)):
        return False
    # Recovery is not arrival. A legacy spool's ordering/flush time is not a receipt.
    if (getattr(event, "_hermes_recovered_followup", False)
            and getattr(event, "_attended_activity_received_at", None) is None):
        return False
    metadata = getattr(event, "metadata", None) or {}
    if not isinstance(metadata, Mapping):
        metadata = {}
    if any(bool(metadata.get(key)) for key in ("reaction", "is_reaction", "edited", "is_edit", "plain_edit")):
        return False
    kind_values = {
        str(metadata.get(key) or "").strip().lower().replace("-", "_")
        for key in ("display_kind", "event_type", "kind", "notification_type", "origin", "origin_type", "type")
    }
    if kind_values & _AUTOMATION_KINDS:
        return False
    text = str(getattr(event, "text", "") or "")
    if _RELAY_HEADER_RE.search(text):
        return False
    stripped = text.lstrip()
    if stripped.startswith(_AUTOMATION_PREFIXES):
        return False
    if any(line.lstrip().startswith(_AUTOMATION_LINE_MARKERS) for line in text.splitlines()):
        return False
    platform = getattr(getattr(event, "source", None), "platform", "")
    if str(getattr(platform, "value", platform) or "").lower() in {"automation", "cron", "goal_wakeup", "kanban", "subagent", "system"}:
        return False
    return True


def stamp_received(event: Any) -> float | None:
    """Preserve the arrival clock before admission, without logging unauthorized input."""
    if not is_genuine_user_message(event):
        return None
    stamp = getattr(event, "_attended_activity_received_at", None)
    if stamp is None:
        stamp = time.time()
        event._attended_activity_received_at = stamp
    return stamp


def record_received(event: Any) -> ReplyReceipt | None:
    """Log an admitted human receipt without letting diagnostics break intake."""
    if not is_genuine_user_message(event):
        return None
    receipt = getattr(event, "_reply_latency_receipt", None)
    if receipt is not None:
        return receipt
    stamp = stamp_received(event)
    try:
        from gateway.outbox import transport_id
        from gateway.reply_latency_sink import log_directory
        from hermes_cli.profiles import current_profile_name

        source = getattr(event, "source", None)
        if source is None:
            return None
        message_id = getattr(event, "message_id", None)
        thread_id = getattr(source, "thread_id", None)
        receipt = ReplyReceipt({
            # Reuse transport identity already known at receipt. An outbox admission/active
            # token assigned later cannot identify the original queue wait without a new ID.
            "turn_id": transport_id(event),
            "message_id": str(message_id) if message_id is not None else None,
            "platform": str(getattr(source.platform, "value", source.platform)),
            "origin": turn_origin_for_event(event),
            "profile": str(getattr(source, "profile", None) or current_profile_name("default")),
            "chat_id": str(source.chat_id),
            "thread_id": str(thread_id) if thread_id is not None else None,
            "receipt_id": getattr(event, "_reply_latency_receipt_id", None) or uuid.uuid4().hex,
        }, log_dir=log_directory())
        event._reply_latency_receipt_id = receipt.identity["receipt_id"]
        receipt.identity["inbound_key"] = [receipt.identity[name] for name in
                                           ("platform", "chat_id", "thread_id", "message_id")]
        receipt.identity["inbound_identity"] = [receipt.identity[name] for name in
            ("profile", "platform", "chat_id", "thread_id", "message_id")]
        event._reply_latency_receipt = receipt
        _emit(receipt, "received", stamp)
        return receipt
    except Exception:
        logger.debug("Could not build reply latency receipt", exc_info=True)
        return None


def _carrier(event: Any, source: Any) -> ReplyReceipt:
    source = getattr(event, "source", None) or source
    chat, thread = getattr(source, "chat_id", None), getattr(source, "thread_id", None)
    return ReplyReceipt({"chat_id": str(chat) if chat is not None else None,
                         "thread_id": str(thread) if thread is not None else None}, carrier=True)


def bind_agent_start(event: Any, source: Any = None) -> ReplyReceipt:
    """Bind the admitted event so newly constructed consumers retain its own receipt.

    A machine opener or event-less interrupt text has no attributable inbound message. It
    gets a fresh carrier rather than the parent receipt, so its text never answers the chain
    head, while a human input folded into it later is still answered by its deliveries.
    Returns the bound receipt, which the session's turn keeps for ``join_running_turn``.
    """
    receipt = record_received(event)
    if receipt is None:
        receipt = _carrier(event, source)
        if event is not None:
            event._reply_latency_receipt = receipt  # the outer final send reads it from the event
    _current.set(receipt)  # synthetic turns must clear an inherited human clock
    if not receipt.carrier and not receipt.started:
        receipt.started = True
        now = time.time()
        received = getattr(event, "_attended_activity_received_at", None) or now
        receipt.timing = TurnTiming(origin=received)
        receipt.timing.mark("received", received)
        if receipt.admitted_at is not None:
            receipt.timing.mark("admitted", receipt.admitted_at)
        receipt.timing.mark("agent_start", now)
        _emit(receipt, "agent_start", now)
    turn_timing.bind(receipt.timing)
    return receipt


def join_running_turn(receipt: ReplyReceipt | None, event: Any) -> None:
    """A steer or redirect folded *event* into the execution bound to *receipt*.

    That execution's later confirmed deliveries answer *event* too, each at its own transport
    clock. A delivery confirmed before the join never does. Telemetry only, so it never raises.
    """
    try:
        joined = record_received(event)
        if receipt is None or joined is None or joined is receipt or joined.started:
            return  # a repeated delivery callback joins once
        joined.started = True
        joined.joined_at = time.time()
        receipt.joined.append(joined)
        _emit(joined, "agent_start", joined.joined_at, start_kind="joined_turn")
    except Exception:
        logger.debug("Could not join reply latency receipt", exc_info=True)


def _owners(receipt: ReplyReceipt, stamp: float) -> tuple[ReplyReceipt, ...]:
    """The receipt plus every input that had joined it by *stamp*."""
    return (receipt, *(joined for joined in tuple(receipt.joined)
                       if joined.joined_at is not None and joined.joined_at <= stamp))


def record_admitted(event: Any) -> None:
    """The durable FIFO accepted this inbound, before it waits for execution."""
    receipt = record_received(event)
    if receipt is not None and not receipt.admitted:
        receipt.admitted = True
        receipt.admitted_at = time.time()
        _emit(receipt, "admitted", receipt.admitted_at)


def current_receipt() -> ReplyReceipt | None:
    return _current.get()


def record_coverage() -> None:
    """The existing gateway housekeeping tick attests idle instrumentation too."""
    from gateway.reply_latency_sink import emit, log_directory
    from hermes_cli.profiles import current_profile_name
    try:
        emit(log_directory(), {"event": "coverage", "timestamp": time.time(),
                              "profile": current_profile_name("default")}, time.time())
    except Exception:
        logger.debug("Could not emit reply latency coverage", exc_info=True)


def record_no_reply(event: Any) -> None:
    """Intentional silence ends a human input without inventing assistant text."""
    receipt = getattr(event, "_terminal_reply_latency_receipt",
                      getattr(event, "_reply_latency_receipt", None))
    if receipt is not None and not receipt.replied:
        now = time.time()
        _emit(receipt, "no_reply", now)
        emit_turn_timing(receipt, "no_reply", now)


def restore_receipt(receipt: ReplyReceipt | None) -> None:
    """Restore a recursive turn's parent without emitting another agent_start."""
    _current.set(receipt)
    turn_timing.bind(receipt.timing if receipt is not None else None)


@contextmanager
def delivery_scope(receipt: ReplyReceipt | None, kind: str):
    """Carry a turn's receipt into adapter chunk confirmations, including scheduled progress."""
    token, kind_token = _current.set(receipt), _delivery_kind.set(kind)
    try:
        yield
    finally:
        _delivery_kind.reset(kind_token)
        _current.reset(token)


def confirmed(result: Any) -> bool:
    raw = getattr(result, "raw_response", None)
    return (getattr(result, "success", False) is True
            and getattr(result, "deferred", False) is not True
            and not (isinstance(raw, dict) and raw.get("skipped")))


def _receipt_key(receipt: ReplyReceipt) -> str | None:
    key = receipt.identity.get("receipt_id")
    return key if isinstance(key, str) else None


def _mark_answered(receipt: ReplyReceipt) -> None:
    key = _receipt_key(receipt)
    if key is not None:
        _ANSWERED[key] = None
        while len(_ANSWERED) > _ANSWERED_MAX:
            _ANSWERED.popitem(last=False)


def record_first_reply(
    receipt: ReplyReceipt | None, text: str, result: Any = None, *, kind: str = "text_send",
) -> float | None:
    """Call only at a confirmed transport success, never a journal/optimistic mark."""
    if receipt is None or not text.strip() or (result is not None and not confirmed(result)):
        return
    raw = getattr(result, "raw_response", None)
    stamp = raw.get("reply_latency_confirmed_at", time.time()) if isinstance(raw, dict) else time.time()
    for owner in _owners(receipt, stamp):
        _record_delivery(owner, text, stamp, kind)
    return stamp


def _record_delivery(receipt: ReplyReceipt, text: str, stamp: float, kind: str) -> None:
    receipt.last_delivery_at, receipt.last_delivery_kind = stamp, kind
    receipt.last_delivery_text = text.strip()
    if not receipt.visible:
        receipt.visible = True
        _emit(receipt, "first_visible", stamp, delivery_kind=kind)
    if not receipt.replied and kind.startswith("text_") and _receipt_key(receipt) in _ANSWERED:
        receipt.replied = True  # a recovered reply already answered this input
    if not receipt.replied and kind.startswith("text_"):
        receipt.replied = True
        _mark_answered(receipt)
        if receipt.timing is not None:
            receipt.timing.mark("first_reply", stamp)
        _emit(receipt, "first_reply", stamp, delivery_kind=kind)


def _is_final_text(payload: dict[str, Any]) -> bool:
    """Only a final-class payload can be a first reply, never progress, notice or interim text."""
    from gateway.platforms.base import OUTBOUND_FINAL

    metadata = payload.get("metadata")
    return (payload.get("_outbound_class", OUTBOUND_FINAL) == OUTBOUND_FINAL
            and not (isinstance(metadata, dict) and metadata.get("_interim_send")))


def _payload_destination(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    metadata = payload.get("metadata")
    thread = payload.get("thread_id")
    if thread is None and isinstance(metadata, dict):
        thread = metadata.get("thread_id")
    chat = payload.get("chat_id")
    return (str(chat) if chat is not None else None, str(thread) if thread is not None else None)


def pending_reply_identity(kind: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The inbound a durable final-text send answers, while that input still has no first reply."""
    receipt = current_receipt()
    if (kind != "send" or receipt is None or receipt.carrier or receipt.replied
            or not (_delivery_kind.get() or "").startswith("text_")
            or _receipt_key(receipt) in _ANSWERED
            or not _is_final_text(payload)
            or _payload_destination(payload) != (receipt.identity["chat_id"], receipt.identity["thread_id"])):
        return None
    return dict(receipt.identity)


def record_recovered_reply(payload: dict[str, Any], result: Any) -> None:
    """A redelivered text counts as the first reply of the input it answers, at redelivery time.

    Once-per-input is process-local on purpose. Across a restart a repeat is possible but
    harmless: readers keep the earliest ``first_reply`` per inbound identity.
    """
    identity, text = payload.get("_reply_identity"), payload.get("content")
    if isinstance(identity, dict) and isinstance(text, str) and _is_final_text(payload):
        if identity.get("receipt_id") in _ANSWERED:
            return
        try:
            record_first_reply(ReplyReceipt(identity, log_dir=None), text, result)
        except Exception:
            logger.debug("Could not record recovered first reply", exc_info=True)


def record_transport_reply(text: str, *, chat_id: str, thread_id: Any = None) -> float | None:
    """Only adapters call this, immediately after an actual API confirmation."""
    receipt, kind = current_receipt(), _delivery_kind.get()
    thread = str(thread_id) if thread_id is not None else None
    if (receipt is None or kind is None or str(chat_id) != receipt.identity["chat_id"]
            or thread != receipt.identity["thread_id"]):
        return None
    return record_first_reply(receipt, text, kind=kind)


def transport_confirmed(text: str, result: Any, *, chat_id: str, thread_id: Any = None) -> Any:
    """Attach the API clock before adapter bookkeeping or an outbox commit can delay return."""
    stamp = record_transport_reply(text, chat_id=chat_id, thread_id=thread_id)
    if stamp is not None:
        result.raw_response = {**(result.raw_response or {}), "reply_latency_confirmed_at": stamp}
    return result


def record_final_reply(receipt: ReplyReceipt | None, text: str, result: Any, *, kind="text_send") -> None:
    stamp = record_first_reply(receipt, text, result, kind=kind)
    if stamp is not None:
        for owner in _owners(receipt, stamp):
            _emit(owner, "final_delivery", stamp, delivery_kind=kind)
        emit_turn_timing(receipt, "final_delivery", stamp)


def mark_send_enqueued(receipt: ReplyReceipt | None) -> None:
    """The final text is handed to the transport; its acknowledgement is ``final_delivery``."""
    if receipt is not None and receipt.timing is not None:
        receipt.timing.mark("send_enqueue")


def emit_turn_timing(receipt: ReplyReceipt | None, end: str, stamp: float) -> None:
    """One ``gateway_turn_timing`` line per turn, through the queued gateway log."""
    if receipt is None or receipt.timing is None or receipt.timing.emitted:
        return
    timing = receipt.timing
    timing.emitted = True
    timing.mark(end, stamp)
    try:
        fields = ("profile", "platform", "chat_id", "thread_id", "message_id")
        logger.info("gateway_turn_timing %s", json.dumps(
            {**{key: receipt.identity[key] for key in fields}, **timing.summary()},
            separators=(",", ":"), sort_keys=True))
    except Exception:
        logger.debug("Could not emit turn timing", exc_info=True)


def record_stream_final(receipt: ReplyReceipt | None, text: str) -> None:
    """Seal with the last real transport clock, never the optimistic delivered flag's clock."""
    if (receipt is not None and receipt.last_delivery_at is not None
            and (receipt.last_delivery_kind or "").startswith("text_")
            and text.strip() and receipt.last_delivery_text == text.strip()):
        for owner in _owners(receipt, receipt.last_delivery_at):
            _emit(owner, "final_delivery", receipt.last_delivery_at,
                  delivery_kind=receipt.last_delivery_kind)
        emit_turn_timing(receipt, "final_delivery", receipt.last_delivery_at)
