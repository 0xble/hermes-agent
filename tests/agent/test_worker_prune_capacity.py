"""A rejected best-effort prune must not turn the next turn flush into a fatal error."""
import copy

import pytest

from agent.runtime_session_store import RuntimeSessionStore
from tests.agent.pruning_helpers import _build, _compressor


@pytest.mark.parametrize('path', ['proactive', 'micro'])
@pytest.mark.parametrize('budget,chars', [(500, 9000), (4 * 1024 * 1024, 600_000)])
def test_proactive_prune_keeps_original_and_persistence_healthy(tmp_path, monkeypatch, caplog, budget, chars, path):
    calls = []
    def owner(method, **params):
        calls.append(params)
        return {'value': True}
    store = RuntimeSessionStore(owner, {'session_id': 's'}, tmp_path / 'outbox', max_bytes=budget)
    compressor = _compressor(proactive_prune_tokens=1, proactive_prune_min_result_chars=8000,
                             proactive_prune_min_reclaim_tokens=0)
    compressor._session_db, compressor._session_id = store, 's'
    # Exercise the archive fallback that a worker without rewrite_pruned_rows uses.
    monkeypatch.setattr('agent.context_compressor._archive_watermark_for', lambda *a, **k: None)
    monkeypatch.setattr('agent.conversation_compression_archive.coverage_for_commit', lambda *a, **k: (None, None))
    monkeypatch.setattr(compressor, '_rewrite_pruned_rows_in_place', lambda *a, **k: None)
    messages = _build(8, big_indices={0, 1, 2, 3}, big_chars=chars)
    original = copy.deepcopy(messages)
    try:
        if path == 'proactive':
            result, count = compressor.prune_tool_results_only(messages, current_tokens=1_000_000)
            assert result is messages and count == 0 and messages == original
            assert 'keeping the original transcript: outbox_full' in caplog.text
        else:
            assert compressor._sync_micro_compact_to_db(messages, held=messages) == 'archive_capacity'
            assert messages == original
        assert calls == [] and store.failure is None
        assert store.journal['pending'] == [] and store.journal['next_sequence'] == 1
        store.queue_token_counts('s', input_tokens=1)
        assert store.refresh_session_turn_lease('s', 'holder')
        assert store.flush_token_counts()
    finally:
        store.close()


def test_worker_rewrites_pruned_rows_without_handing_off_the_transcript(tmp_path):
    from hermes_state import SessionDB
    from hermes_state_runtime import mutate_worker_execution, register_worker_execution
    from tests.fakes.runtime_owner import begin_runtime_epoch

    db = SessionDB(tmp_path / 'state.db')
    db.create_session('owned', 'cli')
    epoch = begin_runtime_epoch(db, instance_id='fixture')
    scope = dict(epoch=int(epoch), execution_id='worker', session_id='owned', generation=0)
    register_worker_execution(db, epoch=int(epoch), execution_id='worker', session_id='owned',
                              generation=0, kind='compute', adoption_secret='test-secret')
    owner = lambda method, **params: mutate_worker_execution(db, **params)
    store = RuntimeSessionStore(owner, scope, tmp_path / 'outbox')
    try:
        rows = [
            {'role': 'tool', 'content': 'x' * 200_000, 'tool_call_id': f'call-{n}'}
            for n in range(22)
        ]
        for row in rows:
            store.append_messages_batch('owned', [row])
        row = rows[-1]
        replacement = {**row, 'content': '[pruned tool result]'}
        store.rewrite_pruned_rows('owned', [(row, replacement)])
        assert db.get_messages_as_conversation('owned')[-1]['content'] == '[pruned tool result]'
        assert db._read_one(
            "SELECT COUNT(*) FROM messages WHERE session_id=? AND active=0 AND compacted=1",
            ('owned',),
        )[0] == 1
    finally:
        store.close()
        db.close()


