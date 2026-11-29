"""Transactional contracts against exclusively owned temporary profile databases."""
import sqlite3

import pytest

from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite.authority._admission_store import (
    admit_session_input, cancel_session_input, claim_session_input, get_session_admission, list_session_admissions,
    recover_session_inputs, settle_session_input,
)
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.sessions import get_session


def _holder(store):
    store.sessions.create(NewSession(session_id='s', source='test'))
    holder = store.holder()
    # This is the baseline behavior assertion, before importing the new API.
    assert holder._conn.execute("SELECT name FROM sqlite_master WHERE name='runtime_epoch'").fetchone(), 'canonical runtime schema missing'
    return holder


def test_admission_retry_claim_and_restart_are_fenced(backend, store):
    holder = _holder(store)
    from persistence.authority.vocabulary import admission_fingerprint
    assert admission_fingerprint(canonical_target='s', payload={'a': 1, 'b': 2}) == admission_fingerprint(canonical_target='s', payload={'b': 2, 'a': 1})
    with pytest.raises(ValueError):
        admission_fingerprint(canonical_target='s', payload={'a': float('nan')})
    epoch = begin_runtime_epoch(holder, instance_id='boot')
    args = dict(epoch=epoch, principal_id='human', session_id='s', request_id='one', payload={'text': 'hello'})
    first, _ = admit_session_input(holder, **args)
    assert admit_session_input(holder, **args)[0] == first
    for change in ({'payload': {'text': 'changed'}}, {'intent': 'steer'}):
        with pytest.raises(AuthorityRefusal) as exc:
            admit_session_input(holder, **(args | change))
        assert exc.value.reason == 'admission_conflict'
    second, _ = admit_session_input(holder, **(args | {'request_id': 'two'}))
    third, _ = admit_session_input(holder, **(args | {'principal_id': 'other'}))
    assert first['seq'] < second['seq'] < third['seq']
    claimed = claim_session_input(holder, epoch=epoch, session_id='s')
    assert claimed['admission_id'] == first['admission_id'] and claimed['status'] == 'started'
    assert claim_session_input(holder, epoch=epoch, session_id='s') is None
    with pytest.raises(AuthorityRefusal) as exc:
        settle_session_input(holder, epoch=epoch, admission_id=claimed['admission_id'], generation=claimed['generation'] + 1, outcome='completed')
    assert exc.value.reason == 'stale_generation'
    settle_session_input(holder, epoch=epoch, admission_id=claimed['admission_id'], generation=claimed['generation'], outcome='completed')
    running = claim_session_input(holder, epoch=epoch, session_id='s')
    assert running['admission_id'] == second['admission_id'] and running['generation'] > claimed['generation']
    backend.reopen()
    holder = store.holder()
    new_epoch = begin_runtime_epoch(holder, instance_id='replacement')
    assert new_epoch > epoch
    assert recover_session_inputs(holder, epoch=new_epoch) == 1
    assert recover_session_inputs(holder, epoch=new_epoch) == 0
    assert get_session_admission(holder, admission_id=second['admission_id'])['status'] == 'unknown'
    with pytest.raises(AuthorityRefusal) as exc:
        claim_session_input(holder, epoch=new_epoch, session_id='s')
    assert exc.value.reason == 'unknown_execution'
    with pytest.raises(AuthorityRefusal) as exc:
        settle_session_input(holder, epoch=epoch, admission_id=running['admission_id'], generation=running['generation'], outcome='completed')
    assert exc.value.reason == 'stale_epoch'
    assert cancel_session_input(holder, epoch=new_epoch, admission_id=third['admission_id'])['outcome'] == 'cancelled'
    assert [r['admission_id'] for r in list_session_admissions(holder, session_id='s')] == [second['admission_id']]
    assert holder._conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        holder._execute_write(lambda conn: conn.execute("DELETE FROM sessions WHERE id='s'"))


