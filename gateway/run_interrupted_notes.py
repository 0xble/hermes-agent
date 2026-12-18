"""Persisted destinations and acknowledged receipts for interruption notes."""

import asyncio
import logging
from contextlib import nullcontext, suppress
from typing import Any

from agent.async_utils import cancel_task_with_grace, consume_detached_task_result
from agent.i18n import t
from gateway.config import Platform

logger = logging.getLogger("gateway.run")


class InterruptionNotesMixin:
    def _fence_unsent_shutdown_notes(self, candidate_keys) -> None:
        """Route lanes that never reached the transport to the ordinary fallback notice.

        Used when the bounded note phase expired before ``_record_shutdown_misses`` could read the
        store. Only in-memory state is consulted, so this never waits on the store lock. The
        ``("fallback",)`` claim stops a detached lane from sending afterwards; a lane that already
        entered ``sending:`` stays ambiguous and gets no second notice.
        """
        note_claims = getattr(self, "_s2_note_claimed_keys", None)
        if note_claims is None:
            note_claims = self._s2_note_claimed_keys = {}
        note_failed = getattr(self, "_s2_note_failed_keys", None)
        if note_failed is None:
            note_failed = self._s2_note_failed_keys = set()
        settled = (set(getattr(self, "_s2_note_delivered_keys", ()))
                   | set(getattr(self, "_s2_note_ambiguous_keys", ()))
                   | set(getattr(self, "_s2_note_send_started_keys", ())))
        for session_key in dict.fromkeys(candidate_keys or ()):
            if session_key not in settled:
                note_claims[session_key] = ("fallback",)
                note_failed.add(session_key)

    def _record_interruption_note_receipt(self, session_key: str, note_id: str) -> None:
        # A pending token is a local reservation, not evidence that Telegram saw a message.
        if note_id.startswith("pending:"):
            return
        name = "_s2_note_ambiguous_keys" if note_id.startswith("sending:") else "_s2_note_delivered_keys"
        keys = getattr(self, name, None)
        if keys is None:
            keys = set()
            setattr(self, name, keys)
        keys.add(session_key)

    async def _shutdown_notification_target(self, session_key: str, *, async_store=None):
        """``(source, platform_str, chat_id, thread_id, profile)``: persisted origin > cached source >
        parsed key. ``profile`` is the owning profile from the source or the ``agent:<profile>:`` key
        namespace (``None`` = default) so the notice leaves through that profile's bot."""
        from gateway.run import _parse_session_key
        source = None
        try:
            store = getattr(self, "session_store", None)
            if store is not None and not getattr(store, "_loaded", False):
                # Once loaded, the index is read in place: a shutdown notice must never queue on
                # the store lock behind a slow save (the case its fallback exists for).
                if async_store is None:
                    async_store = getattr(self, "async_session_store", None)
                if async_store is not None:
                    await async_store._ensure_loaded()
            if store is not None:
                entry = getattr(store, "_entries", {}).get(session_key)
                source = getattr(entry, "origin", None) if entry else None
        except Exception as e:
            logger.debug("Failed to load session origin for shutdown notification %s: %s", session_key, e)
        if source is None:
            source = self._get_cached_session_source(session_key)
        if source is not None:
            return source, source.platform.value, str(source.chat_id), source.thread_id, getattr(source, "profile", None)
        _parsed = _parse_session_key(session_key)
        if not _parsed:
            return None
        return None, _parsed["platform"], _parsed["chat_id"], _parsed.get("thread_id"), _parsed.get("profile")

    async def _send_interrupted_turn_notes(
        self: Any, session_keys, *, reclaim_pending: bool = False,
        cancel_on_timeout: bool = False, timeout: float = 2.0,
        shutdown_fallback_keys=None, store=None, shutdown_markers=None,
    ) -> int:
        """Ensure one visible note for each interrupted human turn.

        This deliberately bypasses ``gateway_restart_notification``: that flag controls broadcast
        noise, not the per-turn recovery contract. The session row is the durable deduplication latch.
        Sends run concurrently behind one hard deadline so a slow transport cannot delay agent
        interruption; unfinished claims remain reclaimable by startup recovery.
        """
        explicit_store = store

        def _store():
            # Resolved per call, inside each lane's error boundary, as before shutdown passed a store.
            return self.async_session_store if explicit_store is None else explicit_store

        note_claims = getattr(self, "_s2_note_claimed_keys", None)
        if note_claims is None:
            note_claims = self._s2_note_claimed_keys = {}
        note_failed = getattr(self, "_s2_note_failed_keys", None)
        if note_failed is None:
            note_failed = self._s2_note_failed_keys = set()
        if getattr(self, "_s2_note_send_started_keys", None) is None:
            self._s2_note_send_started_keys = set()

        async def _note_destination(session_key, note_claims, note_failed):
            target = (await self._shutdown_notification_target(session_key) if shutdown_markers is None
                      else await self._shutdown_notification_target(session_key, async_store=_store()))
            if note_claims.get(session_key) == ("fallback",):
                return None
            if target is None:
                note_failed.add(session_key)
                return None
            source, platform_str, chat_id, thread_id, profile = target
            platform = Platform(platform_str)
            adapter = self._delivery_adapter_for(source) if source is not None else None
            if adapter is None:
                adapter = self._authorization_adapter(platform, profile)
            if adapter is None:
                note_failed.add(session_key)
                return None
            return source, platform, adapter, chat_id, thread_id

        async def _note_already_sent(session_key, marker):
            # A pending claim is reclaimable on startup; a sending claim is ambiguous and terminal.
            note = await _store().get_restart_note(session_key)
            if not note or not note[3] or (shutdown_markers is not None and note[:3] != marker):
                return False
            note_id = str(note[3])
            self._record_interruption_note_receipt(session_key, note_id)
            if note_id.startswith("sending:"):
                logger.warning("Not retrying interrupted-turn note for %s: durable send is ambiguous", session_key)
            return not (reclaim_pending and note_id.startswith("pending:"))

        async def _release_pending_note(session_key, marker):
            if marker is not None:
                try:
                    await asyncio.wait_for(_store().release_restart_note_claim(session_key, expected_marker=marker), 0.5)
                except Exception:
                    logger.debug("Leaving interrupted-turn claim for startup recovery", exc_info=True)

        async def _send_one(session_key) -> int:
            marker = None
            send_started = False
            claim_kept = False
            entry_snapshot = getattr(getattr(self, "session_store", None), "_entries", {}).get(session_key)
            claim_token = (
                getattr(entry_snapshot, "resume_marker_token", None),
                getattr(entry_snapshot, "last_resume_marked_at", None),
            )
            existing_claim = note_claims.get(session_key)
            if existing_claim in (claim_token, ("fallback",)):
                return 0
            # This in-memory claim fences the late note task against the ordinary shutdown fallback.
            # It is taken before the first await, so a fallback that wins the race prevents a late
            # transport completion from posting a second visible notice.
            note_claims[session_key] = claim_token
            try:
                entry = self.session_store._entries.get(session_key)
                if entry is None or not getattr(entry, "resume_pending", False) or not getattr(entry, "resume_human", True):
                    return 0
                marker = (await _store().get_resume_pending_marker(session_key)
                          if shutdown_markers is None else shutdown_markers.get(session_key))
                if marker is None:
                    return 0

                if await _note_already_sent(session_key, marker):
                    return 0
                destination = await _note_destination(session_key, note_claims, note_failed)
                if destination is None:
                    return 0
                source, platform, adapter, chat_id, thread_id = destination
                if not await _store().claim_restart_note(
                    session_key, expected_marker=marker, reclaim_pending=reclaim_pending,
                ):
                    return 0
                if note_claims.get(session_key) == ("fallback",):
                    await _store().release_restart_note_claim(
                        session_key, expected_marker=marker,
                    )
                    return 0
                metadata = self._thread_metadata_for_target(
                    platform, chat_id, thread_id, chat_type=getattr(source, "chat_type", None),
                    reply_to_message_id=getattr(source, "message_id", None), adapter=adapter,
                )
                from gateway.run import _async_profile_runtime_scope, resolve_restart_resume_policy
                profile_home = None
                if source is not None:
                    resolve_home = getattr(self, "_resolve_profile_home_for_source", None)
                    if callable(resolve_home):
                        with suppress(Exception):
                            profile_home = resolve_home(source)
                scope = (_async_profile_runtime_scope(profile_home) if profile_home else nullcontext())
                async with scope:
                    policy = resolve_restart_resume_policy(self.config, adapter)
                    text = t(
                        "gateway.shutdown.interrupted_turn" if policy == "continue"
                        else ("gateway.shutdown.notice_restart" if (reclaim_pending
                              or getattr(self, "_restart_requested", False))
                              else "gateway.shutdown.notice_shutdown")
                    )
                    send_started = await _store().mark_restart_note_sending(
                        session_key, expected_marker=marker,
                    )
                    if not send_started:
                        return 0
                    self._s2_note_send_started_keys.add(session_key)
                    if note_claims.get(session_key) == ("fallback",):
                        await _store().release_restart_note_after_failed_send(
                            session_key, expected_marker=marker,
                        )
                        return 0
                    result = await adapter.send(
                        chat_id, text,
                        metadata={**(metadata or {}), "_interim_send": True},
                    )

                if not result or not getattr(result, "success", False):
                    note_failed.add(session_key)
                    await _store().release_restart_note_after_failed_send(session_key, expected_marker=marker)
                    return 0
                note_id = getattr(result, "message_id", None) or "sent:no-id"
                if await _store().set_restart_note_message_id(
                    session_key, str(note_id), expected_marker=marker,
                ):
                    self._record_interruption_note_receipt(session_key, str(note_id))
                    claim_kept = True
                    return 1
                # The transport accepted the note but the local record could not be updated. Keep
                # the claim and never retry: an ambiguous send is safer as one possible note than a
                # duplicate visible note.
                claim_kept = True
                return 0
            except asyncio.CancelledError:
                if send_started:
                    # The transport may have accepted the request; keep the terminal sending marker.
                    claim_kept = True
                else:
                    # Cancellation before the transport boundary leaves a reclaimable pending claim.
                    await _release_pending_note(session_key, marker)
                raise
            except Exception:
                if send_started:
                    # An adapter exception is ambiguous: the request may have reached the transport.
                    claim_kept = True
                    logger.warning(
                        "Interrupted-turn note send became ambiguous for %s; preserving terminal sending claim",
                        session_key,
                        exc_info=True,
                    )
                else:
                    note_failed.add(session_key)
                    await _release_pending_note(session_key, marker)
                    logger.warning("Interrupted-turn note failed for %s", session_key, exc_info=True)
                return 0
            finally:
                if not claim_kept:
                    note_claims.pop(session_key, None)

        unique_keys = list(dict.fromkeys(session_keys or ()))
        if not unique_keys:
            return 0

        async def _record_shutdown_misses(candidate_keys):
            """Fence and record shutdown lanes whose note never entered ``sending:``.

            The batch may be detached after cancellation, so task-local ``CancelledError`` handling
            is not sufficient evidence. Read the durable claim state after the batch deadline instead:
            a real id is delivered, ``sending:`` is ambiguous and terminal, and anything else is a
            pre-send miss eligible for the one ordinary shutdown fallback.
            """
            note_claims = getattr(self, "_s2_note_claimed_keys", None)
            if note_claims is None:
                note_claims = self._s2_note_claimed_keys = {}
            note_failed = getattr(self, "_s2_note_failed_keys", None)
            if note_failed is None:
                note_failed = self._s2_note_failed_keys = set()
            delivered = getattr(self, "_s2_note_delivered_keys", None)
            if delivered is None:
                delivered = self._s2_note_delivered_keys = set()
            for session_key in dict.fromkeys(candidate_keys or ()):
                if session_key in delivered or note_claims.get(session_key) == ("fallback",):
                    continue
                try:
                    note = await _store().get_restart_note(session_key)
                    if shutdown_markers is not None:
                        marker = shutdown_markers.get(session_key)
                        if await _store().get_resume_pending_marker(session_key) != marker:
                            continue
                        if marker is not None and note is not None and note[:3] != marker:
                            note = None
                except Exception:
                    logger.warning("Could not verify interruption note state for %s", session_key, exc_info=True)
                    continue  # a failed read cannot distinguish pending from an accepted send
                note_id = str(note[3]) if note and note[3] else ""
                if note_id.startswith("sending:"):
                    continue
                if note_id and not note_id.startswith("pending:"):
                    delivered.add(session_key)
                    continue
                note_claims[session_key] = ("fallback",)
                note_failed.add(session_key)
                if note_id.startswith("pending:"):
                    with suppress(Exception):
                        marker = (await _store().get_resume_pending_marker(session_key) if shutdown_markers is None
                                  else shutdown_markers.get(session_key))
                        if marker is not None:
                            await _store().release_restart_note_claim(
                                session_key, expected_marker=marker,
                            )

        async def _send_batch():
            return await asyncio.gather(*(_send_one(key) for key in unique_keys), return_exceptions=True)

        batch_task = asyncio.create_task(_send_batch())
        if cancel_on_timeout:
            # Startup/reconnect resume is ordered after this call whenever the transport honours
            # cancellation within the short grace. A transport that ignores cancellation is detached
            # so recovery never hangs; its note may then arrive after the resumed answer.
            try:
                wait_timeout = None if timeout <= 0 else timeout
                done, _pending = await asyncio.wait({batch_task}, timeout=wait_timeout)
                completed = batch_task in done
                if not completed:
                    cancelled_in_grace = await cancel_task_with_grace(batch_task)
                    if cancelled_in_grace:
                        logger.warning(
                            "Interrupted-turn notes exceeded %.1fs; cancelled and awaited before resume",
                            timeout,
                        )
                    else:
                        logger.warning(
                            "Interrupted-turn note task detached for sessions %s after %.1fs timeout; "
                            "note may arrive after the resumed answer",
                            unique_keys,
                            timeout,
                        )
                    if shutdown_fallback_keys is not None:
                        await _record_shutdown_misses(shutdown_fallback_keys)
                    return 0
            except asyncio.CancelledError:
                await cancel_task_with_grace(batch_task)
                raise
        else:
            # A transport may accept a send just before the local 2s deadline while the durable claim
            # remains pending; startup recovery can then post one duplicate note. This late-note window
            # applies whether the configured waiter detaches or the fallback path cancels the batch.
            wait_or_detach = getattr(self, "_wait_or_detach", None)
            try:
                if callable(wait_or_detach):
                    completed = await wait_or_detach(batch_task, timeout)
                else:
                    done, _pending = await asyncio.wait({batch_task}, timeout=timeout)
                    completed = batch_task in done
                    if not completed:
                        batch_task.cancel()
                        batch_task.add_done_callback(consume_detached_task_result)
            except asyncio.CancelledError:
                batch_task.cancel()
                batch_task.add_done_callback(consume_detached_task_result)
                raise
            if not completed:
                logger.warning("Interrupted-turn notes exceeded %.1fs total; continuing agent interruption", timeout)
                if shutdown_fallback_keys is not None:
                    await _record_shutdown_misses(shutdown_fallback_keys)
                return 0
        results = batch_task.result()
        if shutdown_fallback_keys is not None:
            await _record_shutdown_misses(shutdown_fallback_keys)
        sent = sum(result for result in results if isinstance(result, int))
        if sent:
            logger.info("Shutdown: delivered %d interrupted human-turn note(s)", sent)
        return sent