def test_worker_proactive_prune_uses_row_rewrite_not_transcript_archive(tmp_path):
    from hermes_state import SessionDB
    from hermes_state_runtime import mutate_worker_execution, register_worker_execution
    from tests.fakes.runtime_owner import begin_runtime_epoch

    db = SessionDB(tmp_path / 'state.db')
    db.create_session('owned', 'cli')
    epoch = begin_runtime_epoch(db, instance_id='fixture')
    scope = dict(epoch=int(epoch), execution_id='worker', session_id='owned', generation=0)
    register_worker_execution(db, epoch=int(epoch), execution_id='worker', session_id='owned',
                              generation=0, kind='compute', adoption_secret='test-secret')
    operations = []

    def owner(method, **params):
        operations.append(params['operation'])
        return mutate_worker_execution(db, **params)

    store = RuntimeSessionStore(owner, scope, tmp_path / 'outbox')
    messages = _build(8, big_indices={0, 1, 2, 3}, big_chars=12_000)
    try:
        store.append_messages_batch('owned', messages)
        for message in messages:
            message['_db_persisted'] = True
        operations.clear()
        compressor = _compressor(proactive_prune_tokens=1, proactive_prune_min_result_chars=8_000,
                                 proactive_prune_min_reclaim_tokens=0)
        compressor._session_db, compressor._session_id = store, 'owned'
        pruned, count = compressor.prune_tool_results_only(messages, current_tokens=1_000_000)
        assert count > 0 and pruned is not messages
        assert 'compression.archive' not in operations
        assert 'compression.prune.rewrite' in operations
        assert db._read_one(
            "SELECT COUNT(*) FROM messages WHERE session_id=? AND active=0 AND compacted=1",
            ('owned',),
        )[0] == count
    finally:
        store.close()
        db.close()


def _owned_worker(tmp_path, **store_kw):
    from hermes_state import SessionDB
    from hermes_state_runtime import mutate_worker_execution, register_worker_execution
    from tests.fakes.runtime_owner import begin_runtime_epoch

    db = SessionDB(tmp_path / 'state.db')
    db.create_session('owned', 'cli')
    epoch = begin_runtime_epoch(db, instance_id='fixture')
    scope = dict(epoch=int(epoch), execution_id='worker', session_id='owned', generation=0)
    register_worker_execution(db, epoch=int(epoch), execution_id='worker', session_id='owned',
                              generation=0, kind='compute', adoption_secret='test-secret')
    sent = []

    def owner(method, **params):
        sent.append(params)
        return mutate_worker_execution(db, **params)

    return db, RuntimeSessionStore(owner, scope, tmp_path / 'outbox', **store_kw), sent


def test_worker_prune_of_many_large_results_fits_one_request_and_keeps_persistence_healthy(tmp_path):
    """No monkeypatched commit: 30 pruned results of 200 KB (about 6 MB of pruned bodies) go through the
    real in-place rewrite. The request names rows, it does not resend their bodies."""
    db, store, sent = _owned_worker(tmp_path)
    messages = _build(30, big_indices=set(range(30)), big_chars=200_000)
    try:
        for message in messages:  # one flush per message, as a turn persists them
            store.append_messages_batch('owned', [message])
        for message in messages:
            message['_db_persisted'] = True
        compressor = _compressor(proactive_prune_tokens=1, proactive_prune_min_result_chars=8_000,
                                 proactive_prune_min_reclaim_tokens=0)
        compressor._session_db, compressor._session_id = store, 'owned'
        sent.clear()
        pruned, count = compressor.prune_tool_results_only(messages, current_tokens=10_000_000)
        assert count >= 20 and pruned is not messages
        operations = [params['operation'] for params in sent]
        assert operations.count('compression.prune.rewrite') == 1 and 'compression.archive' not in operations
        assert store.failure is None and store.journal['pending'] == []
        assert store.context_rewrites == 1  # the prompt-cache clock's compaction witness
        live = [m['content'] for m in db.get_messages_as_conversation('owned') if m['role'] == 'tool']
        assert sum(len(c) for c in live) < 1_000_000
        store.queue_token_counts('owned', input_tokens=1)
        assert store.flush_token_counts()
    finally:
        store.close()
        db.close()