def test_sqlite_failure_never_acknowledges_or_partially_claims(store):
    holder = _holder(store)
    epoch = begin_runtime_epoch(holder, instance_id='boot')
    args = dict(epoch=epoch, principal_id='human', session_id='s', request_id='one', payload={'text': 'hello'})
    holder._conn.execute("CREATE TRIGGER refuse_admission BEFORE INSERT ON session_admissions BEGIN SELECT RAISE(ABORT, 'full fixture'); END")
    with pytest.raises(sqlite3.IntegrityError, match='full fixture'):
        admit_session_input(holder, **args)
    assert list_session_admissions(holder, session_id='s') == []
    holder._conn.execute('DROP TRIGGER refuse_admission')
    row, _ = admit_session_input(holder, **args)
    holder._conn.execute("CREATE TRIGGER refuse_claim BEFORE UPDATE ON session_admissions BEGIN SELECT RAISE(ABORT, 'claim fixture'); END")
    with pytest.raises(sqlite3.IntegrityError, match='claim fixture'):
        claim_session_input(holder, epoch=epoch, session_id='s')
    assert get_session(holder, 's')['runtime_generation'] == 0
    assert get_session_admission(holder, admission_id=row['admission_id'])['status'] == 'queued'
    holder._conn.execute('DROP TRIGGER refuse_claim')
    with sqlite3.connect(store.store_path, timeout=0) as peer:
        assert peer.execute('SELECT admission_id FROM session_admissions').fetchone()[0] == row['admission_id']
        peer.execute('BEGIN IMMEDIATE')
        holder._WRITE_PATIENCE_S = 0
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            admit_session_input(holder, **(args | {'request_id': 'busy'}))
        peer.rollback()
    assert len(list_session_admissions(holder, session_id='s')) == 1

# Fork cases relocated from tests/hermes_state/test_runtime_admission.py.
def _fork_store(home):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_holder import raw_holder
    handle = open_persistence(profile_scope(home=home))
    handle.sessions.create(NewSession(session_id='s', source='test'))
    holder = raw_holder(handle)
    # This is the baseline behavior assertion, before importing the new API.
    assert holder._conn.execute("SELECT name FROM sqlite_master WHERE name='runtime_epoch'").fetchone(), 'canonical runtime schema missing'
    return handle, holder
def test_incognito_admission_can_claim_and_settle(tmp_path):
    """Private turn persistence keeps its internal bypass while public writes stay guarded."""
    from agent.incognito import incognito_scope

    handle, db = _fork_store(tmp_path)
    try:
        epoch = begin_runtime_epoch(db, instance_id='incognito-owner')
        row, _ = admit_session_input(
            db, epoch=epoch, principal_id='private', session_id='s', request_id='private',
            payload={'text': 'private'})
        claimed = claim_session_input(db, epoch=epoch, session_id='s')
        with incognito_scope(True, 's'):
            settled = settle_session_input(
                db, epoch=epoch, admission_id=claimed['admission_id'],
                generation=claimed['generation'], outcome='completed')
        assert row['admission_id'] == claimed['admission_id'] == settled['admission_id']
        assert settled['status'] == 'terminal'
    finally:
        handle.close()
