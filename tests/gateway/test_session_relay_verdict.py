"""A cancelled session-relay pin reads ``unrun`` only when no copy of its wake was ever claimed.

The ledger row alone cannot tell them apart: a claim that a requeue hands back and a reset then
cancels ends terminal/cancelled/generation NULL, exactly like a pin cancelled while still queued.
"""
import asyncio

import pytest

from gateway import session_relay_verdict as verdicts
from tests.gateway.test_session_relay_topic_transition import _DrainHold, _one_turn
from tests.gateway.test_session_relay_topic_wake import CORR1, CORR2, _inject, _quiesce, _rows, topic_gateway  # noqa: F401
from tests.waiting import async_wait_until

pytestmark = pytest.mark.usefixtures('authority_cwd_in_tmp')


def _verdict(authority, key, admission_id, *, content='boundary', correlation=CORR1, expected=None):
    return verdicts.read_verdict(authority.db.db_path, admission_id=admission_id, session_key=key,
                                 correlation_id=correlation, content=content, expected_session_id=expected)


@pytest.mark.asyncio
@pytest.mark.parametrize('claimed', [False, True])
async def test_a_cancelled_pin_reads_unrun_only_when_no_claim_ever_happened(topic_gateway, monkeypatch, claimed):
    runner, _adapter, authority, relay, _desk, source, sent, turns = topic_gateway
    old = await runner.async_session_store.get_or_create_session(source)
    key = old.session_key
    owner = authority.logical_owner(old.session_id)
    hold = _DrainHold(monkeypatch, authority)

    def pinned(sid):
        return relay.inject_message('boundary', session_key=key, expected_session_id=sid, await_dispatch=True,
                                    correlation_id=CORR1).result(timeout=20)
    first = await asyncio.to_thread(pinned, old.session_id)
    assert first.accepted and not turns
    assert _verdict(authority, key, first.admission_id)['verdict'] == verdicts.PENDING
    observed = []
    if claimed:
        from gateway import session_ingress_context as mod
        original = mod.await_reconnecting_adapter

        async def reset(*args, **kwargs):
            if not observed:
                row, = _rows(authority, owner)
                observed.append((row['status'], row['generation']))
                await runner.async_session_store.reset_session(key)
            return await original(*args, **kwargs)
        monkeypatch.setattr(mod, 'await_reconnecting_adapter', reset)
    else:
        await runner.async_session_store.reset_session(key)
    hold.release()
    await async_wait_until(lambda: [r['outcome'] for r in _rows(authority, owner)] == ['cancelled'],
                           timeout=15, what='terminal cancellation')
    await _quiesce(authority)
    row, = _rows(authority, owner)
    # The ledger row is the same either way: only the marker tells them apart.
    assert (row['admission_id'], row['status'], row['outcome'], row['generation'], len(turns)) == (
        first.admission_id, 'terminal', 'cancelled', None, 0)
    if claimed:
        assert observed and observed[0][0] == 'started'
    verdict = _verdict(authority, key, first.admission_id, expected=old.session_id)
    assert verdict['version'] == verdicts.VERDICT_VERSION
    assert verdict['verdict'] == (verdicts.CLAIMED if claimed else verdicts.UNRUN)

    # The verdict survives a restart's recovery and never makes the wake runnable again.
    authority.sessions.clear()
    from gateway.run_runtime import recover_profile_native_sessions
    await recover_profile_native_sessions(runner, authority)
    assert _verdict(authority, key, first.admission_id)['verdict'] == verdict['verdict']
    retry = await asyncio.to_thread(pinned, runner.session_store.peek_session_id(key))
    await _quiesce(authority)
    assert not retry.accepted and not turns

    # Anything short of the exact accepted pin is unknown, never unrun.
    for mismatch in ({'content': 'other'}, {'correlation': CORR2}):
        assert _verdict(authority, key, first.admission_id, **mismatch)['verdict'] == verdicts.UNKNOWN
    assert _verdict(authority, key, 'f' * 32)['verdict'] == verdicts.UNKNOWN

    if not claimed:
        # One resubmitter takes the verdict; a competing one reads it consumed.
        kwargs = dict(admission_id=first.admission_id, session_key=key, correlation_id=CORR1, content='boundary')
        taken = verdicts.take_verdict(authority.db.db_path, **kwargs)
        assert taken['verdict'] == verdicts.CONSUMED and taken['token']
        again = verdicts.take_verdict(authority.db.db_path, **kwargs)
        assert again['verdict'] == verdicts.CONSUMED and 'token' not in again
        assert _verdict(authority, key, first.admission_id)['verdict'] == verdicts.CONSUMED

    control = await asyncio.to_thread(_inject, relay, 'control', correlation_id=CORR2)
    assert control.accepted
    await _one_turn(authority, turns, sent)
    assert turns[0].text == 'control'
