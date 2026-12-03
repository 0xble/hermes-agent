"""A receipt poll reads its admission row (and a finite viewer's saved result) off the owner loop.

Pollers call ``prompt.receipt`` once per poll. Reading state.db on the loop stalled every other
session's turn, and workers' persist answers, whenever the writer or a prune pass held the file.
Real SessionAuthority + SessionDB; the reads only record which thread ran them.
"""
import threading
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_receipt_reads_state_db_off_the_owner_loop(tmp_path, monkeypatch):
    import hermes_state_runtime as rt
    from gateway import session_authority, session_results
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_controls import AuthorityConnection
    from hermes_state import SessionDB
    from tests.fakes.runtime_owner import begin_runtime_epoch
    db = SessionDB(tmp_path / 'state.db')
    try:
        db.create_session('s', source='cron')
        authority = SessionAuthority(SimpleNamespace(_draining=False, adapters={}), profile_id='p', instance_id='t',
                                     db=db, epoch=begin_runtime_epoch(db, instance_id='t'))
        authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
        row = rt.admit_session_input(db, epoch=authority.epoch, principal_id='u', session_id='s',
                                     request_id='r1', payload={'text': 'x'})
        loop_thread, reads = threading.get_ident(), []
        real_get, real_result = rt.get_session_admission, session_results.admission_result

        def recorded_get(*args, **kwargs):
            reads.append(('admission', threading.get_ident()))
            # Terminal, so the viewer's include_result read runs too.
            return {**real_get(*args, **kwargs), 'status': 'terminal'}

        def recorded_result(*args, **kwargs):
            reads.append(('result', threading.get_ident()))
            return None
        monkeypatch.setattr(session_authority, 'get_session_admission', recorded_get)
        monkeypatch.setattr(session_results, 'admission_result', recorded_result)
        actor = SessionActor('u', 'p', frozenset({'session:submit'}), 'transport')
        viewer = SimpleNamespace(authority=authority, actor=actor)

        out = await AuthorityConnection.receipt(viewer, SessionRef('p', 's'),
                                                {'admission_id': row['admission_id'], 'include_result': True})
    finally:
        db.close()
    assert out['admission_id'] == row['admission_id'] and out['status'] == 'terminal'
    assert [kind for kind, _ in reads] == ['admission', 'result']
    assert all(thread != loop_thread for _, thread in reads), reads


@pytest.mark.asyncio
async def test_receipt_keeps_the_settling_claim_over_a_terminal_row(tmp_path):
    """The awaited read still precedes the settling override: an unpublished terminal row reads as its claim."""
    import hermes_state_runtime as rt
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_contract import SessionActor, SessionRef
    from hermes_state import SessionDB
    from tests.fakes.runtime_owner import begin_runtime_epoch
    db = SessionDB(tmp_path / 'state.db')
    try:
        db.create_session('s', source='cron')
        authority = SessionAuthority(SimpleNamespace(_draining=False, adapters={}), profile_id='p', instance_id='t',
                                     db=db, epoch=begin_runtime_epoch(db, instance_id='t'))
        live = authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
        row = rt.admit_session_input(db, epoch=authority.epoch, principal_id='u', session_id='s',
                                     request_id='r1', payload={'text': 'x'})
        live.settling[row['admission_id']] = {**row, 'status': 'started'}
        actor = SessionActor('u', 'p', frozenset({'session:submit'}), 'transport')
        receipt = await authority.receipt(actor, SessionRef('p', 's'), row['admission_id'])
    finally:
        db.close()
    assert receipt.status == 'started'
