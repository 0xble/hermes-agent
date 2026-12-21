"""Cancellation settlement for runtime delivery-ledger claims."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable
from contextlib import nullcontext
from typing import Optional, TypeVar

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.relay.obligation_replay import record_delivered, relay_refused_before_sending, send_relay_obligation
from gateway.run_shutdown import _log_suppressed

logger = logging.getLogger("gateway.run")

_T = TypeVar("_T")


def _recovered_reply_route(row: dict) -> dict:
    """Recovered text stays in its original thread; Telegram never falls back to the DM root."""
    if not row.get("thread_id"):
        return {}
    route = {"thread_id": row["thread_id"]}
    if row["platform"] == Platform.TELEGRAM.value:
        route["telegram_require_original_topic"] = True
    return route


async def _send_recovered(send, row):
    if row and (row.get("session_key") or "").startswith("cron:"):
        from functools import partial
        from gateway.inbound_reply_context import record_replayed_cron, recording_cron_delivery
        return await recording_cron_delivery(send, partial(record_replayed_cron, row))
    return await send


async def send_obligation_payloads(adapter, chat_id: str, payloads: list, obligation_id: str, *, row=None):
    """Preserve any root fallback across copy parts, but return a later refusal verbatim."""
    result = None
    fallback_result = None
    for payload, metadata in payloads:
        try:
            result = await _send_recovered(adapter.send(chat_id=chat_id, content=payload, metadata=metadata), row)
        except Exception as send_err:
            logger.warning("obligation %s: redelivery send raised: %s", obligation_id, send_err, exc_info=True)
            return None
        if result is None or not getattr(result, "success", False):
            return result
        raw = getattr(result, "raw_response", None)
        if isinstance(raw, dict) and raw.get("thread_fallback"):
            fallback_result = result
    return fallback_result or result


async def _settle_redelivery(adapter, row, result, note_event, relayed):
    """Retry relay acknowledgement writes without resending. Native sends retain root-fallback metadata."""
    if relayed:
        await record_delivered(row["obligation_id"])
    else:
        from gateway.delivery_ledger import mark_delivered
        await asyncio.to_thread(mark_delivered, row["obligation_id"], result)
    if note_event is not None:
        reconcile = getattr(adapter, "_reconcile_restart_note_after_delivery", None)
        if callable(reconcile):
            try:
                await reconcile(note_event, row["session_key"])
            except Exception:
                logger.debug(
                    "Recovered obligation %s: restart-note reconciliation failed",
                    row["obligation_id"], exc_info=True,
                )


class RuntimeDeliverySettlement:
    """Defer teardown cancellation until the same claim/send/refund operation settles.

    Adapted from NousResearch/hermes-agent#107135 without its older runner. A DB
    thread may commit after its awaiting task is cancelled: never restart that
    operation, or a repeated refund could alter a successor's newer claim.
    """

    def __init__(self) -> None:
        self.cancelled = False
        self.blocked_chats: dict = {}

    async def wait(self, operation: Awaitable[_T]) -> _T:
        task = asyncio.ensure_future(operation)
        while True:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                self.cancelled = True


async def _retire_legacy_supervisor_obligation(row) -> bool:
    """Supervisor check-ins are retired. A row they left owes no delivery, so abandon it with a log."""
    if not row.get("supervisor_checkin"):
        return False
    logger.warning("Abandoning retired supervisor check-in delivery obligation %s", row["obligation_id"])
    from gateway.delivery_ledger import abandon_obligation
    await asyncio.to_thread(abandon_obligation, row["obligation_id"], "supervisor_checkin_retired")
    return True


class RuntimeDeliveryRecoveryMixin:
    """Runtime reconnect sweep and settlement methods for GatewayRunner."""

    def _crash_left_reply(
        self, history: list, started: float, origin, *, silence_decision=None, active_token=None,
    ) -> Optional[str]:
        """What a crash-left turn owes, judged as live delivery would have: ``None`` when it never
        persisted a final reply after *started*; ``""`` when nothing would have been presented (a
        silence marker on a machinery turn or on a turn the adapter reported as not addressed to the
        bot, a muted diagnostic wake or an unowed failed-turn boundary); otherwise the text to
        send, with any other bare silence marker replaced by the same notice the live path sends."""
        from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND
        from gateway.platforms.base import _strip_media_directives
        from gateway.response_filters import (
            failed_turn_reply_owed, is_intentional_silence_response, is_machinery_display_kind, silence_allowed,
            strip_trailing_silence_marker,
        )
        from gateway.run import _sanitize_gateway_final_response
        from gateway.run_turn import _unexpected_silence_reply
        from gateway.warning_notifications import diagnostic_turn_muted
        from hermes_cli.timefmt import coerce_epoch
        from session_rules.turns import is_interrupted_fragment
        visible = [m for m in history if m.get("role") not in ("session_meta", "system")]
        last = visible[-1] if visible else {}
        if (last.get("role") != "assistant" or last.get("tool_calls") or not isinstance(last.get("content"), str)
                or is_interrupted_fragment(last) or (coerce_epoch(last.get("timestamp")) or 0) <= started):
            return None
        prompt = next((m for m in reversed(visible) if m.get("role") == "user"), {})
        expected = (prompt.get("display_metadata") or {}).get("reply_expected")
        if last.get("display_kind") == FAILED_TURN_DISPLAY_KIND and not failed_turn_reply_owed(
            prompt.get("display_kind"), expected,
        ):
            return ""  # Leave the boundary in the transcript, but don't resume or redeliver it.
        if is_machinery_display_kind(prompt.get("display_kind")):
            try:  # the owning profile's display policy, as the adapter reads it at delivery
                scope = self._media_delivery_scope_for_source(origin)
            except Exception:
                logger.debug("Crash-left reply: no routed scope for %s", origin.chat_id, exc_info=True)
                scope = nullcontext()
            with scope:
                if diagnostic_turn_muted(prompt.get("display_metadata"), origin.platform):
                    return ""
        if is_intentional_silence_response(last["content"]):
            decision = silence_decision or {}
            proven_silent = (active_token is not None and decision.get("token") == active_token
                             and decision.get("timestamp") == last.get("timestamp")
                             and decision.get("silent") is True)
            silent_ok = silence_allowed(
                prompt.get("display_kind"), expected,
                allow_silence=proven_silent, agent_result={})
            return "" if silent_ok else _unexpected_silence_reply()
        # The ledger redelivers text only, so a reply that carries attachments is not settled here:
        # it stays marked and resumes, instead of being redelivered with its attachments dropped.
        from gateway.copy_blocks import map_outside_copy_blocks, strip_copy_blocks
        from gateway.platforms.base import BasePlatformAdapter
        # Copy bodies are literal paste-ready text: only text outside them can carry attachments
        # or directives, as in live delivery.
        outside = strip_copy_blocks(last["content"])
        media, rest = BasePlatformAdapter.extract_media(outside)
        images, rest = BasePlatformAdapter.extract_images(rest)
        if media or images or BasePlatformAdapter.extract_local_files(rest)[0]:
            return None
        from gateway.response_filters import strip_trailing_loop_complete_marker
        # Sanitize first (provider terminal tokens), then hide the /loop marker, matching the
        # normal and queued delivery lanes. Markers stay so redelivery can split or inline them.
        sanitized = strip_trailing_loop_complete_marker(
            _sanitize_gateway_final_response(origin.platform, strip_trailing_silence_marker(last["content"])))
        return map_outside_copy_blocks(sanitized, _strip_media_directives, keep_markers=True).strip() or None

    async def _redeliver_failed_obligations_for_platform(
        self, platform: Platform, *, profile: Optional[str] = None, relay_adapter=None,
    ) -> int:
        """Settle each runtime claim before honoring adapter teardown cancellation.

        The claim/refund worker can commit after its caller is cancelled. Shield
        the same operation until it completes, refund only undispatched rows,
        and settle an in-flight send rather than treating it as safely unsent.
        """
        settlement = RuntimeDeliverySettlement()
        try:
            from gateway.delivery_ledger import ledger_enabled, sweep_failed_for_runtime
            if not await asyncio.to_thread(ledger_enabled):
                return 0
            claimed = await settlement.wait(asyncio.to_thread(
                sweep_failed_for_runtime, platform.value, profile=profile,
                relay_reconnected=relay_adapter is not None,
            ))
        except Exception:
            logger.debug(
                "runtime delivery ledger sweep failed after %s reconnect", platform.value, exc_info=True,
            )
            if settlement.cancelled:
                raise asyncio.CancelledError()
            return 0
        sendable = []
        if claimed and not settlement.cancelled:
            # Clear before dispatch so recovery cannot redeliver AND resume a turn.
            sendable = await settlement.wait(
                self._clear_resume_pending_for_claimed_obligations(claimed, require_success=True)
            )
        sendable_ids = {row["obligation_id"] for row in sendable}
        redelivered = 0
        for row in claimed or []:
            if settlement.cancelled or row["obligation_id"] not in sendable_ids:
                await settlement.wait(self._release_runtime_claim_quiet(
                    row["obligation_id"], "failed to release runtime delivery claim %s",
                    error=row.get("last_error") or "send_path_degraded",
                ))
                continue
            # Each shielded row includes the Bot API call and its ledger settlement.
            # Once cancelled, do not start another row, and never refund this one.
            delivered = await settlement.wait(self._redeliver_claimed_obligations(
                [row], runtime_settlement=settlement, relay_adapter=relay_adapter,
            ))
            redelivered += delivered
        if not settlement.cancelled:
            with _log_suppressed(logging.DEBUG, "arming flood redelivery timers failed", exc_info=True):
                await settlement.wait(self._arm_flood_timers_for_waiting_rows())
        if settlement.cancelled:
            raise asyncio.CancelledError
        return redelivered

    async def _redeliver_claimed_obligations(
        self, claimed: list, *, runtime_settlement=None, relay_adapter=None,
    ) -> int:
        """Redeliver final responses for claimed rows (network half of the split): runs inside the
        bounded boot-send task, so a flood-limited send can be abandoned by the restore gate without
        reopening the turn-replay window. Returns the redelivered count."""
        # No early return on an empty claim: the boot sweep may have ADOPTED flood-refused rows that are
        # not due yet, and those still need their timer armed below.
        try:
            from gateway.delivery_ledger import RECOVERED_MARKER, mark_failed
        except Exception:
            logger.debug("delivery ledger import failed", exc_info=True)
            return 0
        redelivered = 0
        blocked_chats = runtime_settlement.blocked_chats if runtime_settlement is not None else {}
        for row in claimed:
            # Ordering is per bot identity: one bot's refusal never holds another bot's messages.
            chat_key = (row.get("platform"), row.get("profile") or "default", row.get("chat_id"), row.get("thread_id"))
            if chat_key in blocked_chats and not row.get("adopted"):
                # An earlier message to this chat was refused: sending this one now would put it
                # ahead of that one. It goes back to failed and is retried after it, in order.
                await self._release_runtime_claim_quiet(
                    row["obligation_id"], "failed to release held obligation %s", error=blocked_chats[chat_key])
                continue
            if row.get("adopted"):
                # Later messages to this chat must wait for it, so they are released behind it.
                blocked_chats.setdefault(chat_key, row.get("last_error") or "send_path_degraded")
                # Adopted at boot inside its flood wait: its resume flag is cleared with the others, and
                # the timer armed below sends it once the platform's deadline has passed.
                continue
            adapter = (await self._obligation_adapter(row) if relay_adapter is None else
                       await self._obligation_adapter(row, relay_adapter=relay_adapter))
            if adapter is None:
                blocked_chats[chat_key] = row.get("last_error") or "send_path_degraded"
                continue
            if await _retire_legacy_supervisor_obligation(row):
                continue
            note_event = await self._redelivery_restart_note_event(row)
            from gateway.copy_blocks import split_copy_blocks_for
            # Separate copy messages only where the adapter sends them plain; elsewhere the
            # recovered reply renders its blocks inline, as normal delivery does.
            content, copy_blocks = split_copy_blocks_for(adapter, row["content"], inline_quotes=False)
            if row.get("needs_marker"):
                content = row.get("marker", RECOVERED_MARKER) + content
            metadata = _recovered_reply_route(row)
            payloads = [(content, metadata)] if content.strip() else []
            payloads.extend((block, {**metadata, "copy_block": True, "plain": True}) for block in copy_blocks)
            if runtime_settlement is not None and runtime_settlement.cancelled:
                # Cancellation during adapter/note admission must not begin a send.
                await self._release_runtime_claim_quiet(
                    row["obligation_id"], "failed to release cancelled runtime delivery claim %s",
                    error=row.get("last_error") or "send_path_degraded",
                )
                continue
            relayed = getattr(adapter, "platform", None) is Platform.RELAY and row["platform"] != "relay"
            if relayed:
                # A relay renders copy blocks inline. Send once through the recorded platform
                # with its original tenant and sender, never using a live chat cache.
                try:
                    result = await _send_recovered(send_relay_obligation(self, adapter, row, content, metadata), row)
                    if result is None:
                        blocked_chats[chat_key] = "relay routing metadata unavailable"
                        continue  # routing unavailable: the unsent claim was already refunded
                except Exception as exc:
                    logger.warning("obligation %s: relay send raised: %s", row["obligation_id"], exc, exc_info=True)
                    result = None
            else:
                result = await send_obligation_payloads(adapter, row["chat_id"], payloads, row["obligation_id"], row=row)
            with _log_suppressed(logging.DEBUG, "delivery ledger update failed", exc_info=True):
                if result is not None and getattr(result, "success", False):
                    await _settle_redelivery(adapter, row, result, note_event, relayed)
                    redelivered += 1
                    logger.info(
                        "Redelivered recovered final response to %s:%s (obligation %s, attempt %d)",
                        row["platform"], row["chat_id"], row["obligation_id"], row["attempts"],
                    )
                else:
                    blocked_chats[chat_key] = str(getattr(result, "error", "") or "send failed")
                    if relay_refused_before_sending(adapter, row, result):
                        await self._release_runtime_claim_quiet(
                            row["obligation_id"], "failed to refund unsent relay obligation %s",
                            error=blocked_chats[chat_key])
                    else:
                        await asyncio.to_thread(mark_failed, row["obligation_id"], blocked_chats[chat_key])
        # Whatever is still waiting on a flood penalty or a retry backoff (adopted at boot, skipped as not
        # yet due, refused again just now) gets a timer, so no rejected reply waits for the next restart.
        if runtime_settlement is None:
            with _log_suppressed(logging.DEBUG, "arming flood redelivery timers failed", exc_info=True):
                await self._arm_flood_timers_for_waiting_rows()
        return redelivered

    async def _ledger_crash_left_replies(self, max_age_seconds: int) -> int:
        """Settle every marked turn whose final reply was persisted and clear its marker, so
        auto-resume does not regenerate it: a reply live delivery would have suppressed is owed
        nothing, any other goes to the delivery ledger for the boot sweep. Without the ledger a
        presentable reply stays marked and resumes."""
        from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND
        from gateway.delivery_ledger import compute_obligation_id, ledger_enabled, record_crash_left_reply
        ledger_on = await asyncio.to_thread(ledger_enabled)
        cutoff = time.time() - max_age_seconds  # older markers are cleared, never acted on
        marked = await asyncio.to_thread(self._snapshot_active_turns_for_recovery)
        ledgered = 0
        for key, session_id, token, started_at, origin, profile in marked:
            started = started_at.timestamp()  # aware UTC marker; a pre-upgrade naive one reads as local
            if started < cutoff:
                continue
            try:
                decision = await self.async_session_store.get_session_metadata(
                    key, "room_silence_decision", {})
                history = await self.async_session_store.load_transcript(session_id)
                visible = [message for message in history if isinstance(message, dict)
                           and message.get("role") not in ("session_meta", "system")]
                boundary = bool(visible) and visible[-1].get("display_kind") == FAILED_TURN_DISPLAY_KIND
                text = self._crash_left_reply(history, started, origin,
                                              silence_decision=decision, active_token=token)
            except (OSError, sqlite3.Error):
                logger.warning("Crash-left reply unreadable for %s; retaining turn marker", key, exc_info=True)
                continue
            if text is None or (text and not ledger_on):
                continue  # no final reply to deliver: the turn resumes
            if text:
                for ref, content in await asyncio.to_thread(
                        self._crash_left_parts, key, token, text, started, origin):
                    await asyncio.to_thread(
                        record_crash_left_reply,
                        obligation_id=compute_obligation_id(key, ref, content), session_key=key,
                        platform=str(getattr(origin.platform, "value", origin.platform)), chat_id=origin.chat_id,
                        thread_id=origin.thread_id, content=content, since=started, adapter_profile=profile,
                        # Parts were matched against the ledger above; only a single whole-reply
                        # row still needs the content-based duplicate check.
                        resume_turn_id=token, part=ref != f"crash:{token}" or text != content,
                        boundary=boundary)
            if await self.async_session_store.clear_turn_active(key, token) and text:
                ledgered += 1
        return ledgered
