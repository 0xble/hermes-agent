"""A compaction handoff larger than one worker receipt still lands atomically, and a refusal is sticky like any mandatory write."""
import json
import os

import pytest

from agent.runtime_session_journal import OutboxCapacityError

OVER_ENTRY_LIMIT = 4 * 1024 * 1024


def _rows(count, size, role='assistant'):
    # Random hex does not compress, so the journal cannot hide an oversized entry behind gzip.
    return [{'role': role, 'content': os.urandom(size // 2).hex()} for _ in range(count)]


def _stage_keys(db, *, chunks_only=False):
    keys = [row[0] for row in db._read_all("SELECT key FROM state_meta WHERE key LIKE 'worker.stage.v1.%'")]
    return [key for key in keys if not (chunks_only and key.endswith('/binding'))]


def test_in_place_archive_over_the_entry_limit_commits_atomically(worker):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    compacted = _rows(6, 900_000)
    assert len(json.dumps(compacted).encode()) > OVER_ENTRY_LIMIT
    assert store.archive_and_compact('owned', compacted, tail_count=0, model_config_patch=None) == 6
    assert store.failure is None and store.journal['pending'] == []
    assert [m['content'] for m in db.get_messages_as_conversation('owned')] == [m['content'] for m in compacted]
    assert db._read_one("SELECT COUNT(*) FROM messages WHERE session_id='owned' AND compacted=1")[0] == 1
    assert _stage_keys(db) == []
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'after'}])


def test_rotation_over_the_entry_limit_publishes_the_whole_child(worker):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'before'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    compacted = _rows(6, 900_000)
    store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
        messages=compacted, system_prompt='prefix', compression_lock_holder='holder')
    assert store.scope['session_id'] == 'child' and store.failure is None
    assert [m['content'] for m in db.get_messages_as_conversation('child')] == [m['content'] for m in compacted]
    assert _stage_keys(db) == []


@pytest.mark.parametrize('shape', ['monitor-242k', 'session-1m'])
def test_a_prepared_split_of_a_real_session_shape_publishes_the_whole_child(worker, shape):
    # Serialized sizes of the two live failures, rebuilt read-only from state.db: the ~242k-token monitor
    # session (229 rows, 4,504,567 bytes, largest row 133,139) and the ~1M-token session (217 rows, 5,242,236).
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'before'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    rows = (_rows(228, 19_100) + _rows(1, 133_000)) if shape == 'monitor-242k' else _rows(217, 24_100)
    assert len(json.dumps(rows).encode()) > OVER_ENTRY_LIMIT
    store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
        messages=rows, system_prompt='prefix', compression_lock_holder='holder')
    assert store.scope['session_id'] == 'child' and store.failure is None and store.journal['pending'] == []
    assert [m['content'] for m in db.get_messages_as_conversation('child')] == [m['content'] for m in rows]
    assert _stage_keys(db) == []
    store.append_messages_batch('child', [{'role': 'user', 'content': 'after'}])
    assert store.failure is None


def test_a_single_row_the_owner_cannot_take_is_refused_and_latches_the_failure(worker):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    with pytest.raises(OutboxCapacityError):
        store.archive_and_compact('owned', _rows(1, OVER_ENTRY_LIMIT + 200_000), tail_count=0, model_config_patch=None)
    # Mandatory like the receipt it belongs to: a caller that swallows the error still sees it at flush.
    assert store.failure == 'outbox_full' and store.journal['pending'] == []
    assert [m['content'] for m in db.get_messages_as_conversation('owned')] == ['old']
    with pytest.raises(Exception, match='outbox_full'):
        store.append_messages_batch('owned', [{'role': 'user', 'content': 'next turn'}])


def test_a_missing_staged_chunk_is_refused_and_nothing_is_consumed(worker):
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    store._apply('compression.stage', dict(token='a' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=['owned'], operation='compression.archive'))
    payload = {'messages': [], 'model_config_patch': None, 'watermark': None, 'lock_holder': None,
               'tail_count': 0, 'staged': {'token': 'a' * 32, 'fields': {'messages': 2}}}
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'],
                                operation='compression.archive', payload=payload)
    # Chunk 0 is still staged and the transcript is unchanged: a refusal consumes nothing.
    assert len(_stage_keys(db, chunks_only=True)) == 1
    assert [m['content'] for m in db.get_messages_as_conversation('owned')] == ['old']


