"""Concrete worker compression APIs; scope and receipts stay in RuntimeSessionStore."""
from typing import Any


def _handoff_rows(messages):
    """Project live compaction dicts onto the owner's closed handoff fields.

    Micro-compaction and proactive prune hand over the live list, whose dicts carry worker-local
    bookkeeping (``_db_persisted``, ``_micro_compact_marker``, a tool row's wire ``name``, risk tags)
    that SessionDB's insert simply never reads. The owner's boundary stays closed; sending those keys
    would fail the receipt and leave the journal stuck pending, refusing every later write.
    """
    from hermes_state_runtime import HANDOFF_MESSAGE_FIELDS
    return [{k: v for k, v in m.items() if k in HANDOFF_MESSAGE_FIELDS} if isinstance(m, dict) else m
            for m in messages]


def _prune_pair(original, replacement):
    """Project one prune change onto the owner's handoff fields, without resending pruned bodies.

    The owner names a row by ``_row_id`` and CAS-checks it by the stored-row digest, so a digested
    original does not need the body the prune replaced: resending every pruned byte would let one
    prune of many large results outgrow the worker frame. Only a body the replacement overwrites
    with a value is dropped, so the owner's before/after column diff writes the same columns.
    Without a digest the owner compares content, and the original travels whole.
    """
    from agent.message_metadata import DB_ROW_SNAPSHOT
    from hermes_state_runtime import HANDOFF_MESSAGE_FIELDS
    before = {k: v for k, v in original.items() if k in HANDOFF_MESSAGE_FIELDS}
    after = {k: v for k, v in replacement.items() if k in HANDOFF_MESSAGE_FIELDS}
    if isinstance(before.get(DB_ROW_SNAPSHOT), str) and isinstance(before.get('_row_id'), int):
        for key in ('content', 'tool_calls'):
            if after.get(key) is not None and after.get(key) != before.get(key):
                before.pop(key, None)
    return [before, after]


# One receipt is capped at 4 MiB. A compaction hands the whole compacted transcript over, so a long
# session outgrows it (a ~1M-token session was ~4.8 MB). Above STAGE_OVER_BYTES the row lists travel as
# separate staged chunks and the atomic archive/publish receipt carries only a reference. A chunk is
# packed to STAGE_CHUNK_BYTES of encoded rows; rows are never split, so one row larger than that
# travels alone and is bounded only by the 4 MiB entry cap.
STAGE_OVER_BYTES = 2 * 1024 * 1024
STAGE_CHUNK_BYTES = 1024 * 1024
STAGE_CHUNK_ROWS = 500


def _encoded_size(value):
    import json
    return len(json.dumps(value, allow_nan=False).encode())


def _stage_chunks(rows):
    """Greedy chunks under the budget. A row over it travels alone, and the journal admits or refuses it."""
    chunks, current, size = [], [], 2
    for row in rows:
        row_size = _encoded_size(row) + 2  # the list's separator
        if current and (size + row_size > STAGE_CHUNK_BYTES or len(current) >= STAGE_CHUNK_ROWS):
            chunks.append(current)
            current, size = [], 2
        current.append(row)
        size += row_size
    if current:
        chunks.append(current)
    return chunks


