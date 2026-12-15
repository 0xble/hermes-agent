"""Owner restart reclaims a retirement note without replaying arbitrary relay work."""
import json
import uuid
from typing import Any

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_authority import LiveSession
from gateway.session_contract import SessionRef, Submission
from gateway.session_controls import AuthorityConnection
from hermes_state_runtime import admit_session_input, claim_session_input, list_session_admissions
from tests.fakes.runtime_owner import initialize_session_authority
from tests.gateway.test_unknown_automation_settles import Peer, _runner

NOTE = '[inter-session note id=test]\nRetire: approved delete\nRun telegram_topic action=retire now.'


def _relay_identity(thread='gw10:17'):
    return json.dumps(['plugin', 'session-relay', f'agent:main:telegram:dm:{thread}', uuid.uuid4().hex])


async def _relay_head(authority, _actor, _ref, identity):
    row = admit_session_input(
        authority.db, epoch=authority.epoch, principal_id='automation:agent:main:telegram:dm:gw10:17',
        session_id='s', request_id=identity,
        payload={'text': NOTE, 'native_text_v1': {
            'automation': {'identity': identity, 'owner': 's'},
            'event': {'message_id': identity},
            'source': {'platform': 'telegram', 'chat_id': 'gw10', 'chat_name': 'Tester', 'chat_topic': None,
                       'chat_type': 'dm', 'is_bot': False, 'thread_id': '17', 'user_id': 'human',
                       'user_name': 'Tester'},
            'timestamp': '1970-01-01T00:00:00+00:00',
            'route': 'agent:main:telegram:dm:gw10:17',
            'absorbed_synthetic': [],
        }})
    return row['admission_id']


def _lost_relay_turn(db, identity, tool_names, sid='s'):
    """Persist the lost turn: its input row, then one call+result per tool."""
    db.append_message(sid, 'user', NOTE, platform_message_id=identity)
    for name in tool_names:
        call_id = uuid.uuid4().hex
        db.append_message(sid, 'assistant', '', tool_calls=[
            {'id': call_id, 'type': 'function', 'function': {'name': name, 'arguments': '{}'}}])
        db.append_message(sid, 'tool', 'result', tool_name=name, tool_call_id=call_id)


async def _restart(tmp_path, monkeypatch, executed, tools, *, identity=None, tail=None, rotation=None):
    identity = identity or _relay_identity()
    store, runner = _runner(tmp_path, monkeypatch, executed)
    db = store._db
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='gw10')
    db.create_session('s', source='telegram')
    first = await initialize_session_authority(runner, profile_id='p', instance_id='owner-1')
    first.sessions['s'] = LiveSession(source, 's')
    ref = SessionRef('p', 's')
    actor = AuthorityConnection(first, Peer(), {'user_id': 'human'}).actor
    first._schedule = lambda ref: None
    head_id = await _relay_head(first, actor, ref, identity)
    follower = await first.submit(actor, Submission('follower', ref, {'text': 'FOLLOWER'}, 'queue'))
    claimed = claim_session_input(db, epoch=first.epoch, session_id='s')
    assert claimed['admission_id'] == head_id
    if rotation:
        if rotation == 'during':
            _lost_relay_turn(db, identity, ['read_file'])
        db.end_session('s', 'compression')
        db.create_session('tip', source='telegram', parent_session_id='s')
        if rotation == 'before':
            _lost_relay_turn(db, identity, ['read_file'], 'tip')
        else:
            db.append_message('tip', 'assistant', '', tool_calls=[{
                'id': 'effect', 'type': 'function', 'function': {'name': 'telegram_topic', 'arguments': '{}'}}])
    elif tools is not None:
        _lost_relay_turn(db, identity, tools)
    if tail:
        db.append_message('s', 'user', tail)
    second = await initialize_session_authority(runner, profile_id='p', instance_id='owner-2')
    second.sessions['s'] = LiveSession(source, 's')
    db: Any = store._db
    return db, second, head_id, follower.admission_id


@pytest.mark.asyncio
@pytest.mark.parametrize('tools', [['read_file'], ['kanban_show', 'search_files', 'tool_describe']])
async def test_retire_reclaims_same_fifo_head_after_restart(tmp_path, monkeypatch, tools):
    db, authority, head, follower = await _restart(tmp_path, monkeypatch, [], tools)
    try:
        claimed = claim_session_input(db, epoch=authority.epoch, session_id='s')
        assert isinstance(claimed, dict)
        assert claimed['admission_id'] == head
        assert claimed['payload']['text'] == NOTE
        assert [r['admission_id'] for r in list_session_admissions(db, session_id='s', pending_only=True)] == [head, follower]
        assert not db.get_messages('s')
        _lost_relay_turn(db, claimed['request_id'], tools)
        third = await initialize_session_authority(authority.runner, profile_id='p', instance_id='owner-3')
        again = claim_session_input(db, epoch=third.epoch, session_id='s')
        assert isinstance(again, dict) and again['admission_id'] == head
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('rotation', ['before', 'during'])
async def test_only_replay_preflight_proven_on_current_tip(tmp_path, monkeypatch, rotation):
    db, authority, head, follower = await _restart(tmp_path, monkeypatch, [], [], rotation=rotation)
    try:
        claimed = claim_session_input(db, epoch=authority.epoch, session_id='s')
        assert isinstance(claimed, dict)
        assert claimed['admission_id'] == (head if rotation == 'before' else follower)
        assert bool(db.get_messages('tip')) == (rotation == 'during')
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('tools,tail', [(['telegram_topic'], None), (['terminal'], None), (['skill_view'], None),
                                        (['browser_console'], None), ([], None), ([], 'later input'), (None, None)])
async def test_no_replay_without_exact_read_only_tail(tmp_path, monkeypatch, tools, tail):
    db, authority, head, follower = await _restart(tmp_path, monkeypatch, [], tools, tail=tail)
    try:
        claimed = claim_session_input(db, epoch=authority.epoch, session_id='s')
        assert isinstance(claimed, dict) and claimed['admission_id'] == follower
        rows = list_session_admissions(db, session_id='s', pending_only=False)
        assert next(r for r in rows if r['admission_id'] == head)['outcome'] == 'interrupted'
    finally:
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['none', 'unknown', 'pruned'])
async def test_repeated_restart_requires_real_completed_reads(tmp_path, monkeypatch, result):
    db, authority, head, follower = await _restart(tmp_path, monkeypatch, [], ['read_file'])
    try:
        claimed = claim_session_input(db, epoch=authority.epoch, session_id='s')
        assert claimed and claimed['admission_id'] == head
        _lost_relay_turn(db, claimed['request_id'], ['search_files'] if result == 'unknown' else [])
        db.append_message('s', 'assistant', '', tool_calls=[{
            'id': 'read', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{}'}}])
        db.append_message('s', 'tool', 'result', tool_name='read_file', tool_call_id='read',
                          effect_disposition=None if result == 'pruned' else result)
        if result == 'pruned':
            original = {'role': 'tool', 'content': 'result', 'tool_name': 'read_file', 'tool_call_id': 'read'}
            assert db.rewrite_pruned_rows('s', [(original, {**original, 'content': 'stub'})]) == 1
        third = await initialize_session_authority(authority.runner, profile_id='p', instance_id='owner-3')
        next_row = claim_session_input(db, epoch=third.epoch, session_id='s')
        assert next_row and next_row['admission_id'] == (head if result == 'pruned' else follower)
    finally:
        db.close()