def test_a_reference_over_the_staged_budget_is_refused_before_any_chunk_is_decoded(worker, monkeypatch):
    import hermes_state_worker_compression as wc
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    for index in range(3):
        store._apply('compression.stage', dict(token='e' * 32, field='messages', index=index, rows=_rows(1, 4_000), owners=['owned'], operation='compression.archive'))
    monkeypatch.setattr(wc, 'MAX_STAGED_BYTES', 10_000)
    decoded = []
    real = wc.json.loads
    monkeypatch.setattr(wc.json, 'loads', lambda value: (decoded.append(value) if value.startswith('[') else None, real(value))[1])
    payload = {'messages': [], 'model_config_patch': None, 'watermark': None, 'lock_holder': None,
               'tail_count': 0, 'staged': {'token': 'e' * 32, 'fields': {'messages': 3}}}
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'],
                                operation='compression.archive', payload=payload)
    assert decoded == [] and len(_stage_keys(db, chunks_only=True)) == 3
    assert [m['content'] for m in db.get_messages_as_conversation('owned')] == ['old']


@pytest.mark.parametrize('private', ['private-child', 'private-provenance'])
def test_oversized_publish_to_a_private_owner_writes_nothing(worker, monkeypatch, private):
    from agent.incognito import register_session
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'before'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    register_session(private)
    saves, calls = [], []
    save, rpc = store._save, store.rpc
    monkeypatch.setattr(store, '_save', lambda journal, **kw: (saves.append(journal), save(journal, **kw))[1])
    monkeypatch.setattr(store, 'rpc', lambda method, **params: (calls.append(params), rpc(method, **params))[1])
    try:
        before = tuple(db._conn.iterdump())
        with pytest.raises(Exception, match='privacy_denied'):
            store.publish_compression_child(parent_session_id='owned', child_session_id='private-child' if private == 'private-child' else 'child', source='cli',
                messages=_rows(6, 900_000), system_prompt='prefix', compression_lock_holder='holder',
                model_config={'_compressed_from': private} if private == 'private-provenance' else None)
        # Neither a journal save, an RPC, nor state_meta ever received a transcript byte.
        assert not saves and not calls and _stage_keys(db) == []
        assert tuple(db._conn.iterdump()) == before
    finally:
        register_session(private, False)


@pytest.mark.parametrize('shape', ['rows', 'bytes'])
def test_an_over_limit_private_publish_is_denied_without_poisoning_the_public_worker(worker, shape):
    from agent.incognito import register_session
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'before'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    register_session('private-child')
    # Over the row limit, or over the staged byte budget: either capacity rejection would latch.
    rows = _rows(1001, 2_500) if shape == 'rows' else _rows(40, 900_000)
    try:
        with pytest.raises(Exception, match='privacy_denied'):
            store.publish_compression_child(parent_session_id='owned', child_session_id='private-child', source='cli',
                messages=rows, system_prompt='prefix', compression_lock_holder='holder')
        assert store.failure is None and store.journal['pending'] == [] and _stage_keys(db) == []
        store.append_messages_batch('owned', [{'role': 'user', 'content': 'after'}])
        assert store.failure is None and store.journal['pending'] == []
    finally:
        register_session('private-child', False)


@pytest.mark.parametrize('shape', ['rows', 'bytes'])
def test_a_consumer_that_turns_private_after_the_early_check_is_denied_without_latching(worker, monkeypatch, shape):
    from agent.incognito import register_session
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'before'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    early = store._require_public_consumer

    def check_then_turn_private(operation, payload):
        early(operation, payload)
        register_session('child')  # the child turns private between the preflight and the capacity refusal

    monkeypatch.setattr(store, '_require_public_consumer', check_then_turn_private)
    rows = _rows(1001, 2_500) if shape == 'rows' else _rows(40, 900_000)
    try:
        with pytest.raises(Exception, match='privacy_denied'):
            store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
                messages=rows, system_prompt='prefix', compression_lock_holder='holder')
        assert store.failure is None and store.journal['pending'] == [] and _stage_keys(db) == []
        store.append_messages_batch('owned', [{'role': 'user', 'content': 'after'}])
        assert store.failure is None
    finally:
        register_session('child', False)