def test_native_activity_is_local_only_at_the_admission_envelope_boundary(tmp_path):
    from copy import deepcopy
    from persistence.sqlite._state.keys import admission_fingerprint

    payload = {'text': 'hello', 'attended_activity': 'semantic top-level input',
        'native_text_v1': {'attended_activity': {'received_at': 1800000000.0, 'marked': False},
            'metadata': {'attended_activity': 'semantic metadata'}}}
    untouched = deepcopy(payload)
    handle, db = _fork_store(tmp_path)
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner')
        args = dict(principal_id='human', session_id='s', request_id='native')
        first, _ = admit_session_input(db, epoch=epoch, payload=payload, **args)
        retry = deepcopy(payload)
        retry['native_text_v1']['attended_activity'] = {'received_at': 1800003600.0, 'marked': True}
        assert admit_session_input(db, epoch=epoch, payload=retry, **args)[0] == first
        del retry['native_text_v1']['attended_activity']
        assert admit_session_input(db, epoch=epoch, payload=retry, **args)[0] == first
        assert first['payload'] == untouched
        assert payload == untouched, 'fingerprinting must not discard durable receipt data'
        for change in ('top-level', 'metadata', 'native-field', 'intent'):
            changed = deepcopy(retry)
            if change == 'top-level':
                changed['attended_activity'] = 'changed'
            elif change == 'metadata':
                changed['native_text_v1']['metadata']['attended_activity'] = 'changed'
            elif change == 'native-field':
                changed['native_text_v1']['semantic'] = 'changed'
            with pytest.raises(AuthorityRefusal, match='admission_conflict'):
                admit_session_input(db, epoch=epoch, payload=changed, intent='steer' if change == 'intent' else 'queue', **args)
    finally:
        handle.close()
    # The helper also identifies non-admission operations. A similarly named field there is semantic.
    fingerprint = admission_fingerprint
    assert fingerprint(canonical_target='s', payload=payload) != fingerprint(canonical_target='s', payload=retry)
def _admit_claim_and_die(home, conn):
    """Admit two inputs, claim the first, report, and exit without closing the store."""
    import os

    _handle, db = _fork_store(home)
    epoch = begin_runtime_epoch(db, instance_id='boot')
    args = dict(epoch=epoch, principal_id='human', session_id='s')
    running, _ = admit_session_input(db, **args, request_id='running', payload={'text': 'long turn'})
    queued, _ = admit_session_input(db, **args, request_id='queued', payload={'text': 'follow-up'})
    claimed = claim_session_input(db, epoch=epoch, session_id='s')
    conn.send({'epoch': epoch, 'running': running['admission_id'], 'queued': queued['admission_id'],
               'claimed': claimed['admission_id']})
    conn.close()
    os._exit(0)  # no close(), drain or WAL checkpoint: the store is left as a crash leaves it
def test_queued_input_survives_a_hard_kill_and_runs_after_the_lost_turn_is_resolved(tmp_path):
    """No shutdown flush: the admitted row is the only copy of queued input when the process dies.

    Recovery fences only the turn that had started; input still waiting behind it stays queued with
    its exact payload and is the replacement owner's next claim once the lost turn is resolved.
    """
    import multiprocessing
    from persistence_assembly import open_persistence, profile_scope
    from persistence.sqlite.authority._admission_store import resolve_unknown_session_input
    from tests.fixtures.storage_holder import raw_holder

    context = multiprocessing.get_context('spawn')
    receiver, sender = context.Pipe(duplex=False)
    child = context.Process(target=_admit_claim_and_die, args=(tmp_path, sender))
    child.start()
    sender.close()
    try:
        assert receiver.poll(60), 'owner process never admitted and claimed'
        ids = receiver.recv()
        child.join(timeout=20)
        assert child.exitcode == 0
    finally:
        if child.is_alive():
            child.terminate()
            child.join(timeout=5)
    assert ids['claimed'] == ids['running']
    wal = tmp_path / 'state.db-wal'
    assert wal.exists() and wal.stat().st_size > 0, 'the killed owner left no uncheckpointed WAL'

    handle = open_persistence(profile_scope(home=tmp_path))
    try:
        db = raw_holder(handle)
        new_epoch = begin_runtime_epoch(db, instance_id='replacement')
        assert new_epoch > ids['epoch']
        assert recover_session_inputs(db, epoch=new_epoch) == 1
        survivor = get_session_admission(db, admission_id=ids['queued'])
        assert survivor['status'] == 'queued' and survivor['payload'] == {'text': 'follow-up'}
        lost = get_session_admission(db, admission_id=ids['running'])
        assert lost['status'] == 'unknown'
        resolve_unknown_session_input(
            db, epoch=new_epoch, admission_id=lost['admission_id'], generation=lost['generation'])
        resumed = claim_session_input(db, epoch=new_epoch, session_id='s')
        assert resumed['admission_id'] == ids['queued'] and resumed['owner_epoch'] == new_epoch
    finally:
        handle.close()
