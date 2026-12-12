"""A terminal receipt guarantees ``message.complete`` is already replayable.

Settlement commits the admission row ``terminal`` and only then publishes the completion frame, so a reader
of the raw ``session_admissions`` row can land in between and see a terminal row whose finish is not yet
in the replay log (#7420). The receipt is the publication barrier: it reads the settling claim as
``started`` until the frame is published. Real SessionAuthority + storage interface; the settlement is held
between its commit and its publication to make the window deterministic.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_receipt_turns_terminal_only_once_message_complete_is_replayable(tmp_path, monkeypatch):
    from gateway import session_results
    from gateway import session_settlement_recovery as recovery
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionActor, SessionRef
    from persistence_assembly import open_persistence, profile_scope
    from tests.fakes.runtime_owner import begin_runtime_epoch
    from tests.fixtures.storage_seed import seed_session
    from tests.gateway.fixtures.storage_handles import storage_handle
    from tests.waiting import async_wait_until

    db = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(db, 's', 'cron')
        authority = SessionAuthority(SimpleNamespace(_draining=False, adapters={}), profile_id='p', instance_id='t',
                                     epoch=begin_runtime_epoch(db, instance_id='t'),
                                     persistence=storage_handle(db.scope.profile_dir))
        live = authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
        ref = SessionRef('p', 's')
        admitted, _created = db.admissions.admit(epoch=authority.epoch, principal_id='u', session_id='s',
                                                 request_id='r1', payload={'text': 'x'})
        claimed = db.admissions.claim(epoch=authority.epoch, session_id='s')
        assert claimed
        row = admission_row(claimed)
        admission_id = row['admission_id']
        assert admission_id == admitted.admission_id
        authority._stamp_claim(ref, live, row)
        with live.event_stream.lock:
            authority.executing.pop('s', None)

        committed, release = threading.Event(), threading.Event()
        real_finish = session_results.finish_result

        def held_finish(*args, **kwargs):
            settled = real_finish(*args, **kwargs)
            committed.set()  # the row is terminal; the completion frame is not published yet
            assert release.wait(30)
            return settled
        monkeypatch.setattr(session_results, 'finish_result', held_finish)

        actor = SessionActor('u', 'p', frozenset({'session:submit', 'session:read'}), 'transport')

        def completions():
            replay = live.event_stream.since(live.event_stream.epoch, 0)
            return [e for e in replay['events'] if e['type'] == 'message.complete']

        settle = asyncio.create_task(asyncio.to_thread(
            recovery.commit_and_publish, authority, live, ref, row, 'THE ANSWER', 'completed', None, {}))
        try:
            await async_wait_until(committed.is_set, what='settlement committed')
            raw = db.admissions.get(admission_id=admission_id)
            assert raw and raw.status == 'terminal'  # what a raw-row reader sees
            assert completions() == []
            receipt = await authority.receipt(actor, ref, admission_id)
            assert receipt.status == 'started', receipt  # the receipt does not yet claim a finish
        finally:
            release.set()
            await settle

        receipt = await authority.receipt(actor, ref, admission_id)
        assert receipt.status == 'terminal'
        assert [e['payload']['text'] for e in completions()] == ['THE ANSWER']
    finally:
        db.close()