@pytest.mark.parametrize('prior', ['failure', 'pending'])
def test_a_capacity_refusal_never_overwrites_an_earlier_failure_or_pending_receipt(worker, prior):
    from agent.runtime_session_store import WorkerPersistenceError
    _, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    if prior == 'failure':
        store.failure = 'worker_answer_timeout'
    else:
        store.journal = dict(store.journal, pending=[{'sequence': store.journal['next_sequence'],
                                                      'operation': 'session.touch', 'payload': {}}])
    expected = 'worker_answer_timeout' if prior == 'failure' else 'pending_receipt'
    with pytest.raises(WorkerPersistenceError, match=expected):
        store.archive_and_compact('owned', [{'role': 'assistant', 'content': 'x'} for _ in range(1001)],
                                  tail_count=0, model_config_patch=None)
    assert store.failure == ('worker_answer_timeout' if prior == 'failure' else None)


def test_a_chunk_whose_owners_omit_the_assigned_session_is_refused(worker):
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    # Staged on the parent naming only the future child: after rotation the token namespace follows the
    # execution, so a child archive would match this binding although the stage's assigned owner differed.
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'], operation='compression.stage',
                                payload=dict(token='a' * 32, field='messages', index=0, rows=_rows(1, 1_000),
                                             owners=['child'], operation='compression.archive'))
    assert _stage_keys(db) == []


def _publish_payload(token, count=1):
    return {'child_session_id': 'child', 'source': 'cli', 'messages': [], 'model': None, 'model_config': None,
            'system_prompt': 'p', 'cwd': None, 'profile_name': None, 'compression_lock_holder': 'holder',
            'require_compression_lease': True, 'require_lease_refresh': False, 'lease_ttl_seconds': 300.0,
            'watermark': None, 'watermark_ceiling': None, 'staged': {'token': token, 'fields': {'messages': count}}}


def _archive_payload(token, count=1):
    return {'messages': [], 'model_config_patch': None, 'watermark': None, 'lock_holder': None,
            'tail_count': 0, 'staged': {'token': token, 'fields': {'messages': count}}}


def test_a_chunk_cannot_be_staged_under_a_token_bound_to_other_owners(worker):
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    store._apply('compression.stage', dict(token='f' * 32, field='messages', index=0, rows=_rows(1, 1_000),
                                           owners=['owned'], operation='compression.archive'))
    # Sent straight to the owner, so the refusal does not leave a pending receipt behind.
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'], operation='compression.stage',
                                payload=dict(token='f' * 32, field='messages', index=1, rows=_rows(1, 1_000),
                                             owners=['owned', 'someone-else'], operation='compression.archive'))
    assert len(_stage_keys(db, chunks_only=True)) == 1


def test_a_receipt_of_another_operation_cannot_consume_the_staged_chunks(worker):
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    # Staged for an archive under the very owner set the publish below names, so only the operation differs.
    store._apply('compression.stage', dict(token='f' * 32, field='messages', index=0, rows=_rows(1, 1_000),
                                           owners=['child', 'owned'], operation='compression.archive'))
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'],
                                operation='compression.publish', payload=_publish_payload('f' * 32))
    assert len(_stage_keys(db, chunks_only=True)) == 1
    assert [m['content'] for m in db.get_messages_as_conversation('owned')] == ['old']


def test_a_receipt_naming_other_owners_cannot_consume_the_staged_chunks(worker):
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    store._apply('compression.stage', dict(token='f' * 32, field='messages', index=0, rows=_rows(1, 1_000),
                                           owners=['owned', 'someone-else'], operation='compression.archive'))
    # The same operation, but its owner set is the session alone, not the one the chunks were staged for.
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'],
                                operation='compression.archive', payload=_archive_payload('f' * 32))
    assert len(_stage_keys(db, chunks_only=True)) == 1


