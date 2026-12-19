"""Session IDs in native input remain ordinary text. Automatic titles can reclaim an abandoned name."""
import json
from pathlib import Path

import pytest

from persistence.sqlite.authority import _admission_store, _mutation
from persistence.sqlite.conversation._store.sessions import create_session, end_session
from persistence.sqlite.conversation._store.titles import get_session_title, get_session_title_source, set_session_title
from persistence.sqlite.workers import _executions, _receipt
from persistence_assembly import open_persistence, profile_scope


class rt:
    """The runtime bodies this suite drives, on the store's holder (the record shapes the suite reads)."""
    claim_session_input = staticmethod(_admission_store.claim_session_input)
    settle_session_input = staticmethod(_admission_store.settle_session_input)
    register_worker_execution = staticmethod(_executions.register_worker_execution)
    mutate_worker_execution = staticmethod(_receipt.mutate_worker_execution)

    @staticmethod
    def admit_session_input(db, **kwargs):
        return _admission_store.admit_session_input(db, **kwargs)[0]

    @staticmethod
    def mutate_runtime_session(db, **kwargs):
        return _mutation.mutate_runtime_session(db, **kwargs)[0]


def try_acquire_compression_lock(db, session_id, holder):
    with open_persistence(profile_scope(home=Path(db.db_path).parent)) as handle:
        return handle.coordination.try_acquire_compression_lock(session_id=session_id, holder=holder)


MENTION = 'synthetic-session-id'


def snapshot(db):
    return tuple(db._conn.iterdump())


def disk(root):
    return b''.join(p.read_bytes() for p in Path(root).rglob('*') if p.is_file())


@pytest.mark.parametrize('operation', ['admit', 'settle', 'rename', 'import', 'lineage'])
def test_session_id_in_message_content_stays_text(worker, operation):
    db, store = worker
    epoch = store.scope['epoch']
    create_session(db, 'native', 'cli')
    if operation in {'settle', 'lineage'}:
        row = rt.admit_session_input(db, epoch=epoch, principal_id='human', session_id='native',
                                     request_id='input', payload={'text': 'public input'})
        row = rt.claim_session_input(db, epoch=epoch, session_id='native')
        if operation == 'lineage':
            child = 'public-continuation'
            scope = dict(epoch=epoch, execution_id='native-worker', session_id='native', generation=row['generation'])
            rt.register_worker_execution(db, **scope, kind='compute', adoption_secret='fixture-secret')
            assert try_acquire_compression_lock(db, 'native', 'holder')
            rt.mutate_worker_execution(db, **scope, sequence=1, operation='compression.publish', payload={
                'child_session_id': child, 'source': 'cli',
                'messages': [{'role': 'user', 'content': 'PUBLIC_prefix_handoff'}], 'model': None,
                'model_config': None, 'system_prompt': 'PUBLIC_prefix', 'cwd': None, 'profile_name': None,
                'compression_lock_holder': 'holder', 'require_compression_lease': True,
                'require_lease_refresh': False, 'lease_ttl_seconds': 300.0,
                'watermark': None, 'watermark_ceiling': None,
            })
            assert json.loads(db._read_one('SELECT lineage_json FROM session_admissions WHERE admission_id=?',
                                          (row['admission_id'],))[0]) == ['native', child]
    before = snapshot(db)
    if operation == 'admit':
        call = lambda: rt.admit_session_input(db, epoch=epoch, principal_id='human', session_id='native',
            request_id='mention', payload={'text': MENTION, 'metadata': {'session_id': MENTION}})
    elif operation in {'settle', 'lineage'}:
        call = lambda: rt.settle_session_input(db, epoch=epoch, admission_id=row['admission_id'],
            generation=row['generation'], outcome='completed', result={'final_response': MENTION})
    else:
        payload = {'title': MENTION} if operation == 'rename' else {'sessions': [
            {'id': 'import-public', 'source': 'cli', 'messages': [{'role': 'user', 'content': MENTION}]},
            {'id': 'import-second', 'source': 'cli', 'messages': []}]}
        call = lambda: rt.mutate_runtime_session(db, epoch=epoch, principal_id='human',
            session_id='native' if operation == 'rename' else 'import-public', request_id='mutation',
            expected_revision=0, operation=operation, payload=payload)
    result = call()
    assert result and snapshot(db) != before
    assert MENTION.encode() in disk(Path(db.db_path).parent)


@pytest.mark.parametrize('held_title', ['Ghost #2', 'GHOST'])
def test_auto_title_reclaim_matches_every_equivalent_holder(worker, held_title):
    """The automatic reclaim clears holders matched by case or ``#N`` alias, so each one is an owner."""
    db, store = worker
    create_session(db, 'ghost', 'cli')
    set_session_title(db, 'ghost', held_title)
    end_session(db, 'ghost', 'abandoned')
    payload = {'title': 'ghost', 'source': 'llm', 'reject_collision': True}
    assert store._apply('session.title', payload)['value'] is True
    assert (get_session_title(db, 'ghost'), get_session_title_source(db, 'ghost')) == (None, None)
    assert (get_session_title(db, 'owned'), get_session_title_source(db, 'owned')) == ('ghost', 'llm')
