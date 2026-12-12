"""Foreign automation waits at the FIFO head while a person attends the topic (#6585).

On 2026-12-03 a relay handoff claimed a topic one minute before Brian's meeting and held it for
ten minutes, so his transcript pastes waited behind it. Yielding FIFO places is not enough: the
relay was claimed before he typed.
"""
import json
import time
from types import SimpleNamespace

import pytest

from gateway.platforms.event import MessageEvent
from gateway.session_attended_hold import HOLD_CAP_S, holdable
from gateway.session_authority import SessionAuthority
from gateway.session_contract import SessionRef
from hermes_state_keys import CRON_PRINCIPAL_ID
from hermes_state_runtime import list_session_admissions
from tests.gateway.test_automation_notification_category import _native_owner

_ATTENDED = {'model': {'attended': {'model': 'opus'}, 'idle_revert_minutes': 30}}


def _row(principal='automation:route', producer=None, text='note'):
    native = {'automation': {'identity': json.dumps(producer)}} if producer else {}
    return {'admission_id': 'a1', 'principal_id': principal,
            'payload': {'text': text, 'native_text_v1': native}}


@pytest.mark.parametrize(('row', 'held'), [
    (_row(producer=['plugin', 'session-relay', 'route', 'n1']), True),
    (_row(producer=['kanban-wake', 'route', 'w1']), True),
    (_row(principal=CRON_PRINCIPAL_ID), True),
    (_row(producer=['plugin', 'session-relay', 'route', 'n1'], text='[note header]\n\U0001F6A8 Quoted body'), True),
    (_row(principal=CRON_PRINCIPAL_ID, text='\U0001F6A8 Deadline in 10 min'), False),
    (_row(producer=['async_delegation', 'deleg_1', '']), False),
    (_row(producer=['completion', 'proc_1', '']), False),
    (_row(producer=['goal-continuation', 'route', 'g1']), False),
    (_row(principal='messaging:telegram'), False),
], ids=['relay', 'kanban', 'cron', 'body-not-urgent', 'urgent-cron', 'delegation', 'process', 'goal', 'human'])
def test_only_foreign_non_urgent_automation_is_holdable(row, held):
    assert holdable(row) is held


@pytest.mark.parametrize(('producer', 'text', 'held'), [
    (['plugin', 'session-relay', 'route', 'n1'], 'handoff', True),
    (['plugin', 'session-relay', 'route', 'n1'], '\U0001F6A8 Prod down', False),
    (['plugin', 'session-relay', 'route', 'n1'], '[inter-session note id=n1 from ops]\n\U0001F6A8 Prod down', False),
    (['plugin', 'session-relay', 'route', 'n1'], '[inter-session note id=n1 from ops]\nStatus\n\U0001F6A8 Quoted alert', True),
    (['kanban-wake', 'route', 'w1'], '\U0001F6A8 Build', True),
])
def test_local_automation_uses_trusted_identity_and_title(producer, text, held):
    row = _row(text=text)
    row['payload']['local_automation_v1'] = {'identity': json.dumps(producer)}
    assert holdable(row) is held


@pytest.mark.asyncio
async def test_relay_head_waits_while_attended_then_runs_when_idle(tmp_path, monkeypatch):
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    live = authority.sessions[ref.session_id]
    stamp = {'value': time.time()}
    monkeypatch.setattr(runner, '_load_attended_activity_stamp', lambda _key, **_kw: stamp['value'])
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda *_a: _ATTENDED)
    try:
        await authority._drain(ref)  # the human seed
        identity = json.dumps(['plugin', 'session-relay', metadata['gateway_session_key'], 'n1'])
        event = MessageEvent(text='[note] handoff', source=source, internal=True, metadata=dict(metadata))
        await authority.admit_automation(adapter, event, identity)

        assert (await authority._claim_next(ref, live))[0] == 'automation_wait'
        assert list_session_admissions(authority.db, session_id=ref.session_id)[0]['status'] == 'queued'

        stamp['value'] = time.time() - 31 * 60  # the topic went idle
        row, _first = await authority._claim_next(ref, live)
        assert row['status'] == 'started'
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_completion_passes_a_held_relay(tmp_path, monkeypatch):
    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    live = authority.sessions[ref.session_id]
    monkeypatch.setattr(runner, '_load_attended_activity_stamp', lambda _key, **_kw: time.time())
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda *_a: _ATTENDED)
    try:
        await authority._drain(ref)
        for text, producer in [('handoff', ['plugin', 'session-relay', live.route, 'n1']),
                               ('research done', ['completion', 'proc_1', ''])]:
            event = MessageEvent(text=text, source=source, internal=True, metadata=dict(metadata))
            await authority.admit_automation(adapter, event, json.dumps(producer))

        row, _ = await authority._claim_next(ref, live)
        assert row['payload']['text'] == 'research done'
        assert row['status'] == 'started'
        assert list_session_admissions(authority.db, session_id=ref.session_id)[0]['status'] == 'queued'
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_goal_cannot_claim_ahead_of_a_human_arriving_during_preflight(tmp_path, monkeypatch):
    from gateway import session_authority
    from hermes_state_runtime import admit_session_input

    _runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    live = authority.sessions[ref.session_id]
    try:
        await authority._drain(ref)
        event = MessageEvent(text='continue goal', source=source, internal=True, metadata=dict(metadata))
        await authority.admit_automation(adapter, event, json.dumps(['goal-continuation', live.route, 'g1']))
        claim = session_authority.claim_session_input

        def race(db, **kwargs):
            admit_session_input(db, epoch=authority.epoch, principal_id='api',
                                session_id=ref.session_id, request_id='pasted-transcript',
                                payload={'text': 'pasted transcript'})
            return claim(db, **kwargs)

        monkeypatch.setattr(session_authority, 'claim_session_input', race)
        row, _ = await authority._claim_next(ref, live)
        assert row is False
        selected, _passing, waiting = await authority._select_next(
            ref, live, list_session_admissions(authority.db, session_id=ref.session_id),
        )
        assert not waiting and selected is not None and selected['request_id'] == 'pasted-transcript'
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_all_queued_holds_expire_even_after_owner_reconstruction(tmp_path, monkeypatch):
    from gateway.session_attended_hold import held_admissions

    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    live = authority.sessions[ref.session_id]
    stamp = time.time()
    clock = stamp
    monkeypatch.setattr('gateway.session_attended_hold.time', SimpleNamespace(time=lambda: clock))
    monkeypatch.setattr(runner, '_load_attended_activity_stamp', lambda _key, **_kw: stamp)
    try:
        await authority._drain(ref)
        for note in ('n1', 'n2'):
            event = MessageEvent(text=note, source=source, internal=True, metadata=dict(metadata))
            await authority.admit_automation(adapter, event, json.dumps(['plugin', 'session-relay', live.route, note]))
        assert (await authority._claim_next(ref, live))[0] == 'automation_wait'
        queued = list_session_admissions(authority.db, session_id=ref.session_id)
        other = SessionAuthority(runner, profile_id=authority.profile_id, instance_id='new-owner',
                                 db=authority.db, epoch=authority.epoch)
        clock = stamp + HOLD_CAP_S - 1
        assert len(await held_admissions(other, ref, live, queued)) == 2
        clock += 1
        assert not await held_admissions(other, ref, live, queued)
    finally:
        authority.db.close()