def test_a_chunk_staged_on_the_parent_cannot_be_consumed_by_the_child_with_the_same_owner_set(worker):
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'before'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    # Staged on the parent for a publish whose owner set is {owned, child, grand}.
    store._apply('compression.stage', dict(token='c' * 32, field='messages', index=0, rows=_rows(1, 1_000),
                                           owners=['child', 'grand', 'owned'], operation='compression.publish'))
    # The parent rotates to the child through a different handoff; the token namespace follows the execution.
    store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
        messages=[{'role': 'user', 'content': 'handoff'}], system_prompt='prefix', compression_lock_holder='holder')
    assert store.scope['session_id'] == 'child' and store.failure is None
    assert store.try_acquire_compression_lock('child', 'holder')
    # The child's publish reproduces the same owner set through provenance, but the assigned session differs.
    payload = dict(_publish_payload('c' * 32), child_session_id='grand', model_config={'_compressed_from': 'owned'})
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'],
                                operation='compression.publish', payload=payload)
    assert db.get_messages_as_conversation('grand') == []


def test_consuming_a_token_leaves_none_of_its_chunks_behind(worker):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    for index in range(2):
        store._apply('compression.stage', dict(token='7' * 32, field='messages', index=index, rows=_rows(1, 1_000),
                                               owners=['owned'], operation='compression.archive'))
    # The receipt references chunk 0 only. Chunk 1 must not outlive the binding it was staged under.
    store._apply('compression.archive', _archive_payload('7' * 32))
    assert _stage_keys(db) == []


def test_finishing_an_execution_never_drops_another_executions_chunks(worker):
    from hermes_state_runtime import register_worker_execution, mutate_worker_execution
    db, store = worker
    db.create_session('other-session', 'cli')
    other = dict(epoch=store.scope['epoch'], execution_id='worker/other', session_id='other-session', generation=0)
    register_worker_execution(db, **other, kind='compute', adoption_secret='secret')
    other_store = type(store)(lambda method, **p: mutate_worker_execution(db, **p), other, store.path.parent / 'other')
    other_store._apply('compression.stage', dict(token='9' * 32, field='messages', index=0, rows=_rows(1, 1_000),
                                                 owners=['other-session'], operation='compression.archive'))
    store.finish()
    assert len(_stage_keys(db, chunks_only=True)) == 1  # the chunk of 'worker/other' survive 'worker' finishing


@pytest.mark.parametrize('limit', ['MAX_STAGED_BYTES', 'MAX_STAGED_CHUNKS'])
def test_a_plan_the_owner_would_refuse_is_refused_before_the_first_chunk(worker, monkeypatch, limit):
    import hermes_state_worker_compression as wc
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    # 6 chunks of ~0.9 MB each: only the patched limit is exceeded, so each branch is proven alone.
    monkeypatch.setattr(wc, limit, 4 * 1024 * 1024 if limit == 'MAX_STAGED_BYTES' else 2)
    _assert_refused_without_a_send(db, store, monkeypatch, _rows(6, 900_000))


def test_a_handoff_over_the_owners_row_limit_is_refused_before_the_first_chunk(worker, monkeypatch):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    rows = _rows(1001, 2_500)
    assert len(json.dumps(rows).encode()) > 2 * 1024 * 1024
    _assert_refused_without_a_send(db, store, monkeypatch, rows)


def _assert_refused_without_a_send(db, store, monkeypatch, rows):
    calls = []
    rpc = store.rpc
    monkeypatch.setattr(store, 'rpc', lambda method, **params: (calls.append(params), rpc(method, **params))[1])
    with pytest.raises(OutboxCapacityError):
        store.archive_and_compact('owned', rows, tail_count=0, model_config_patch=None)
    # Nothing was sent, so no pending receipt is left that the owner could never accept.
    assert store.failure == 'outbox_full' and store.journal['pending'] == [] and not calls and _stage_keys(db) == []


