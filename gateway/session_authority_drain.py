"""SessionAuthority claim execution and drain: the pending-retry scheduler, the claimed-turn runner and the publish step, split out of session_authority and inherited by SessionAuthority."""

from __future__ import annotations

from dataclasses import asdict
from functools import partial
from gateway.session_contract import CANONICAL_GATEWAY_PROTOCOL
from gateway.session_events import READ_THEN_LOCK_READS
from gateway.reply_delivery import reconcile_local_replies
from gateway.session_persistence import authority_persistence
import asyncio
import sqlite3
import threading


class SessionAuthorityDrainMixin:
    async def _resolved_unknown(self, ref, requested, group, prepared, captured, record, *, on_commit=None):
        from gateway.session_authority import admission_row

        if on_commit is not None:
            on_commit(record)  # first, inside the shielded commit follow-up: nothing before it can be cancelled
        admission_id = record.admission_id
        row = admission_row(record)
        if len(group) > 1:
            from gateway.session_queue_batch import compile_claim
            row = compile_claim(row, [admission_row(r) for r in group])
        await asyncio.to_thread(reconcile_local_replies, authority_persistence(self), self.physical_target(ref))
        self.pending_results.pop(admission_id, None)
        # A resolution racing recovery leaves publication, delivery and collection to the drain. A
        # conversation idle retirement let go between the commit and this follow-up has no drain:
        # bring it back first, so the captured answer reaches its viewers.
        live = self.sessions.get(ref.session_id)
        if live is None:
            from gateway.session_retirement import restore_retired
            restore_retired(self, ref.session_id)
            live = self.sessions.get(ref.session_id)
        drain_owns = live is not None and live.event_stream.execution.get('admission_id') == admission_id
        if live is not None:  # the questions the lost turn asked are decided with it
            live.controls.settle_restored(ref.session_id, record.generation)
        if not drain_owns:
            from gateway.session_ingress import deliver_resolved
            from gateway.session_settlement_recovery import _publish_completion, release_media_after_delivery
            try:
                # ``shown``: a full disk already ended the turn for its viewers with this answer.
                if prepared is not None and row['owner_epoch'] == self.epoch and not captured.get('shown'):
                    live = self.sessions[ref.session_id]
                    with live.event_stream.lock:
                        _publish_completion(self, live, ref, row, row,
                                            captured['result'].get('final_response') or '', captured)
                await deliver_resolved(self, admission_id, owed=prepared is not None and row['owner_epoch'] == self.epoch)
            finally:
                release_media_after_delivery(self, row)
        else:
            from gateway.session_settlement_recovery import hand_collection_to_drain
            hand_collection_to_drain(self, admission_id)
        self._publish_pending(ref)
        self._schedule(ref)
        if requested != admission_id:
            row = admission_row(await authority_persistence(self).aio.admissions.get(admission_id=requested))
        return self._receipt(row)

    async def _refuse_head(self, ref, live, admission_id, reason):
        """Cancel only the refused input. Its successors revalidate independently."""
        from gateway.session_runtime_workers import track_mutation
        operation = self._commit_cancel(ref, admission_id, live=live, reason=reason)
        row = await asyncio.shield(track_mutation(self, operation))
        if row and (row.status, row.outcome) == ('terminal', 'cancelled'):
            from gateway.session_ingress_media import release_admission_media_later
            release_admission_media_later(self, admission_id)

    async def _commit_cancel(self, ref, admission_id, *, live=None, reason=None):
        from gateway.session_persistence import authority_persistence
        from persistence.authority.vocabulary import STEERING
        from persistence.core.errors import AuthorityRefusal

        admissions = authority_persistence(self).admissions
        # A receipt can predate another cancellation or a move. Serialize only competing
        # operations on this admission, from the fresh observation through publication.
        async with self.cancel_locks.setdefault(admission_id, asyncio.Lock()):
            before = await asyncio.to_thread(admissions.get, admission_id=admission_id)
            if before is None or before.target_session_id != ref.session_id:
                if live is not None:
                    return None
                raise AuthorityRefusal('not_found')
            # Stop can return a claim and an undelivered steer can revert before the
            # write. Reserve settlement for every row that can still enter the queue.
            mutable = before.status != 'terminal' or before.outcome == STEERING
            if mutable:
                # A terminal retry must pay the original debt, including its waiter result,
                # even when the write committed but storage lost the response.
                self.cancel_obligations[admission_id] = reason

            def accept(target, request):
                if target != ref.session_id:
                    return False
                if live is not None and mutable:
                    self._require_admission_open()
                    if self.sessions.get(target) is not live:
                        raise AuthorityRefusal('runtime_draining')
                    return request not in live.held_requests
                return True

            try:
                row = await asyncio.to_thread(admissions.cancel, epoch=self.epoch,
                                              admission_id=admission_id, accept=accept)
            except AuthorityRefusal:
                if mutable:
                    self.cancel_obligations.pop(admission_id, None)
                raise
            if row.target_session_id != ref.session_id:
                self.cancel_obligations.pop(admission_id, None)
                if live is not None:
                    return None
                raise AuthorityRefusal('not_found')
            if (row.status, row.outcome) == ('terminal', 'cancelled') and admission_id in self.cancel_obligations:
                self._settle_cancelled(ref, admission_id)
            else:
                self.cancel_obligations.pop(admission_id, None)
                if live is None:
                    self._publish_pending(ref)
            return row

    def media_waiting(self, key):
        return any(route == key for route, _ in self.queued_preemptions.values())

    def _start_queued_work(self, admission_id, event, *, refresh=False):
        # One ownership token per admission. Cancellation or claim invalidates even a
        # database read already in flight. A delayed receipt cannot inherit a new token.
        if admission_id in self.queued_preemptions or admission_id in self.cancel_obligations:
            return
        launch = getattr(event, '_preempt_on_admission', None)
        prefetch = getattr(self.runner, '_prefetch_admitted_voice', None)
        if not launch and not prefetch:
            return
        route = (self.runner._session_key_for_source(event.source)
                 if launch and self.runner._is_preempting_media(event) else None)
        token = (route, object())
        self.queued_preemptions[admission_id] = token

        def queued():
            return (self.queued_preemptions.get(admission_id) is token
                    and admission_id not in self.cancel_obligations)

        def start():
            if not queued():
                return
            if prefetch:
                event._voice_admission = (id(self), admission_id)
                prefetch(event)
            if launch:
                launch(queued)
            else:
                self.queued_preemptions.pop(admission_id, None)

        if refresh:
            task = asyncio.create_task(self._refresh_queued(admission_id, queued, start))
            self.runner._retain_background_task(task)
        else:
            start()

    async def _refresh_queued(self, admission_id, queued, start):
        from gateway.session_authority import _CLAIM_RETRY_MAX_S, _CLAIM_RETRY_MIN_S, _writer_held, admission_row
        from gateway.session_persistence import authority_persistence
        from persistence.core.errors import StoreContention
        # Viewer publication failed after commit. Retry only the ownership read, never the write.
        delay = _CLAIM_RETRY_MIN_S
        while queued() and not self.runner._draining:
            await asyncio.sleep(delay)
            if not queued() or self.runner._draining:
                return
            try:
                store = authority_persistence(self)
                row = admission_row(await asyncio.to_thread(store.admissions.get, admission_id=admission_id))
            except (StoreContention, sqlite3.OperationalError) as exc:
                if not _writer_held(exc):
                    raise
                delay = min(2 * delay, _CLAIM_RETRY_MAX_S)
                continue
            if row and row['status'] == 'queued':
                start()
            elif queued():
                self.queued_preemptions.pop(admission_id, None)
            return

    def _publish_pending(self, ref):
        from gateway.session_retirement import restore_retired
        restore_retired(self, ref.session_id)  # input committed after its conversation retired
        live = self.sessions[ref.session_id]
        events = live.event_stream
        from gateway.session_queue_hold import queue_held
        from gateway.session_queued_controls import pending_rows
        # The rows are read with no lock (``persistence.core.io_guard``), then published under it. A
        # ticket orders the publishes: one whose read started before another's never paints over it.
        with events.lock:
            live.pending_ticket += 1
            ticket = live.pending_ticket
        published = None
        for _ in range(READ_THEN_LOCK_READS):
            fence = events.durable_watermark()
            handle = self._handle(ref)
            pending = [asdict(self._pending_receipt(row)) for row in pending_rows(self, ref)]
            with events.lock:
                if live.pending_published > ticket:
                    break  # a read that started later already published newer state
                if events.durable_watermark() != fence:
                    continue  # a durable frame landed during the read: never publish a stale snapshot
                live.pending_published = ticket
                # Turns bump runtime_revision without any session.updated event, so
                # this is the only place a viewer learns the CAS revision a later
                # prepared mutation must present.
                events.publish(ref.session_id, {
                    'stored_session_id': ref.session_id, 'pending': pending, 'authority_epoch': self.epoch,
                    'queue_held': queue_held(live, pending),
                    'desktop_protocol': CANONICAL_GATEWAY_PROTOCOL,
                    'running': handle.execution_state == 'running',
                    'execution_generation': handle.execution_generation,
                    'revision': handle.revision,
                }, event_type='session.info')
                published = pending
                break
        else:
            self._schedule_pending_retry(live, ref)
        from gateway.session_bot_mailbox import wake_bot_receipts
        wake_bot_receipts(self, ref.session_id)
        # Only a published snapshot can confirm the admission is still queued.
        # If another ticket or a durable event overtook the read, recheck ownership.
        return published

    def _schedule_pending_retry(self, live, ref, *, include_local_info=False):
        """All reads of ``_publish_pending`` or ``publish_local_session_info`` were overtaken by durable
        frames (e.g. rapid tool events): never paint a known-stale snapshot, and schedule one coalesced
        single-flight fresh retry on the owner loop."""
        import logging
        logging.getLogger(__name__).warning(
            'Snapshot publish for %s overtaken %d times; scheduling fresh publish',
            ref.session_id, READ_THEN_LOCK_READS)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = getattr(self, '_loop', None)
        if loop is None or loop.is_closed() or getattr(self, '_stopping', False):
            return
        with live.event_stream.lock:
            if getattr(self, '_stopping', False):
                return
            if include_local_info:
                live.pending_retry_local_info = True
            else:
                live.pending_retry_pending = True
            if live.pending_retry_scheduled or live.pending_retry_task is not None:
                live.pending_retry_dirty = True
                return
            live.pending_retry_scheduled = True

        def retry():
            with live.event_stream.lock:
                live.pending_retry_timer = None
                live.pending_retry_scheduled = False
                live.pending_retry_dirty = False
                if getattr(self, '_stopping', False) or self.sessions.get(ref.session_id) is not live:
                    live.pending_retry_pending = False
                    live.pending_retry_local_info = False
                    return
                run_pending = live.pending_retry_pending
                run_local = live.pending_retry_local_info
                live.pending_retry_pending = False
                live.pending_retry_local_info = False

                async def _run_tracked():
                    from gateway.session_runtime_workers import track_owner_thread, untrack_owner_thread
                    done = loop.create_future()

                    def _worker():
                        try:
                            if run_pending:
                                self._publish_pending(ref)
                            if run_local:
                                from gateway.session_local import publish_local_session_info
                                publish_local_session_info(self, ref, live=live)
                        except BaseException as exc:  # health: allow BLE001 -- forwards worker exception to asyncio Future
                            if not loop.is_closed():
                                loop.call_soon_threadsafe(lambda e=exc: not done.done() and done.set_exception(e))
                        else:
                            if not loop.is_closed():
                                loop.call_soon_threadsafe(lambda: not done.done() and done.set_result(None))

                    import contextvars
                    ctx = contextvars.copy_context()
                    worker = threading.Thread(  # health: allow HX012 -- track_owner_thread requires thread before start; context copied explicitly
                        target=ctx.run, args=(_worker,), name=f'pending-retry-{ref.session_id[:12]}', daemon=True)
                    track_owner_thread(self, worker)
                    try:
                        worker.start()
                    except BaseException:
                        untrack_owner_thread(self, worker)
                        raise
                    await done

                task = asyncio.create_task(_run_tracked())
                live.pending_retry_task = task
                self._pending_retry_tasks.add(task)

            def _done(done_task):
                self._pending_retry_tasks.discard(done_task)
                rerun_local = False
                rerun_pending = False
                with live.event_stream.lock:
                    if live.pending_retry_task is done_task:
                        live.pending_retry_task = None
                    if (not getattr(self, '_stopping', False)
                            and live.pending_retry_dirty
                            and self.sessions.get(ref.session_id) is live):
                        live.pending_retry_dirty = False
                        rerun_local = live.pending_retry_local_info
                        rerun_pending = live.pending_retry_pending
                if not done_task.cancelled() and done_task.exception() is not None:
                    logging.getLogger(__name__).warning(
                        'Pending snapshot retry failed for %s: %r', ref.session_id, done_task.exception())
                if rerun_pending:
                    self._schedule_pending_retry(live, ref)
                elif rerun_local:
                    self._schedule_pending_retry(live, ref, include_local_info=True)

            task.add_done_callback(_done)

        def _arm_timer():
            with live.event_stream.lock:
                if getattr(self, '_stopping', False) or self.sessions.get(ref.session_id) is not live:
                    live.pending_retry_scheduled = False
                    live.pending_retry_dirty = False
                    live.pending_retry_pending = False
                    live.pending_retry_local_info = False
                    return
                live.pending_retry_timer = loop.call_later(0.05, retry)

        try:
            loop.call_soon_threadsafe(_arm_timer)
        except RuntimeError:
            with live.event_stream.lock:
                live.pending_retry_scheduled = False
                live.pending_retry_dirty = False
                live.pending_retry_pending = False
                live.pending_retry_local_info = False

    async def _execute_claimed(self, ref, live, row, *, resume=None):
        """Run the claimed admission: ``(response, outcome)``. The executing stamp clears the moment
        execution returns. A lost managed worker may leave recovery to the next claim attempt
        (``settled_unknown``); otherwise pause the FIFO and re-raise ManagedExecutionUnknown."""
        from gateway.session_finite import execute_finite_admission
        from gateway.session_automation_retry import AutomationRuntimeDeferred
        from gateway.session_managed_worker import ManagedExecutionUnknown
        try:
            try:
                if resume is not None:
                    from gateway.session_managed_worker import resume_managed
                    return await resume_managed(self, ref, row, resume), 'completed'
                from gateway.session_open import settled
                await settled(ref)
                review = getattr(live.review, '_background_review_run', None)
                if review is not None and not review.request_done.is_set():
                    # A cold /refine's review shares the session id, as the resident agent's does: cancel it
                    # before the turn (its bounded wait runs off-loop).
                    from agent.background_review import cancel_background_review_for_live_turn
                    await asyncio.to_thread(cancel_background_review_for_live_turn, live.review)
                return await execute_finite_admission(self, ref, row), 'completed'
            finally:
                with live.event_stream.lock:
                    self.executing.pop(ref.session_id, None)
        except AutomationRuntimeDeferred:
            with live.event_stream.lock:
                live.event_stream.execution = {}
                live.event_stream.turn_segments = None
            self.pending_stops.pop(ref.session_id, None)
            self.pending_stop_causes.pop(ref.session_id, None)
            self.pending_steers.pop(ref.session_id, None)
            self.adopted.pop(ref.session_id, None)
            from gateway.session_ingress import release_deferred_post_delivery
            await release_deferred_post_delivery(self, row['admission_id'])
            self._publish_pending(ref)
            return None, 'deferred'
        except ManagedExecutionUnknown:
            with live.event_stream.lock:
                live.event_stream.execution = {}
            self.pending_stops.pop(ref.session_id, None)
            self.pending_stop_causes.pop(ref.session_id, None)
            self.pending_steers.pop(ref.session_id, None)
            self.pending_steer_human.pop(ref.session_id, None)
            self.adopted.pop(ref.session_id, None)
            # Eligible native turns retry the claim (not the execution) after delivery cleanup.
            from gateway.session_lost_chat import eligible
            if eligible(self, live, row):
                from gateway.session_ingress import fire_post_delivery
                await fire_post_delivery(self, row['admission_id'])
                return None, 'settled_unknown'
            # Existing automation-specific recovery (including Kanban and detached cron).
            from gateway.session_unattended_unknown import settle_unattended_unknown
            if await settle_unattended_unknown(self, ref):
                return None, 'settled_unknown'
            self._pause(ref, 'unknown_execution')
            raise
        except Exception:
            import logging
            logging.getLogger(__name__).exception('Admitted turn %s failed', row['admission_id'])
            return 'The admitted turn failed.', 'failed'

    async def _drain(self, ref):
        live = self.sessions[ref.session_id]
        while True:
            claimed = await self._claim_with_retry(ref, live)
            if claimed is None:
                return
            row, first = claimed
            if row is False:
                continue
            if row is None and first is not None:
                # A live worker (or a claim this drain does not own) blocks the head: the same
                # pause episode, so its notice is not repeated for every message queued behind it.
                self._pause(ref, 'session_busy')
                return
            # The FIFO is moving again (or empty): the next pause is a new episode.
            live.pause_notified = False
            if row is None:
                from gateway.session_acp_lifecycle import end_idle_acp_session
                # A write (idle check + stamp in one txn): off-loop. Input scheduled meanwhile set
                # ``rescan`` on this still-live drain, which must claim it rather than exit.
                from gateway.session_runtime_workers import tracked_write
                await tracked_write(self, partial(end_idle_acp_session, self, ref.session_id))
                if live.rescan:
                    continue
                from gateway.session_viewer_close import settle_viewer_close
                await settle_viewer_close(self, ref.session_id)  # a close that arrived mid-turn
                if live.rescan:
                    continue
                from gateway.session_prompt_suggestion import retire_or_offer_at_idle
                await retire_or_offer_at_idle(self, ref, live)
                if live.rescan:
                    continue  # a wake during retirement belongs to this still-running drain
                return
            if not await self._run_claimed(ref, live, row):
                return
