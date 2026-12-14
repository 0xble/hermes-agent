"""A queued session-relay note yields to a person's input queued behind it.

Replays the admission envelopes of a topic where two relay notes queued ahead of a photo
ran first and held the person's turn for 11 minutes: the relay's background wait ended, but its
own model work did not. Other plugin turns keep their FIFO place.
"""
import json

import pytest

from gateway import session_automation_retry as retry

_ROUTE = 'agent:main:telegram:dm:42:77'
_SOURCE = {'chat_id': '42', 'chat_type': 'dm', 'is_bot': False, 'platform': 'telegram',
           'thread_id': '77', 'user_id': '42'}


def _plugin_row(admission_id, plugin_id, nonce):
    identity = json.dumps(['plugin', plugin_id, _ROUTE, nonce], separators=(',', ':'))
    return {
        'admission_id': admission_id, 'request_id': identity, 'status': 'queued',
        'principal_id': f'automation:{_ROUTE}',
        'payload': {'native_text_v1': {
            'absorbed_synthetic': [], 'automation': {'identity': identity, 'owner': 's1'},
            'event': {'message_id': identity}, 'route': _ROUTE, 'source': _SOURCE},
            'text': 'plugin notice'},
    }


def _person_row(admission_id, message_id, media=()):
    return {
        'admission_id': admission_id, 'request_id': message_id, 'status': 'queued',
        'principal_id': 'messaging:[null,"telegram","42","77","42"]',
        'payload': {'native_text_v1': {
            'attended_activity': {'marked': False, 'received_at': 1000.0},
            'event': {'message_id': message_id, 'media_types': list(media), 'reply_expected': True},
            'route': _ROUTE, 'source': _SOURCE}, 'text': 'what do you think?'},
    }


@pytest.fixture(autouse=True)
def _no_retry_clock(monkeypatch):
    monkeypatch.setattr(retry, 'retry_state', lambda store, admission_id: {})
    monkeypatch.setattr(retry, 'authority_persistence', lambda authority: None)


@pytest.mark.asyncio
async def test_queued_relay_notes_yield_to_the_person_behind_them():
    relay_a = _plugin_row('relay-a', 'session-relay', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
    relay_b = _plugin_row('relay-b', 'session-relay', 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')
    photo = _person_row('photo', 'm-photo', media=['image/jpg'])
    row, passing = await retry.claimable_head(object(), [relay_a, relay_b, photo])
    assert row is photo
    assert passing == ('relay-a', 'relay-b')
    # The relay notes run, in order, once the person's input is gone.
    row, passing = await retry.claimable_head(object(), [relay_a, relay_b])
    assert row is relay_a and passing == ()


@pytest.mark.asyncio
async def test_people_keep_their_own_order_ahead_of_a_relay():
    relay = _plugin_row('1', 'session-relay', 'a')
    photo = _person_row('2', 'm1', media=['image/jpg'])
    text = _person_row('3', 'm2')
    row, passing = await retry.claimable_head(object(), [relay, photo, text])
    assert row is photo and passing == ('1',)


@pytest.mark.asyncio
async def test_other_plugin_turns_keep_their_fifo_place():
    other = _plugin_row('1', 'desk', 'a')
    person = _person_row('2', 'm1')
    row, passing = await retry.claimable_head(object(), [other, person])
    assert row is other and passing == ()
    # A relay behind a non-yielding plugin turn never lets a person jump that turn.
    relay = _plugin_row('3', 'session-relay', 'b')
    row, passing = await retry.claimable_head(object(), [relay, other, person])
    assert row is relay and passing == ()