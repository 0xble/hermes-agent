"""A compaction handoff larger than one worker receipt still lands atomically, and a refusal is sticky like any mandatory write."""
import json
import os

import pytest

from agent.runtime_session_journal import OutboxCapacityError

OVER_ENTRY_LIMIT = 4 * 1024 * 1024


def _rows(count, size, role='assistant'):
    # Random hex does not compress, so the journal cannot hide an oversized entry behind gzip.
    return [{'role': role, 'content': os.urandom(size // 2).hex()} for _ in range(count)]


def _stage_keys(db):
    return [row[0] for row in db._read_all("SELECT key FROM state_meta WHERE key LIKE 'worker.stage.v1.%'")]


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
    store._apply('compression.stage', dict(token='a' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=[]))
    payload = {'messages': [], 'model_config_patch': None, 'watermark': None, 'lock_holder': None,
               'tail_count': 0, 'staged': {'token': 'a' * 32, 'fields': {'messages': 2}}}
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'],
                                operation='compression.archive', payload=payload)
    # Chunk 0 is still staged and the transcript is unchanged: a refusal consumes nothing.
    assert len(_stage_keys(db)) == 1
    assert [m['content'] for m in db.get_messages_as_conversation('owned')] == ['old']


def test_a_reference_over_the_staged_budget_is_refused_before_any_chunk_is_decoded(worker, monkeypatch):
    import hermes_state_worker_compression as wc
    from hermes_state_runtime import RuntimeStoreError, mutate_worker_execution
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    for index in range(3):
        store._apply('compression.stage', dict(token='e' * 32, field='messages', index=index, rows=_rows(1, 4_000), owners=[]))
    monkeypatch.setattr(wc, 'MAX_STAGED_BYTES', 10_000)
    decoded = []
    real = wc.json.loads
    monkeypatch.setattr(wc.json, 'loads', lambda value: (decoded.append(value) if value.startswith('[') else None, real(value))[1])
    payload = {'messages': [], 'model_config_patch': None, 'watermark': None, 'lock_holder': None,
               'tail_count': 0, 'staged': {'token': 'e' * 32, 'fields': {'messages': 3}}}
    with pytest.raises(RuntimeStoreError, match='invalid_params'):
        mutate_worker_execution(db, **store.scope, sequence=store.journal['next_sequence'],
                                operation='compression.archive', payload=payload)
    assert decoded == [] and len(_stage_keys(db)) == 3
    assert [m['content'] for m in db.get_messages_as_conversation('owned')] == ['old']


def test_oversized_publish_to_a_private_child_writes_nothing(worker):
    from agent.incognito import register_session
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'before'}])
    assert store.try_acquire_compression_lock('owned', 'holder')
    register_session('private-child')
    try:
        before = tuple(db._conn.iterdump())
        with pytest.raises(Exception, match='privacy_denied'):
            store.publish_compression_child(parent_session_id='owned', child_session_id='private-child', source='cli',
                messages=_rows(6, 900_000), system_prompt='prefix', compression_lock_holder='holder')
        # Neither the journal nor state_meta ever received a transcript byte.
        assert store.journal['pending'] == [] and _stage_keys(db) == []
        assert tuple(db._conn.iterdump()) == before
    finally:
        register_session('private-child', False)


def test_staged_chunks_survive_a_child_that_finishes_itself_and_die_with_the_owner(worker):
    # A child that finishes itself never reaches the live-child sweep, so its staged rows must
    # still be dropped; the owner's staged rows must not, until the owner itself ends.
    from hermes_state_runtime import register_worker_execution, mutate_worker_execution
    db, store = worker
    db.create_session('child-session', 'subagent')
    child = dict(epoch=store.scope['epoch'], execution_id='worker/child:one', session_id='child-session', generation=0)
    register_worker_execution(db, **child, kind='child', adoption_secret='secret')
    child_store = type(store)(lambda method, **p: mutate_worker_execution(db, **p), child, store.path.parent / 'child')
    child_store._apply('compression.stage', dict(token='c' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=[]))
    store._apply('compression.stage', dict(token='d' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=[]))
    child_store.finish()
    keys = _stage_keys(db)
    assert all('/child:one/' not in key for key in keys) and any(key.startswith('worker.stage.v1.worker/') for key in keys)
    store.finish()
    assert _stage_keys(db) == []


def test_chunks_staged_for_an_abandoned_compaction_are_dropped_when_the_execution_ends(worker):
    db, store = worker
    store.append_messages_batch('owned', [{'role': 'user', 'content': 'old'}])
    store._apply('compression.stage', dict(token='b' * 32, field='messages', index=0, rows=_rows(1, 1_000), owners=[]))
    assert len(_stage_keys(db)) == 1
    store.finish()
    assert _stage_keys(db) == []
