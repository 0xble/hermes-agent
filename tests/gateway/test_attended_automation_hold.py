"""Foreign automation waits at the FIFO head while a person attends the topic (#6585).

On 2026-12-03 a relay handoff claimed a topic one minute before Brian's meeting and held it for
ten minutes, so his transcript pastes waited behind it. Yielding FIFO places is not enough: the
relay was claimed before he typed.
"""
import json
import time

import pytest

from gateway.platforms.event import MessageEvent
from gateway.session_attended_hold import HOLD_CAP_S, hold_head, holdable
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
    (_row(producer=['plugin', 'session-relay', 'route', 'n1'], text='[note header]\n\U0001F6A8 Prod down'), False),
    (_row(principal=CRON_PRINCIPAL_ID, text='\U0001F6A8 Deadline in 10 min'), False),
    (_row(producer=['async_delegation', 'deleg_1', '']), False),
    (_row(producer=['completion', 'proc_1', '']), False),
    (_row(producer=['goal-continuation', 'route', 'g1']), False),
    (_row(principal='messaging:telegram'), False),
], ids=['relay', 'kanban', 'cron', 'urgent-relay', 'urgent-cron', 'delegation', 'process', 'goal', 'human'])
def test_only_foreign_non_urgent_automation_is_holdable(row, held):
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
        assert row['status'] == 'started' and authority.attended_holds == {}
    finally:
        authority.db.close()


def test_hold_is_bounded():
    from types import SimpleNamespace
    authority = SimpleNamespace(attended_holds={}, runner=None)
    live = SimpleNamespace(route='route')
    row = _row(producer=['kanban-wake', 'route', 'w1'])
    import gateway.session_attended_hold as hold
    original = hold._topic_attended
    hold._topic_attended = lambda *_a: True
    try:
        assert hold_head(authority, live, row, now=100.0) is True
        assert hold_head(authority, live, row, now=100.0 + HOLD_CAP_S - 1) is True
        assert hold_head(authority, live, row, now=100.0 + HOLD_CAP_S) is False
        assert authority.attended_holds == {}
    finally:
        hold._topic_attended = original
