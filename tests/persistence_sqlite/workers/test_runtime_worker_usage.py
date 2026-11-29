import sqlite3
import pytest
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.sessions import create_session, get_session
from persistence.sqlite.conversation._store.usage import auxiliary_usage_by_task, update_token_counts
from persistence.sqlite.workers._executions import register_worker_execution
from persistence.sqlite.workers._receipt import mutate_worker_execution


def test_usage_receipt_includes_route_rows_and_rolls_back_on_receipt_failure(backend, scope_a):
    holder = backend.open(scope_a).holder()
    create_session(holder, 's', 'cli')
    epoch = begin_runtime_epoch(holder, instance_id='owner')
    scope = dict(epoch=epoch, execution_id='w', session_id='s', generation=0)
    register_worker_execution(holder, **scope, kind='compute', adoption_secret='private')
    payload = {'input_tokens': 13, 'output_tokens': 7, 'api_call_count': 1,
               'model': 'model-a', 'billing_provider': 'provider', 'estimated_cost_usd': 0.25}
    args = dict(**scope, sequence=1, operation='usage.main', payload=payload)
    receipt = mutate_worker_execution(holder, **args)
    assert mutate_worker_execution(holder, **args) == receipt
    assert get_session(holder, 's')['input_tokens'] == 13
    with holder._read_ctx() as conn:
        assert conn.execute('SELECT input_tokens FROM session_model_usage').fetchone()[0] == 13
    holder._execute_write(lambda c: c.execute("CREATE TRIGGER deny_receipt BEFORE INSERT ON worker_receipts BEGIN SELECT RAISE(ABORT, 'deny receipt'); END"))
    with pytest.raises(sqlite3.IntegrityError, match='deny receipt'):
        mutate_worker_execution(holder, **(args | {'sequence': 2}))
    assert get_session(holder, 's')['input_tokens'] == 13
    holder._execute_write(lambda c: c.execute('DROP TRIGGER deny_receipt'))
    aux = dict(**scope, sequence=2, operation='usage.auxiliary',
               payload={'task': 'compression', 'model': 'aux', 'input_tokens': 3})
    mutate_worker_execution(holder, **aux)
    mutate_worker_execution(holder, **aux)
    assert get_session(holder, 's')['input_tokens'] == 13
    with holder._read_ctx() as conn:
        assert conn.execute("SELECT input_tokens FROM session_model_usage WHERE task='compression'").fetchone()[0] == 3
    with pytest.raises(AuthorityRefusal, match='invalid_params'):
        mutate_worker_execution(holder, **(args | {'sequence': 3, 'payload': {'input_tokens': -1}}))


def test_worker_voice_turn_usage_counts_but_never_rewrites_the_session_route(backend, scope_a):
    """A managed worker's per-turn route (``task``) reaches the owner: totals count, the
    session's recorded model stays the one the user picked, and the per-task row is kept."""
    holder = backend.open(scope_a).holder()
    create_session(holder, 's', 'cli', model='main-model')
    epoch = begin_runtime_epoch(holder, instance_id='owner')
    scope = dict(epoch=epoch, execution_id='w', session_id='s', generation=0)
    register_worker_execution(holder, **scope, kind='compute', adoption_secret='private')
    payload = {'input_tokens': 10, 'api_call_count': 1, 'model': 'voice-model',
               'billing_provider': 'voicep', 'task': 'voice_chat'}
    mutate_worker_execution(holder, **scope, sequence=1, operation='usage.main', payload=payload)
    row = get_session(holder, 's')
    assert (row['input_tokens'], row['model']) == (10, 'main-model')
    assert auxiliary_usage_by_task(holder, 's')['voice_chat']['input_tokens'] == 10


# Fork cases relocated from tests/hermes_state/test_runtime_worker_usage.py.
@pytest.mark.parametrize('actual,absolute', [(None, False), (0.0, False), (None, True)])
def test_worker_billed_usage_matches_direct_cost_buckets(worker, actual, absolute):
    db, store = worker
    create_session(db, 'direct', 'cli')
    usage = dict(input_tokens=13, output_tokens=7, api_call_count=1,
                 model='model-a', billing_provider='provider', estimated_cost_usd=0.25,
                 actual_cost_usd=actual, cost_status='actual', cost_source='provider_cost_api',
                 absolute=absolute)
    for _ in range(2):
        update_token_counts(db, 'direct', **usage)
        store.queue_token_counts('owned', **usage)
    fields = 'input_tokens, output_tokens, api_call_count, estimated_cost_usd, actual_cost_usd, cost_status'
    direct = dict(db._read_one(f'SELECT {fields} FROM sessions WHERE id=?', ('direct',)))
    managed = dict(db._read_one(f'SELECT {fields} FROM sessions WHERE id=?', ('owned',)))
    assert managed == direct
    fields = 'input_tokens, output_tokens, api_call_count, estimated_cost_usd, actual_cost_usd, cost_status, cost_source'
    direct_routes = [dict(row) for row in db._read_all(
        f'SELECT {fields} FROM session_model_usage WHERE session_id=?', ('direct',))]
    managed_routes = [dict(row) for row in db._read_all(
        f'SELECT {fields} FROM session_model_usage WHERE session_id=?', ('owned',))]
    assert managed_routes == direct_routes
    assert len(managed_routes) == (0 if absolute else 1)
    if actual is None and not absolute:
        assert managed_routes[0]['actual_cost_usd'] == pytest.approx(0.5)
    if actual == 0.0:
        assert managed_routes[0]['actual_cost_usd'] == 0.0
    assert store.failure is None and store.journal['pending'] == []
