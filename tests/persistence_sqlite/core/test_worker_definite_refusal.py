"""A rejected sidecar must not consume the sequence or prevent a later transcript append."""

import json
from pathlib import Path

import pytest

from agent.runtime_session_store import WorkerPersistenceError
from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
from persistence.sqlite.conversation._store.messages import get_messages


def _capture_saves(store, monkeypatch):
    saved, save = [], store._save

    def traced_save(journal, **kwargs):
        encoded = json.dumps(journal).encode()
        result = save(journal, **kwargs)
        # Keep every completed save in RAM, including files later overwritten/deleted.
        saved.append(encoded)
        return result

    monkeypatch.setattr(store, '_save', traced_save)
    return saved


def _disk_contains(root, content):
    return any(content.encode() in path.read_bytes() for path in root.rglob('*') if path.is_file())


def test_sidecar_refusal_is_non_ack_and_next_transcript_replay_works(worker, monkeypatch):
    db, store = worker
    saved = _capture_saves(store, monkeypatch)
    prefix = 'PUBLIC_before_owner_refusal'
    rejected = 'PUBLIC_producer_bytes_refused_by_owner'
    assert store.append_messages_batch('owned', [{'role': 'user', 'content': prefix}]) == 1
    root = Path(db.db_path).parent
    assert any(prefix.encode() in value for value in saved)
    assert _disk_contains(root, prefix)
    before = tuple(db._conn.iterdump())
    rpc, calls = store.rpc, []

    def refusing_owner(method, **params):
        calls.append(params)
        # These bytes originated publicly. Exact public journal-before-send is required.
        assert any(rejected.encode() in value for value in saved)
        assert _disk_contains(store.path.parent, rejected)
        return rpc(method, **params)

    monkeypatch.setattr(store, 'rpc', refusing_owner)
    with pytest.raises((WorkerPersistenceError, RuntimeStoreError), match='^invalid_params$'):
        store._apply('session.sidecars', {'patch': {'_delegate_from': rejected}})
    assert len(calls) == 1
    assert tuple(db._conn.iterdump()) == before
    assert store.journal['pending'] == []
    assert store.journal['next_sequence'] == 2
    assert store.retry_pending() == []
    assert len(calls) == 1

    monkeypatch.setattr(store, 'rpc', rpc)
    public = [{'role': 'assistant', 'content': 'PUBLIC_after_owner_refusal'}]
    assert store.append_messages_batch('owned', public) == 1
    assert public[0]['_row_id'] == get_messages(db, 'owned')[-1]['id']
    # Replay exactly the committed public payload, without the caller's row annotations.
    receipt = calls[0] | {'operation': 'transcript.append', 'payload': {
        'messages': [{'role': 'assistant', 'content': public[0]['content']}], 'turn_lease_holder': None,
    }}
    result = rpc('worker.persist', **receipt)
    assert result['count'] == 1
    assert len(result['annotations']) == 1
    assert result['annotations'][0]['_row_id'] == public[0]['_row_id']
    assert [message['content'] for message in get_messages(db, 'owned')] == [prefix, public[0]['content']]
    assert [row[0] for row in db._read_all('SELECT sequence FROM worker_receipts ORDER BY sequence')] == [1, 2]
    assert db._read_one('SELECT last_sequence FROM worker_executions')[0] == 2
    assert store.journal['next_sequence'] == 3
    assert store.journal['pending'] == []