def test_worker_prune_rewrite_over_capacity_is_refused_without_poisoning_the_store(tmp_path):
    db, store, sent = _owned_worker(tmp_path, max_bytes=2_000)
    try:
        row = {'role': 'tool', 'content': 'x' * 500, 'tool_call_id': 'call-0'}
        store.append_messages_batch('owned', [row])
        sent.clear()
        # No digest, so the original travels whole and the request exceeds the tiny journal.
        bulky = {'role': 'tool', 'content': 'y' * 50_000, 'tool_call_id': 'call-0'}
        from agent.runtime_session_journal import OutboxCapacityError
        with pytest.raises(OutboxCapacityError):
            store.rewrite_pruned_rows('owned', [(bulky, {**bulky, 'content': '[pruned]'})])
        assert sent == [] and store.failure is None and store.journal['pending'] == []
        store.append_messages_batch('owned', [{'role': 'user', 'content': 'next turn'}])
        assert db.get_messages_as_conversation('owned')[-1]['content'] == 'next turn'
    finally:
        store.close()
        db.close()


@pytest.mark.parametrize('case', ['stale', 'unresolved'])
def test_worker_prune_rewrite_refusal_settles_as_a_typed_receipt(tmp_path, case):
    """The owner's skip/fallback signals reach the worker as their own types, and the entry settles:
    a raised refusal would stick as an opaque failure and replay on every re-adoption."""
    from hermes_state_errors import PruneRowStaleError, PruneRowUnresolvedError
    db, store, _ = _owned_worker(tmp_path)
    try:
        row = {'role': 'tool', 'content': 'original body', 'tool_call_id': 'call-0'}
        store.append_messages_batch('owned', [row])
        if case == 'stale':
            original = {'role': 'tool', 'content': 'a body another writer replaced', 'tool_call_id': 'call-0'}
            expected = PruneRowStaleError
        else:
            original = {'role': 'tool', 'content': 'original body', 'tool_call_id': 'call-missing'}
            expected = PruneRowUnresolvedError
        with pytest.raises(expected) as raised:
            store.rewrite_pruned_rows('owned', [(original, {**original, 'content': '[pruned]'})])
        if case == 'unresolved':
            assert not isinstance(raised.value, PruneRowStaleError)
        assert store.failure is None and store.journal['pending'] == []
        assert db.get_messages_as_conversation('owned')[-1]['content'] == 'original body'
        assert getattr(store, 'context_rewrites', 0) == 0
        store.append_messages_batch('owned', [{'role': 'user', 'content': 'next turn'}])
        assert db.get_messages_as_conversation('owned')[-1]['content'] == 'next turn'
    finally:
        store.close()
        db.close()


def test_worker_prune_rewrite_backfills_legacy_display_slots_before_carrying_one_over(tmp_path):
    db, store, _ = _owned_worker(tmp_path)
    try:
        rows = [{'role': 'tool', 'content': f'body {n}', 'tool_call_id': f'call-{n}'} for n in range(3)]
        store.append_messages_batch('owned', rows)
        db._write_sql("UPDATE messages SET display_identity = NULL, display_order = NULL WHERE session_id = ?",
                      ('owned',))
        store.rewrite_pruned_rows('owned', [(rows[1], {**rows[1], 'content': '[pruned]'})])
        assert [m['content'] for m in db.get_messages_as_conversation('owned')] == ['body 0', '[pruned]', 'body 2']
        missing = db._read_one(
            "SELECT COUNT(*) FROM messages WHERE session_id = ? AND (display_order IS NULL OR display_identity IS NULL)",
            ('owned',))[0]
        assert missing == 0
    finally:
        store.close()
        db.close()
