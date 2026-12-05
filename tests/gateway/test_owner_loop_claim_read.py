"""The FIFO claim's pending-row reads wait off the owner loop.

Every turn's drain reads the session's pending admissions before its claim (and re-reads the head
after an awaited preclaim check). On slow storage that read used to stop the whole owner loop, every
other session's turn, Stop and socket included. Real SessionAuthority + state.db; hold the
preclaim read in flight until the owner loop acknowledges it. The claim still takes the head
the read validated.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from tests.fixtures.storage_seed import seed_session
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
    real = SQLiteAdmissionRepository.list
    loop = asyncio.get_running_loop()
    owner = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()
    reading_head = True

    def slow_list(*args, **kwargs):
        nonlocal reading_head
        # Later reads publish a committed claim's snapshot. Only the preclaim
        # read is under test, so don't inject delays into those callbacks.
        if reading_head:
            reading_head = False
            assert threading.get_ident() != owner, 'preclaim read ran on the owner loop'
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10), 'owner loop did not run while the read was in flight'
        return real(*args, **kwargs)
    monkeypatch.setattr(SQLiteAdmissionRepository, 'list', slow_list)

    async def acknowledge():
        await asyncio.wait_for(entered.wait(), 10)
        release.set()

    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(acknowledge())
            claim = tasks.create_task(asyncio.wait_for(authority._claim_next(SessionRef('p', 's'), live), 30))
        claimed, first = claim.result()
    finally:
        release.set()
        db.close()
    assert first['admission_id'] == row.admission_id
    assert claimed and claimed['admission_id'] == row.admission_id and claimed['status'] == 'started'
