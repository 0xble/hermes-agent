"""A worker's resend of an unanswered persist joins the owner's write in flight.

After a 20 s answer wait the worker drops its link and resends the identical journal entry, while
the first write still runs (or waits for the state.db writer lock) on the executor. Each resend
must await that write, not queue another: during a writer convoy, one executor job per entry
instead of one per resend keeps the gateway's thread pool free for everything else.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway import session_worker
from hermes_state_runtime import RuntimeStoreError


def _params(sequence=7, **changes):
    return dict(profile_id='p', session_id='s', execution_id='admission-worker:x', generation=0, pid=4242,
                birth=1.0, secret='s' * 32, epoch=3, sequence=sequence, operation='transcript.append',
                payload={'messages': [{'role': 'user', 'content': 'slow'}]}, **changes)


@pytest.fixture
def owner(monkeypatch):
    state = SimpleNamespace(calls=[], release=threading.Event(), outcome={'count': 1, 'annotations': []})

    async def claim(connection, params):
        return 'claim'

    async def verify(connection, params, claim):
        return None

    def mutate(db, **kwargs):
        state.calls.append(kwargs['sequence'])
        assert state.release.wait(10)
        if isinstance(state.outcome, Exception):
            raise state.outcome
        return dict(state.outcome, sequence=kwargs['sequence'])

    monkeypatch.setattr(session_worker, '_claim', claim)
    monkeypatch.setattr(session_worker, '_verify', verify)
    monkeypatch.setattr(session_worker, 'require_serving', lambda authority: None)
    monkeypatch.setattr(session_worker, 'mutate_worker_execution', mutate)
    authority = SimpleNamespace(db=None, wake_after_worker=lambda session_id: None)
    state.connection = SimpleNamespace(authority=authority,
                                       actor=SimpleNamespace(capabilities=frozenset({'worker:adopt'})))
    return state


async def _until(predicate):
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError('condition never held')


def _persist(owner, params):
    return asyncio.ensure_future(session_worker.worker_request(owner.connection, None, params, operation='persist'))


@pytest.mark.asyncio
async def test_resends_during_a_slow_write_join_it_as_one_executor_job(owner):
    first = _persist(owner, _params())
    await _until(lambda: owner.calls)
    # The worker gave up on the first answer and dropped the link: its request is cancelled.
    first.cancel()
    resends = [_persist(owner, _params()) for _ in range(4)]
    other = _persist(owner, _params(sequence=8))  # a different entry never shares the write
    await _until(lambda: 8 in owner.calls)
    owner.release.set()
    answers = await asyncio.gather(*resends)
    assert answers == [{'count': 1, 'annotations': [], 'sequence': 7}] * 4
    assert (await other)['sequence'] == 8
    # 1 executor job for the 5 requests of entry 7, and the cancelled first request did not cancel it.
    assert first.cancelled() and sorted(owner.calls) == [7, 8]
    assert owner.connection.authority.worker_persist_flights == {}
    # After the write landed, a late resend is a new request the owner resolves by its receipt.
    assert (await _persist(owner, _params()))['sequence'] == 7 and owner.calls.count(7) == 2


@pytest.mark.asyncio
async def test_a_joined_write_refusal_reaches_every_request(owner):
    owner.outcome = RuntimeStoreError('stale_generation')
    requests = [_persist(owner, _params()) for _ in range(3)]
    await _until(lambda: owner.calls)
    owner.release.set()
    results = await asyncio.gather(*requests, return_exceptions=True)
    assert [str(result) for result in results] == ['stale_generation'] * 3
    assert owner.calls == [7] and owner.connection.authority.worker_persist_flights == {}
