"""The FIFO claim's pending-row reads wait off the owner loop.

Every turn's drain reads the session's pending admissions before its claim (and re-reads the head
after an awaited preclaim check). On slow storage that read used to stop the whole owner loop, every
other session's turn, Stop and socket included. Real SessionAuthority + SessionDB; hold the
preclaim read in flight until the owner loop acknowledges it. The claim still takes the head
the read validated.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_claim_pending_read_keeps_the_owner_loop_ticking(tmp_path, monkeypatch):
    import hermes_state_runtime as rt
    from gateway import session_authority
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_contract import SessionRef
    from hermes_state import SessionDB
    from tests.fakes.runtime_owner import begin_runtime_epoch
    db = SessionDB(tmp_path / 'state.db')
    db.create_session('s', source='cron')
    authority = SessionAuthority(SimpleNamespace(_draining=False, adapters={}), profile_id='p', instance_id='t',
                                 db=db, epoch=begin_runtime_epoch(db, instance_id='t'))
    live = authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
    row = rt.admit_session_input(db, epoch=authority.epoch, principal_id='u', session_id='s',
                                 request_id='r1', payload={'text': 'x'})
    real = rt.list_session_admissions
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
    monkeypatch.setattr(session_authority, 'list_session_admissions', slow_list)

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
    assert first['admission_id'] == row['admission_id']
    assert claimed and claimed['admission_id'] == row['admission_id'] and claimed['status'] == 'started'
