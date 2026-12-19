"""A managed worker saves and clears its chat's prepared summary through its owner (#8072).

The prepared summary a closed chat saves lives in the session row's ``model_config``; a worker writes it as a
``session.sidecars`` receipt. A refused sidecar patch is a definite outcome (the owner rolled it back), so it
must not latch the worker's store: the close-time flush and the execution's finish still succeed.
"""
from types import SimpleNamespace

import pytest

from agent import prepared_compaction as pc
from agent.context_compressor_durable import DurableStateMixin
from agent.runtime_session_store import WorkerPersistenceError
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.conversation._store.sessions import get_session_model_config_value
from persistence.sqlite.workers._receipt import mutate_worker_execution
from tests.persistence_sqlite.workers._runtime_worker import setup_store


def _compressor(store):
    compressor = SimpleNamespace(_session_db=store, _session_id='owned', _persistence=None)
    compressor._durable_write = DurableStateMixin._durable_write.__get__(compressor)
    compressor._durable_read = DurableStateMixin._durable_read.__get__(compressor)
    return compressor


def _ready(session_id='owned'):
    state = pc.PreparedCompaction()
    state._entry = pc.PreparedSummary(session_id, 1, 4, (('user', None, 'd'),) * 4, 'SUMMARY', 'body')
    return state


def test_a_worker_saves_its_prepared_summary_at_chat_close_and_finishes(backend, scope_a, tmp_path):
    holder, store, _scope = setup_store(backend.open(scope_a), tmp_path)
    try:
        compressor = _compressor(store)
        _ready().save(compressor, 'chat closed', 'chat_closed')
        saved = get_session_model_config_value(holder, 'owned', pc.SAVED_SUMMARY_KEY)
        assert saved is not None and saved['summary'] == 'SUMMARY'
        store.flush_token_counts()  # the close-time flush that killed the worker
        restored = pc.PreparedCompaction()
        restored.restore(compressor)  # loads it once and clears the row
        assert restored._entry is not None and restored._entry.summary == 'SUMMARY'
        assert get_session_model_config_value(holder, 'owned', pc.SAVED_SUMMARY_KEY) is None
        restored.forget(compressor)
        store.flush_token_counts()
        store.finish()
    finally:
        store.close()


def test_a_refused_sidecar_patch_does_not_fail_the_worker(backend, scope_a, tmp_path):
    holder, store, _scope = setup_store(backend.open(scope_a), tmp_path)
    try:
        with pytest.raises(Exception, match='invalid_params'):
            store.patch_session_model_config('owned', {'_not_a_sidecar': 1})
        assert store.failure is None and store.journal['pending'] == []
        store.patch_session_model_config('owned', {'_usage_anchor': {'tokens': 1}})
        assert get_session_model_config_value(holder, 'owned', '_usage_anchor') == {'tokens': 1}
        store.flush_token_counts()
        store.finish()
    finally:
        store.close()


def test_the_owner_bounds_a_sidecar_patch(backend, scope_a, tmp_path):
    from persistence.workers.vocabulary import SIDECAR_PATCH_MAX_BYTES
    holder, store, _scope = setup_store(backend.open(scope_a), tmp_path)
    try:
        seq = store.journal["next_sequence"]
        oversized = {pc.SAVED_SUMMARY_KEY: {'summary': 'x' * SIDECAR_PATCH_MAX_BYTES}}
        with pytest.raises(AuthorityRefusal, match="invalid_params"):
            mutate_worker_execution(holder, **store.scope, sequence=seq, operation="session.sidecars",
                                    payload={"patch": oversized})
        with pytest.raises(WorkerPersistenceError, match='invalid_params'):
            store.patch_session_model_config('owned', {pc.SAVED_SUMMARY_KEY: "x" * (5 * SIDECAR_PATCH_MAX_BYTES)})
        assert store.failure is None and store.journal["next_sequence"] == seq
        assert store.journal["pending"] == []
        assert get_session_model_config_value(holder, 'owned', pc.SAVED_SUMMARY_KEY) is None
        store.flush_token_counts()
        store.finish()
    finally:
        store.close()


@pytest.mark.parametrize("operation,payload", [
    ("compression.archive", dict(messages=[{"role": "assistant", "content": "short"}],
                                 watermark=None, lock_holder=None, tail_count=0)),
    ("compression.prune.rewrite", dict(changes=[], turn_lease_holder=None, turn_lease_ttl_seconds=60)),
])
def test_summary_only_uses_the_bounded_sidecar_writer(backend, scope_a, tmp_path, operation, payload):
    holder, store, scope = setup_store(backend.open(scope_a), tmp_path)
    try:
        patch = {pc.SAVED_SUMMARY_KEY: {"summary": "saved"}}
        with pytest.raises(AuthorityRefusal, match="invalid_params"):
            mutate_worker_execution(holder, **scope, sequence=store.journal["next_sequence"],
                                    operation=operation, payload=dict(payload, model_config_patch=patch))
        assert get_session_model_config_value(holder, "owned", pc.SAVED_SUMMARY_KEY) is None
        store.patch_session_model_config("owned", patch)
        assert get_session_model_config_value(holder, "owned", pc.SAVED_SUMMARY_KEY) == patch[pc.SAVED_SUMMARY_KEY]
    finally:
        store.close()


def test_lost_sidecar_ack_preserves_pending_entry_after_retry_refusal(backend, scope_a, tmp_path):
    holder, store, _scope = setup_store(backend.open(scope_a), tmp_path)
    original = store.rpc

    def lose_ack(method, **params):
        original(method, **params)
        raise TimeoutError("lost ack")

    def refuse_retry(method, **params):
        raise WorkerPersistenceError("invalid_params")

    try:
        store.rpc = lose_ack
        with pytest.raises(TimeoutError, match="lost ack"):
            store.patch_session_model_config("owned", {pc.SAVED_SUMMARY_KEY: {"summary": "saved"}})
        entry, = store.journal["pending"]
        assert get_session_model_config_value(holder, "owned", pc.SAVED_SUMMARY_KEY) == {"summary": "saved"}
        store.rpc = refuse_retry
        with pytest.raises(WorkerPersistenceError, match="invalid_params"):
            store.retry_pending()
        assert store.journal["pending"] == [entry]
        assert store.failure == "invalid_params"
        store.rpc = original
        assert len(store.retry_pending()) == 1
        assert store.failure is None and store.journal["pending"] == []
        store.finish()
    finally:
        store.rpc = original
        store.close()
