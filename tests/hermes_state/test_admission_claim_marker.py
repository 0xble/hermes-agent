"""The per-admission no-claim marker at the store: written at admission, cleared by any claim in
the claim's own statement, never restored, and carried into retired receipts."""
import json
import sqlite3

import pytest

import hermes_state_runtime as rt
from gateway import session_relay_verdict as verdicts
from hermes_state import SessionDB
from hermes_state_mutation_retirement import retire_terminal_receipts
from tests.fakes.runtime_owner import begin_runtime_epoch as _begin_owned_runtime_epoch

KEY = 'agent:main:telegram:dm:42:7'
PRINCIPAL = 'automation:' + KEY
CORR = 'rt-' + '1' * 16


def _identity(lane, suffix=''):
    parts = ['relay-topic', KEY, CORR] if lane == 'origin' else ['plugin', 'session-relay', KEY, CORR]
    return json.dumps(parts, separators=(',', ':')) + suffix


@pytest.fixture
def store(tmp_path):
    db = SessionDB(db_path=tmp_path / 'state.db')
    for sid in ('a', 'b'):
        db.create_session(sid, source='test')
    epoch = _begin_owned_runtime_epoch(db, instance_id='boot')
    yield db, epoch
    db.close()


def _admit(db, epoch, sid, lane='keyed', text='note'):
    return rt.admit_session_input(db, epoch=epoch, principal_id=PRINCIPAL, session_id=sid,
                                  request_id=_identity(lane), payload={'text': text})['admission_id']


def _state(db, admission_id):
    return db._conn.execute('SELECT claim_state FROM session_admissions WHERE admission_id=?',
                            (admission_id,)).fetchone()[0]


def _verdict(db, admission_id, text='note'):
    return verdicts.admission_verdict(db._conn, admission_id=admission_id, session_key=KEY,
                                      correlation_id=CORR, content=text)


def test_a_claim_clears_the_marker_for_good_even_when_requeue_resets_its_generation(store):
    db, epoch = store
    claimed, untouched = _admit(db, epoch, 'a'), _admit(db, epoch, 'b', lane='origin')
    assert _state(db, claimed) == 'unclaimed'
    row = rt.claim_session_input(db, epoch=epoch, session_id='a')
    assert isinstance(row, dict)
    assert row['admission_id'] == claimed and _state(db, claimed) == 'claimed'
    # The claim of one copy marks the wake's other copy, on the other lane and conversation.
    assert _state(db, untouched) == 'claimed'
    assert rt.requeue_unstarted_claim(db, epoch=epoch, admission_id=claimed, generation=row['generation'])
    rt.cancel_session_input(db, epoch=epoch, admission_id=claimed)
    current = rt.get_session_admission(db, admission_id=claimed)
    assert current is not None
    assert (current['status'], current['outcome'], current['generation']) == ('terminal', 'cancelled', None)
    assert 'claim_state' not in current  # evidence is read only through the verdict
    assert _state(db, claimed) == 'claimed'
    assert _verdict(db, claimed)['verdict'] == verdicts.CLAIMED
    with pytest.raises(sqlite3.IntegrityError, match='claim marker'):
        db._conn.execute("UPDATE session_admissions SET claim_state='unclaimed' WHERE admission_id=?", (claimed,))


def test_a_pre_claim_cancel_keeps_the_marker_and_retirement_carries_it(store):
    db, epoch = store
    admission = _admit(db, epoch, 'a')
    assert _verdict(db, admission)['verdict'] == verdicts.PENDING
    rt.cancel_session_input(db, epoch=epoch, admission_id=admission)
    assert _verdict(db, admission) == {'version': 1, 'verdict': 'unrun', 'reason': None, 'admission_id': admission}
    db._execute_write(lambda conn: retire_terminal_receipts(conn, ['a']))
    # The retired receipt holds the digest, not the text: the exact pin cannot be bound any more.
    assert _verdict(db, admission)['verdict'] == verdicts.UNKNOWN


def test_a_sibling_copy_that_ran_or_lacks_a_marker_withholds_unrun(store):
    db, epoch = store
    admission = _admit(db, epoch, 'a')
    rt.cancel_session_input(db, epoch=epoch, admission_id=admission)
    db._conn.execute("INSERT INTO session_admissions(admission_id,request_id,principal_id,target_session_id,"
                     "lineage_json,payload_json,payload_digest,intent,status,outcome) "
                     "VALUES('legacy',?,?,'b','[\"b\"]','{\"text\":\"note\"}','d','queue','terminal','completed')",
                     (_identity('origin', '~legacy'), PRINCIPAL))
    assert _verdict(db, admission)['verdict'] == verdicts.UNKNOWN
    assert _verdict(db, admission)['reason'] == 'unmarked_copy'


def test_a_store_without_the_marker_triggers_reads_unknown_and_writes_no_marker(store):
    db, epoch = store
    db._conn.execute('DROP TRIGGER session_admissions_claim_marker')
    admission = _admit(db, epoch, 'a')
    assert _state(db, admission) is None
    rt.cancel_session_input(db, epoch=epoch, admission_id=admission)
    assert _verdict(db, admission)['reason'] == 'unversioned_store'


def test_consuming_unrun_is_single_use_and_never_reruns_the_wake(store):
    db, epoch = store
    admission = _admit(db, epoch, 'a')
    rt.cancel_session_input(db, epoch=epoch, admission_id=admission)
    kwargs = dict(admission_id=admission, session_key=KEY, correlation_id=CORR, content='note')
    first = verdicts.take_verdict(db.db_path, **kwargs)
    second = verdicts.take_verdict(db.db_path, **kwargs)
    assert first['verdict'] == second['verdict'] == verdicts.CONSUMED
    assert 'token' in first and 'token' not in second
    assert (rt.get_session_admission(db, admission_id=admission) or {})['status'] == 'terminal'
