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
    monkeypatch.setattr('agent.context_compressor._archive_watermark_for', lambda *a: None)
    monkeypatch.setattr('agent.conversation_compression_archive.coverage_for_commit', lambda *a: (None, None))
    monkeypatch.setattr(compressor, '_rewrite_pruned_rows_in_place', lambda *a: None)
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