def test_staged_chunks_survive_a_child_that_finishes_itself_and_die_with_the_owner(worker):
    # A child that finishes itself never reaches the live-child sweep, so its staged rows must
    # still be dropped; the owner's staged rows must not, until the owner itself ends.
    from hermes_state_runtime import register_worker_execution, mutate_worker_execution
    db, store = worker
    db.create_session('child-session', 'subagent')
    child = dict(epoch=store.scope['epoch'], execution_id='worker/child:one', session_id='child-session', generation=0)
    register_worker_execution(db, **child, kind='child', adoption_secret='secret')
    child_store = type(store)(lambda method, **p: mutate_worker_execution(db, **p), child, store.path.parent / 'child')
    child_store._apply('compression.stage', dict(token='c' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=['child-session'], operation='compression.archive'))
    child_keys = set(_stage_keys(db))
    assert child_keys
    store._apply('compression.stage', dict(token='d' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=['owned'], operation='compression.archive'))
    owner_keys = set(_stage_keys(db)) - child_keys
    assert owner_keys
    child_store.finish()
    assert set(_stage_keys(db)) == owner_keys
    store.finish()
    assert _stage_keys(db) == []


def test_chunks_staged_for_an_abandoned_compaction_are_dropped_when_the_execution_ends(worker):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    store._apply('compression.stage', dict(token='b' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=['owned'], operation='compression.archive'))
    assert len(_stage_keys(db, chunks_only=True)) == 1
    store.finish()
    assert _stage_keys(db) == []


def test_every_multi_row_chunk_fits_the_budget_including_list_overhead():
    from agent.runtime_session_compression import STAGE_CHUNK_BYTES, _encoded_size, _stage_chunks
    base = _encoded_size({'role': 'assistant', 'content': ''})
    # Two rows whose own encoded sizes sum to just under the budget: only the enclosing brackets and
    # separator push the joined list over it, so a packer that ignored them would keep both together.
    first = {'role': 'assistant', 'content': 'a' * (500_000 - base)}
    second = {'role': 'assistant', 'content': 'b' * (STAGE_CHUNK_BYTES - 1 - 500_000 - base)}
    assert _encoded_size(first) + _encoded_size(second) == STAGE_CHUNK_BYTES - 1
    assert _encoded_size([first, second]) > STAGE_CHUNK_BYTES
    chunks = _stage_chunks([first, second])
    assert chunks == [[first], [second]] and all(_encoded_size(chunk) <= STAGE_CHUNK_BYTES for chunk in chunks)


def test_a_best_effort_archive_over_the_row_limit_is_refused_without_latching(worker, monkeypatch):
    _, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    rows = [{'role': 'assistant', 'content': 'x'} for _ in range(1001)]
    calls = []
    rpc = store.rpc
    monkeypatch.setattr(store, 'rpc', lambda method, **params: (calls.append(params), rpc(method, **params))[1])
    with pytest.raises(OutboxCapacityError):
        store.archive_and_compact_best_effort('owned', rows, tail_count=0, model_config_patch=None)
    # Optional work: nothing sent, no pending receipt, and the next mandatory write still lands.
    assert store.failure is None and store.journal['pending'] == [] and not calls
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'next'}])
    assert store.failure is None and store.journal['pending'] == []


def test_a_short_row_list_over_the_owners_row_limit_is_refused_even_when_it_fits_inline(worker, monkeypatch):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    rows = [{'role': 'assistant', 'content': 'x'} for _ in range(1001)]
    assert len(json.dumps(rows).encode()) < 2 * 1024 * 1024
    _assert_refused_without_a_send(db, store, monkeypatch, rows)


def test_a_payload_with_nothing_to_stage_is_left_to_the_entry_cap(worker, monkeypatch):
    _, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    # Empty row lists, the size is all in a scalar: no reference may be emitted, as no chunk would bind it.
    sent = []
    monkeypatch.setattr(store, '_apply', lambda operation, payload, **kw: sent.append((operation, payload)) or {'value': None})
    payload = dict(messages=[], model_config_patch={'k': 'x' * (3 * 1024 * 1024)}, watermark=None, lock_holder=None, tail_count=0)
    assert store._stage_oversized('compression.archive', payload) is payload
    assert sent == []