class RuntimeSessionCompressionMixin:
    # Provided by RuntimeSessionStore.
    lock: Any
    scope: dict
    journal: dict
    failure: Any

    def _session(self, session_id):  # implemented by RuntimeSessionStore
        raise NotImplementedError

    def _apply(self, operation, payload, *, best_effort=False, patience_s=None):  # implemented by RuntimeSessionStore
        raise NotImplementedError

    def _require_public_consumer(self, operation, payload):
        """Run local privacy admission for the receipt that will consume a handoff.

        A capacity refusal latches ``outbox_full`` and so refuses the next mandatory write to the
        public worker. A private consumer must be refused as ``privacy_denied`` first, with nothing
        latched, so an over-limit private publish can never poison a public worker.
        """
        from agent.runtime_session_privacy import journal_admission
        with journal_admission(self.scope, operation=operation, payload=payload):
            pass

    def _latch_capacity_refusal(self, operation, payload):
        """Latch and raise ``outbox_full`` for a handoff the owner could never accept.

        Privacy is re-checked under the store lock and held through the latch, as ``_apply`` does, so a
        consumer that turned private after the early check is refused as ``privacy_denied`` with nothing
        latched. An earlier failure or an unanswered receipt keeps precedence, as in ``queue_entry``.
        """
        from agent.runtime_session_journal import OutboxCapacityError
        from agent.runtime_session_privacy import journal_admission
        from agent.runtime_session_store import WorkerPersistenceError
        with self.lock:
            with journal_admission(self.scope, operation=operation, payload=payload):
                if self.failure:
                    raise WorkerPersistenceError(self.failure)
                if self.journal['pending']:
                    raise WorkerPersistenceError('pending_receipt')
                self.failure = 'outbox_full'
        raise OutboxCapacityError('outbox_full')

    def _refuse_over_row_limit(self, operation, payload, *, latch=True):
        """Refuse a handoff list over the owner's row limit before anything is journaled or sent.

        The owner validates the lists against that limit whether they travel inline or staged, so one
        over it can never be accepted and its receipt would stay pending. A mandatory write latches
        ``outbox_full``; an optional one (``latch=False``) only raises, so the turn's later mandatory
        writes still land.
        """
        from agent.runtime_session_journal import OutboxCapacityError
        from hermes_state_worker_compression import HANDOFF_PROJECTED_FIELDS, MAX_HANDOFF_ROWS
        if any(len(payload[field]) > MAX_HANDOFF_ROWS for field in HANDOFF_PROJECTED_FIELDS
               if isinstance(payload.get(field), list)):
            if latch:
                self._latch_capacity_refusal(operation, payload)
            raise OutboxCapacityError('outbox_full')

    def _stage_oversized(self, operation, payload):
        """Return *payload* unchanged when one receipt can carry it, else with its row lists staged.

        Each chunk is its own small receipt, so none can exceed the entry limit. They are inert until the
        archive/publish receipt that names them commits, and that handler consumes them in its own
        transaction: the compaction stays one atomic write. A chunk is as mandatory as the receipt it
        belongs to, so a refused one (a single row over the limit) raises and latches ``outbox_full``
        like any other mandatory capacity rejection, before anything is published, so the failure
        stays visible to flush and finish even if the caller swallows the exception.
        """
        from agent.runtime_session_journal import OutboxCapacityError
        from hermes_state_worker_compression import (
            MAX_HANDOFF_ROWS, MAX_STAGED_BYTES, MAX_STAGED_CHUNKS, STAGEABLE_FIELDS)
        self._require_public_consumer(operation, payload)
        self._refuse_over_row_limit(operation, payload)
        if _encoded_size(payload) <= STAGE_OVER_BYTES:
            return payload
        plan = {field: _stage_chunks(payload[field]) for field in STAGEABLE_FIELDS
                if isinstance(payload.get(field), list) and payload[field]}
        if not plan:
            # Nothing to stage (the size is all in a scalar such as model_config_patch): a reference with
            # no chunk would have no binding to consume, so the normal entry admission decides instead.
            return payload
        import secrets
        # Every chunk names the owners its consuming receipt will touch (a publish's child and model_config
        # provenance), so a private owner is refused before any transcript byte is journaled or staged.
        from hermes_state_runtime_privacy import worker_owners
        owners = sorted(set(worker_owners(self.scope['session_id'], operation, payload)))
        # The owner refuses a reference over its aggregate budget only after every chunk is held, which
        # would leave an unreplayable pending receipt. Refuse the whole plan here, before the first send.
        if (sum(len(chunks) for chunks in plan.values()) > MAX_STAGED_CHUNKS
                or sum(_encoded_size(chunk) for chunks in plan.values() for chunk in chunks) > MAX_STAGED_BYTES):
            self._latch_capacity_refusal(operation, payload)
        token, staged, out = secrets.token_hex(16), {}, dict(payload)
        for field, chunks in plan.items():
            for index, chunk in enumerate(chunks):
                self._apply('compression.stage', dict(token=token, field=field, index=index, rows=chunk,
                                                     owners=owners, operation=operation))
            staged[field] = len(chunks)
            out[field] = []
        out['staged'] = {'token': token, 'fields': staged}
        return out

    def _append_compression_messages(self, session_id, messages, compression_lock_holder,
                                     turn_lease_holder, turn_lease_ttl_seconds):
        self._session(session_id)
        result = self._apply('compression.append', dict(messages=messages,
            compression_lock_holder=compression_lock_holder, turn_lease_holder=turn_lease_holder,
            turn_lease_ttl_seconds=turn_lease_ttl_seconds))
        from agent.runtime_session_store import apply_row_annotations
        apply_row_annotations(messages, result['annotations'])
        return result['count']

    def get_session(self, session_id):
        if session_id != self.scope['session_id']:
            from agent.runtime_session_store import WorkerPersistenceError
            ids = self._apply('compression.lineage', {'target': self.scope['session_id']})['readable_ids']
            if session_id not in ids:
                raise WorkerPersistenceError('permission_denied')
        return self._apply('compression.context', {'target': session_id})['session']

    def get_compression_lineage(self, session_id):
        return self._apply('compression.lineage', {'target': session_id})['lineage']

    def get_conversation_root(self, session_id):
        return self._apply('compression.lineage', {'target': session_id})['root']

    def get_tool_rotation_root(self, session_id):
        return self._apply('compression.lineage', {'target': session_id})['tool_root']

    def get_compression_tip(self, session_id):
        return self._apply('compression.lineage', {'target': session_id})['tip']

    def resolve_resume_session_id(self, session_id):
        return self._apply('compression.lineage', {'target': session_id})['resume']

    def declared_scope_identity(self, session_id):
        return tuple(self._apply('compression.lineage', {'target': session_id})['identity'])

    def is_explicit_fork_child(self, session_id):
        return self.declared_scope_identity(session_id)[0]

    def latest_conversation_boundary(self, session_key, source):
        return self._apply('compression.boundary', {'session_key': session_key, 'source': source})['value']

    def get_messages_as_conversation(self, session_id, include_ancestors=False, include_inactive=False,
                                     repair_alternation=False, include_row_ids=False, include_compacted=False,
                                     resident_only=False):
        if resident_only:
            # A worker has no resident writer connection; fail like an unavailable local one.
            raise RuntimeError("Resident session read unavailable")
        return self._apply('compression.history', dict(target=session_id, include_ancestors=include_ancestors,
            include_inactive=include_inactive, repair_alternation=repair_alternation,
            include_row_ids=include_row_ids, include_compacted=include_compacted))['messages']

    def get_active_message_watermark(self, session_id):
        self._session(session_id)
        return self._apply('compression.watermark', {})['value']

    def archive_and_compact(self, session_id, compacted_messages, model_config_patch=None,
                            watermark=None, lock_holder=None, tail_count=0, carried_messages=None,
                             covered_ids=None, unresolved_held=None, held_messages=None, held_for_cas=None,
                             *, best_effort=False):
        self._session(session_id)
        # A carried message names an exact durable original (its _row_id) to rewind rather than
        # archive (#118900); the owner resolves identities against its own store. Held-row
        # coverage travels the same way: the owner proves it inside the commit transaction.
        carried = [dict(m) for m in carried_messages or [] if isinstance(m, dict)]
        unresolved = None if unresolved_held is None else [dict(m) for m in unresolved_held if isinstance(m, dict)]
        # The lease-less staleness fence (#124102): the owner re-verifies the caller's held rows
        # inside its commit transaction. The projection keeps the closed handoff fields plus the
        # persistence marker the CAS compare reads; anything else stays worker-local.
        from hermes_state_runtime import HANDOFF_MESSAGE_FIELDS
        cas = None if held_for_cas is None else [
            {k: v for k, v in m.items()
             if k in HANDOFF_MESSAGE_FIELDS or k == '_db_persisted'}
            for m in held_for_cas if isinstance(m, dict)]
        payload = dict(
            messages=_handoff_rows(compacted_messages),
            model_config_patch=model_config_patch, watermark=watermark, lock_holder=lock_holder,
            tail_count=tail_count, carried_messages=carried, covered_ids=covered_ids,
            unresolved_held=unresolved,
            held_messages=None if held_messages is None else _handoff_rows(held_messages),
            held_for_cas=cas)
        # An optional prune stays refused when it is too big (its caller keeps the original transcript);
        # only a compaction that must land is staged.
        if best_effort:
            self._require_public_consumer('compression.archive', payload)
            self._refuse_over_row_limit('compression.archive', payload, latch=False)
        result = self._apply('compression.archive', payload if best_effort else self._stage_oversized('compression.archive', payload),
                             best_effort=best_effort)
        if 'stale_held_history' in result:
            from agent.context_compressor import StaleHeldHistory
            raise StaleHeldHistory(result['stale_held_history'])
        from agent.runtime_session_store import apply_row_annotations
        apply_row_annotations(compacted_messages, result['annotations'])
        # Adopt the committed generation as the owner stored it: one dict per message_uid.
        from hermes_state_identity import _newest_message_uid_rows
        compacted_messages[:] = _newest_message_uid_rows(compacted_messages)
        # The worker's local context version (the prompt-cache clock's compaction witness): every
        # in-place rewrite archives through here, a prune or micro-compaction included.
        self.context_rewrites = getattr(self, 'context_rewrites', 0) + 1
        return result['value']

    def archive_and_compact_best_effort(self, *args, **kwargs):
        """Optional prune only: an unsent capacity rejection must not poison the turn."""
        return self.archive_and_compact(*args, **kwargs, best_effort=True)

    def rewrite_pruned_rows(self, session_id, changes, *, model_config_patch=None,
                            turn_lease_holder=None, turn_lease_ttl_seconds=300.0):
        """Rewrite only changed durable rows through the owner's prune transaction.

        Proactive pruning edits a few tool rows in place. Sending the whole compacted transcript
        through ``compression.archive`` can exceed the worker frame and payload bounds even though
        the actual durable change is small. The request is optional work, so it goes best-effort: a
        capacity refusal raises without poisoning the store for the turn's mandatory writes.
        """
        self._session(session_id)
        result = self._apply('compression.prune.rewrite', dict(
            changes=[_prune_pair(original, replacement) for original, replacement in changes],
            model_config_patch=model_config_patch,
            turn_lease_holder=turn_lease_holder,
            turn_lease_ttl_seconds=turn_lease_ttl_seconds,
        ), best_effort=True)
        refused = result.get('prune_rewrite_refused')
        if refused is not None:
            from hermes_state_errors import PruneRowStaleError, PruneRowUnresolvedError
            raise (PruneRowStaleError if refused == 'stale' else PruneRowUnresolvedError)(result.get('detail', refused))
        from agent.runtime_session_store import apply_row_annotations
        apply_row_annotations([pair[1] for pair in changes], result['annotations'])
        if result['value']:
            # The prompt-cache clock's compaction witness, as archive_and_compact keeps it.
            self.context_rewrites = getattr(self, 'context_rewrites', 0) + 1
        return result['value']

    def publish_compression_child(self, *, parent_session_id, child_session_id, source, messages,
            model=None, model_config=None, system_prompt=None, cwd=None, profile_name=None,
            compression_lock_holder=None, require_compression_lease=True, require_lease_refresh=False,
            lease_ttl_seconds=300.0, watermark=None, watermark_ceiling=None):
        self._session(parent_session_id)
        result = self._apply('compression.publish', self._stage_oversized('compression.publish', dict(
            child_session_id=child_session_id, source=source,
            messages=_handoff_rows(messages), model=model, model_config=model_config, system_prompt=system_prompt,
            cwd=cwd, profile_name=profile_name, compression_lock_holder=compression_lock_holder,
            require_compression_lease=require_compression_lease, require_lease_refresh=require_lease_refresh,
            lease_ttl_seconds=lease_ttl_seconds, watermark=watermark, watermark_ceiling=watermark_ceiling)))
        from agent.runtime_session_store import apply_row_annotations
        apply_row_annotations(messages, result['annotations'])
        from hermes_state_identity import _newest_message_uid_rows
        messages[:] = _newest_message_uid_rows(messages)

    def _compression_receipt_journal(self, candidate, result):
        assignment = result.get('worker_assignment')
        if assignment:
            from agent.runtime_session_store import WorkerPersistenceError
            if assignment['parent'] != self.scope['session_id']:
                raise WorkerPersistenceError('outbox_scope_mismatch')
            candidate = dict(candidate, scope=dict(self.scope, session_id=assignment['session_id']))
        return candidate

    def try_acquire_compression_lock(self, session_id, holder, ttl_seconds=300.0):
        self._session(session_id)
        return self._apply('compression.lock.acquire', {'holder': holder, 'ttl_seconds': ttl_seconds})['value']

    def refresh_compression_lock(self, session_id, holder, ttl_seconds=300.0):
        self._session(session_id)
        return self._apply('compression.lock.renew', {'holder': holder, 'ttl_seconds': ttl_seconds})['value']

    def reopen_orphaned_compression_session(self, session_id):
        self._session(session_id)
        return self._apply('compression.reopen', {})['value']

    def release_compression_lock(self, session_id, holder):
        self._apply('compression.cleanup', {'target': session_id, 'holder': holder})

    def get_compression_lock_holder(self, session_id):
        self._session(session_id)
        return self._apply('compression.lock.holder', {})['value']

    def record_compression_failure_cooldown(self, session_id, cooldown_until, error=None):
        self._session(session_id)
        self._apply('compression.cooldown.record', {'cooldown_until': cooldown_until, 'error': error})

    def restore_compression_failure_cooldown_row(self, session_id, snapshot):
        self._session(session_id)
        self._apply('compression.cooldown.restore', {'snapshot': snapshot})

    def clear_compression_failure_cooldown(self, session_id):
        self._session(session_id)
        self._apply('compression.cooldown.clear', {})

    def set_compression_fallback_streak(self, session_id, streak):
        self._session(session_id)
        self._apply('compression.fallback', {'value': max(0, int(streak))})

    def set_compression_ineffective_count(self, session_id, count):
        self._session(session_id)
        self._apply('compression.ineffective', {'value': max(0, int(count))})

    def set_compression_recovery_deadline(self, session_id, deadline):
        self._session(session_id)
        try:
            value = max(0.0, float(deadline or 0.0))
        except (TypeError, ValueError):
            value = 0.0
        self._apply('compression.recovery', {'value': value or None})
