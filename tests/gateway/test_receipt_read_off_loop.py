"""A receipt poll reads its admission row (and a finite viewer's saved result) off the owner loop.

Pollers call ``prompt.receipt`` once per poll. Reading state.db on the loop stalled every other
session's turn, and workers' persist answers, whenever the writer or a prune pass held the file.
Real SessionAuthority + storage handle; the reads only record which thread ran them.
"""
import dataclasses
import threading
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import cast

import pytest

from tests.fixtures.storage_seed import seed_session


@pytest.mark.asyncio
async def test_receipt_reads_state_db_off_the_owner_loop(owner, monkeypatch):
    from gateway.session_authority import LiveSession
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_controls import AuthorityConnection
    seed_session(owner.persistence, 's', 'cron')
    owner.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
    row, _ = owner.persistence.admissions.admit(epoch=owner.epoch, principal_id='u', session_id='s',
                                                request_id='r1', payload={'text': 'x'})
    loop_thread, reads = threading.get_ident(), []
    admissions = owner.persistence.admissions
    real_get = admissions.get

    class Recorded:
        def __getattr__(self, name):
            return getattr(admissions, name)

        def get(self, **kwargs):
            reads.append(('admission', threading.get_ident()))
            # Terminal, so the viewer's include_result read runs too.
            return dataclasses.replace(real_get(**kwargs), status='terminal')

    def recorded_result(*args, **kwargs):
        reads.append(('result', threading.get_ident()))
    owner.persistence = SimpleNamespace(admissions=Recorded())
    monkeypatch.setattr('gateway.session_results.admission_result', recorded_result)
    actor = SessionActor('u', 'default', frozenset({'session:submit'}), 'transport')
    viewer = SimpleNamespace(authority=owner, actor=actor)

    out = await AuthorityConnection.receipt(viewer, SessionRef('default', 's'),
                                            {'admission_id': row.admission_id, 'include_result': True})
    assert out['admission_id'] == row.admission_id and out['status'] == 'terminal'
    assert [kind for kind, _ in reads] == ['admission', 'result']
    assert all(thread != loop_thread for _, thread in reads), reads


@pytest.mark.asyncio
async def test_receipt_keeps_the_settling_claim_over_a_terminal_row(owner):
    """The awaited read still precedes the settling override: an unpublished terminal row reads as its claim."""
    from gateway.session_authority import LiveSession, admission_row
    from gateway.session_contract import SessionActor, SessionRef
    seed_session(owner.persistence, 's', 'cron')
    live = owner.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
    row, _ = owner.persistence.admissions.admit(epoch=owner.epoch, principal_id='u', session_id='s',
                                                request_id='r1', payload={'text': 'x'})
    live.settling[row.admission_id] = {**admission_row(row), 'status': 'started'}
    actor = SessionActor('u', 'default', frozenset({'session:submit'}), 'transport')
    receipt = await owner.receipt(actor, SessionRef('default', 's'), row.admission_id)
    assert receipt.status == 'started'


@pytest.mark.asyncio
@pytest.mark.parametrize('initial_status', ['queued', 'started'])
async def test_cancel_claim_lookup_runs_off_the_owner_loop(monkeypatch, initial_status):
    from gateway import session_authority
    from gateway.session_controls import AuthorityConnection
    from persistence.core.errors import AuthorityRefusal

    loop_thread = threading.get_ident()
    reads, interrupts = [], []

    def get_admission(*, admission_id):
        reads.append((admission_id, threading.get_ident()))
        return SimpleNamespace(status='started', generation=2)

    async def cancel_queued(*args):
        raise AuthorityRefusal('stale_generation')

    async def receipt(*args):
        return Response(initial_status if not interrupts else 'terminal', 2)

    async def interrupt(ref, params):
        interrupts.append(params['execution_generation'])

    @dataclass
    class Response:
        status: str
        execution_generation: int

    monkeypatch.setattr(session_authority, 'admission_row', lambda record: vars(record))
    authority = SimpleNamespace(persistence=SimpleNamespace(admissions=SimpleNamespace(get=get_admission)),
                                receipt=receipt, cancel_queued=cancel_queued)
    authority.cancel_or_claimed = partial(session_authority.SessionAuthority.cancel_or_claimed,
                                          cast(session_authority.SessionAuthority, authority))
    connection = cast(AuthorityConnection, SimpleNamespace(authority=authority, actor=object(), interrupt=interrupt))
    result = await AuthorityConnection.cancel(connection, object(), {'admission_id': 'a'})

    assert result['status'] == 'terminal'
    assert interrupts == [2]
    assert len(reads) == 1 and reads[0][0] == 'a' and reads[0][1] != loop_thread
