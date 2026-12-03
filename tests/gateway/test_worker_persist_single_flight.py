"""A worker's resend of an unanswered persist joins the owner's write in flight.

After a 20 s answer wait the worker drops its link and resends the identical journal entry, while
the first write still runs (or waits for the state.db writer lock) on the executor. Each resend
must await that write, not queue another: during a writer convoy, one executor job per entry
instead of one per resend keeps the gateway's thread pool free for everything else.
"""
import asyncio
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from gateway import session_worker
from persistence.core.errors import AuthorityRefusal as RuntimeStoreError


def _params(sequence=7, **changes):
    return {**dict(profile_id='p', session_id='s', execution_id='admission-worker:x', generation=0, pid=4242,
                   birth=1.0, secret='s' * 32, epoch=3, sequence=sequence, operation='transcript.append',
                   payload={'messages': [{'role': 'user', 'content': 'slow'}]}), **changes}


@pytest.fixture
def owner(monkeypatch):
    state = SimpleNamespace(calls=[], release=threading.Event(), outcome={'count': 1, 'annotations': []},
                            later={'count': 1, 'annotations': []})

    async def claim(connection, params):
        return 'claim'

    async def verify(connection, params, claim):
        return None

    def mutate(**kwargs):
        state.calls.append(kwargs['sequence'])
        assert state.release.wait(10)
        if isinstance(state.outcome, Exception):
            outcome, state.outcome = state.outcome, state.later
            raise outcome
        return dict(state.outcome, sequence=kwargs['sequence'])

    monkeypatch.setattr(session_worker, '_claim', claim)
    monkeypatch.setattr(session_worker, '_verify', verify)
    monkeypatch.setattr(session_worker, 'require_serving', lambda authority: None)
    authority = SimpleNamespace(persistence=SimpleNamespace(worker_executions=SimpleNamespace(persist_operation=mutate)),
                                wake_after_worker=lambda session_id: None, worker_persist_flights={})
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
    reworded = _persist(owner, _params(payload={'messages': []}))  # nor does another payload
    await _until(lambda: 8 in owner.calls and owner.calls.count(7) == 2)
    owner.release.set()
    answers = await asyncio.gather(*resends)
    assert answers == [{'count': 1, 'annotations': [], 'sequence': 7}] * 4
    assert (await other)['sequence'] == 8 and (await reworded)['sequence'] == 7
    # 1 executor job for the 5 identical requests, and the cancelled first request did not cancel it.
    assert first.cancelled() and sorted(owner.calls) == [7, 7, 8]
    assert owner.connection.authority.worker_persist_flights == {}
    # After the write landed, a late resend is a new request the owner resolves by its receipt.
    assert (await _persist(owner, _params()))['sequence'] == 7 and owner.calls.count(7) == 3


@pytest.mark.parametrize('failure', [sqlite3.OperationalError('database is locked'),
                                     RuntimeStoreError('stale_generation')], ids=['transient', 'deterministic'])
@pytest.mark.asyncio
async def test_a_joined_write_failure_reaches_every_request_and_ends_the_flight(owner, failure):
    """Every joined request gets the write's own failure: the writer lock's patience running out
    (answered as storage_unavailable, which the worker resends) or a refusal (terminal on the
    worker). Either way the flight has ended, so the next resend starts a fresh write."""
    owner.outcome = failure
    requests = [_persist(owner, _params()) for _ in range(3)]
    await _until(lambda: owner.calls)
    owner.release.set()
    results = await asyncio.gather(*requests, return_exceptions=True)
    assert all(result is failure for result in results)
    assert owner.calls == [7] and owner.connection.authority.worker_persist_flights == {}
    assert (await _persist(owner, _params()))['sequence'] == 7 and owner.calls == [7, 7]
