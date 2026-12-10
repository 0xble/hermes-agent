"""The FIFO claim's pending-row reads wait off the owner loop.

Every turn's drain reads the session's pending admissions before its claim (and re-reads the head
after an awaited preclaim check). On slow storage that read used to stop the whole owner loop, every
other session's turn, Stop and socket included. Real SessionAuthority + state.db; reads are slowed
only for the session under test and only while the drain picks its head. The claim's own
``session.info`` publication reads on the loop on purpose, paired with stream state under its lock
(``KEPT_ON_LOOP`` in test_sessiondb_loop_guard.py), so the slowing ends when the claim write starts.
A stall is decided by loop progress, not wall time (``tests.loop_progress``). The claim still takes
the head the read validated.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from tests.fixtures.storage_seed import seed_session
from tests.loop_progress import LoopProgressProbe
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.mark.asyncio
async def test_claim_pending_read_keeps_the_owner_loop_ticking(tmp_path, monkeypatch):
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_contract import SessionRef
    from persistence.sqlite.authority.admissions import SQLiteAdmissionRepository
    from tests.fakes.runtime_owner import begin_runtime_epoch
    db = storage_handle(tmp_path)
    seed_session(db, 's', 'cron')
    authority = SessionAuthority(SimpleNamespace(_draining=False, adapters={}), profile_id='p', instance_id='t',
                                 persistence=db, epoch=begin_runtime_epoch(db, instance_id='t'))
    live = authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
    row, _ = db.admissions.admit(epoch=authority.epoch, principal_id='u', session_id='s',
                                 request_id='r1', payload={'text': 'x'})
    probe = LoopProgressProbe()
    real_list, real_claim, slow = SQLiteAdmissionRepository.list, SQLiteAdmissionRepository.claim, threading.Event()

    def slow_list(*args, **kwargs):
        if slow.is_set():
            time.sleep(SLOW_S)  # health: allow HX013 -- the slow storage read IS the stall under test
        return real(*args, **kwargs)
    monkeypatch.setattr(SQLiteAdmissionRepository, 'list', slow_list)
    real_claim = SQLiteAdmissionRepository.claim

    def claim(*args, **kwargs):
        # Slow only the claim's own reads: the stamp's viewer publish after the commit reads on the
        # loop by design (under the stream lock), and slowing it made the verdict a ready-queue race.
        slow.clear()
        return real_claim(*args, **kwargs)
    monkeypatch.setattr(SQLiteAdmissionRepository, 'claim', claim)
    gaps = []

    def claim(*args, **kwargs):
        slow.clear()  # the head is chosen; what follows is the claim's own publication
        return real_claim(*args, **kwargs)
    monkeypatch.setattr(SQLiteAdmissionRepository, 'list', slow_list)
    monkeypatch.setattr(SQLiteAdmissionRepository, 'claim', claim)
    slow.set()
    try:
        claimed, first = await asyncio.wait_for(authority._claim_next(SessionRef('p', 's'), live), 30)
    finally:
        slow.clear()
        db.close()
    assert first['admission_id'] == row.admission_id
    assert claimed and claimed['admission_id'] == row.admission_id and claimed['status'] == 'started'
    probe.assert_kept_serving('the claim read')
