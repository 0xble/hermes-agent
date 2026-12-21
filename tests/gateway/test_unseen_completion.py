"""Replay an unseen completion from the durable inbox, not the producer."""
from types import SimpleNamespace

import pytest

from gateway.session_authority import admission_row
from gateway.session_automation_retry import unseen_completion
from gateway.session_contract import SessionRef
from gateway.session_persistence import authority_persistence
from tests.gateway.test_automation_notification_category import _native_owner


def list_session_admissions(authority, *, session_id, pending_only=True):
    """The session's admission rows, as the authority's store lists them."""
    return [admission_row(row) for row in authority_persistence(authority).admissions.list(
        session_id=session_id, pending_only=pending_only)]


# The executor wrapper always stamps ``tools`` with the agent's catalog, even when nothing ran
# (gateway/run_turn_runner.py). This mirrors the receipt of the 2026-12-03 preempted delegation.
_CATALOG = [{'type': 'function', 'function': {'name': 'terminal'}}]
_PREEMPTED = {'interrupted': True, 'interrupt_source': 'gateway_user_turn_preemption',
              'api_calls': 0, 'messages': [], 'tools': _CATALOG,
              'final_response': 'Stopped before this turn started. Your message was not processed.'}


def _live_preempted(*suffix):
    """The live executor result, before ``compact_result``: a lease wait aborted by preemption
    copies the prior transcript (agent/turn_facade_lease.py) and appends this turn's input
    flagged as never admitted (``carry_unadmitted_user_message``)."""
    from agent.session_persistence import _PERSIST_AFTER_ADMISSION_INTERRUPT
    history = [{'role': 'user', 'content': 'earlier'}, {'role': 'assistant', 'content': 'done'}]
    carried = {'role': 'user', 'content': 'Finished research', _PERSIST_AFTER_ADMISSION_INTERRUPT: True}
    return {**_PREEMPTED, 'messages': [*history, carried, *suffix], 'history_offset': len(history)}


@pytest.mark.parametrize('result, expected', [
    (_PREEMPTED, True),
    (_live_preempted(), True),
    ({**_live_preempted(), 'history_offset': 0}, False),
    ({**_live_preempted(), 'history_offset': 99}, False),
    (_live_preempted({'role': 'assistant', 'content': 'partial'}), False),
    (_live_preempted({'role': 'user', 'content': 'nudge'}), False),
    ({'api_calls': 0, 'final_response': ''}, True),
    ({'api_calls': 0, 'final_response': '', 'tools': _CATALOG, 'messages': []}, True),
    ({**_PREEMPTED, 'messages': [{'role': 'assistant', 'content': 'partial'}]}, False),
    ({**_PREEMPTED, 'api_calls': 1}, False),
    ({'api_calls': 1, 'final_response': 'NO_REPLY'}, False),
    ({'api_calls': 0, 'interrupted': True, 'final_response': ''}, False),
    ({'final_response': ''}, False),
])
def test_only_proven_unseen_results_retry(result, expected):
    assert unseen_completion(result) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize('process_first', [False, True])
async def test_preempted_delegation_replays_the_same_native_admission(tmp_path, monkeypatch, process_first):
    from gateway import session_automation_retry as retry
    from gateway.session_results import execution_result
    runner, authority, _adapter, _source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(retry, 'time', SimpleNamespace(time=lambda: clock.now))
    # The typed store stamps the retry clock itself.
    monkeypatch.setattr('persistence.sqlite.authority._automation_retry.time', SimpleNamespace(time=lambda: clock.now))
    seen = []

    async def execute(event):
        if not event.internal:
            return
        # Producer metadata is not serialized on a Telegram/Discord admission.
        assert 'gateway_completion_ids' not in event.metadata
        captured = execution_result.get()
        assert captured is not None
        if clock.now == 1000.0:
            captured['result'] = _live_preempted()
            return
        seen.append(event.text)
        captured['result'] = {'api_calls': 1, 'final_response': 'NO_REPLY'}

    monkeypatch.setattr(runner, '_handle_message', execute)
    try:
        await authority._drain(ref)
        event = dict(type='async_delegation', delegation_id='fixture-delegation',
                     session_key=metadata['gateway_session_key'], parent_session_id=ref.session_id,
                     completion_ids=['fixture-delegation'])
        if process_first:
            process = dict(type='completion', event_id='result', session_id='proc', started_at=1.0,
                           session_key=metadata['gateway_session_key'], parent_session_id=ref.session_id)
            assert await runner._inject_watch_notification('Build finished', process) is True
        assert await runner._inject_watch_notification('Finished research', event) is True
        first, _ = await authority._claim_next(ref, authority.sessions[ref.session_id])
        ids = [first['admission_id'], *first.get('batch_ids', ())]
        assert len(ids) == (2 if process_first else 1)
        assert await authority._execute_claimed(ref, authority.sessions[ref.session_id], first) == (None, 'deferred')
        queued = list_session_admissions(authority, session_id=ref.session_id)
        assert [row['admission_id'] for row in queued] == ids
        assert all(row['status'] == 'queued' for row in queued)
        for identity in ids:
            assert retry.retry_state(authority.persistence, identity) == {'attempt': 1, 'due_at': 1010.0}
        assert seen == []

        clock.now = 1010.0
        await authority._drain(ref)
        assert len(seen) == len(ids) and 'Finished research' in seen[-1]
        if process_first:
            assert 'Build finished' in seen[0]
        assert list_session_admissions(authority, session_id=ref.session_id) == []
        assert all(retry.retry_state(authority.persistence, identity) == {} for identity in ids)
        assert await runner._inject_watch_notification('Finished research', event) is True
        await authority._drain(ref)
        assert len(seen) == len(ids)
    finally:
        authority.runner.session_store.close_all_db_handles()
