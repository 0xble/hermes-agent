"""Terminal admission results are capped at write time and stripped after the retry horizon.

A terminal result keeps what admission and recovery read (``final_response``, ``usage``,
``persisted_turn``) instead of the full cumulative transcript. ``stored_at`` starts the 7-day
clock. Rows written before it are left for the held backfill.
"""
import json
import time

import pytest

import hermes_cli.maintenance_window
import hermes_state_runtime as rt
from gateway.session_results import admission_result, retain_result
from hermes_state import SessionDB
from hermes_state_mutation_retirement import RETRY_HORIZON_S, strip_expired_results
from hermes_state_terminal import (
    MESSAGE_CONTENT_CAP,
    RESULT_PREFIX,
    RESULT_ROW_CAP,
    load_result,
    stored_result,
)
from tests.fakes.runtime_owner import begin_runtime_epoch as _begin_owned_runtime_epoch

REPLY = 'the exact reply'


def _result(messages, **extra):
    return {'result': {'final_response': REPLY, 'messages': messages, **extra},
            'usage': {'tokens_in': 1, 'tokens_out': 2}}


def _tool_messages(count, size):
    messages = [{'role': 'user', 'content': 'q'}]
    for n in range(count):
        messages.append({'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'c{n}', 'type': 'function'}]})
        messages.append({'role': 'tool', 'tool_call_id': f'c{n}', 'content': 'x' * size})
    messages.append({'role': 'assistant', 'content': REPLY})
    return messages


def _row_size(value):
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8'))


def test_tool_content_is_capped_even_when_the_result_is_marked_a_turn_suffix():
    value = stored_result(_result(_tool_messages(1, 200_000), _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    tool = next(m for m in value['result']['messages'] if m['role'] == 'tool')
    assert len(tool['content']) <= MESSAGE_CONTENT_CAP + 64
    assert 'truncated' in tool['content']
    assert value['result']['final_response'] == REPLY
    assert value['stored_at'] == 100.0


def test_the_row_cap_drops_transcript_but_keeps_the_reply_usage_and_persisted_turn():
    value = stored_result(_result(_tool_messages(40, 100_000), _messages_are_turn_suffix=True,
                                  persisted_turn={'session_id': 's1', 'turn_id': 3}),
                          user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    decoded = load_result(json.dumps(value))
    assert decoded['result']['final_response'] == REPLY
    assert decoded['result']['persisted_turn'] == {'session_id': 's1', 'turn_id': 3}
    assert decoded['usage'] == {'tokens_in': 1, 'tokens_out': 2}
    assert decoded['result']['_messages_dropped'] > 0


def test_a_reply_that_alone_exceeds_the_cap_is_never_truncated():
    # Exact retry serves final_response byte-exactly inside the horizon. The cap only sheds transcript.
    big = 'r' * (RESULT_ROW_CAP * 2)
    value = stored_result({'result': {'final_response': big, 'messages': [
        {'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': big}],
        '_messages_are_turn_suffix': True}, 'usage': {}}, user_message='q', stored_at=100.0)
    assert load_result(json.dumps(value))['result']['final_response'] == big
    assert load_result(json.dumps(value))['result']['messages'] == []


def _settle(db, epoch, sid, aid, messages):
    db.create_session(sid, source='api_server')
    rt.admit_session_input(db, epoch=epoch, principal_id='api', session_id=sid, request_id=aid,
                           payload={'text': 'input'})
    row = rt.claim_session_input(db, epoch=epoch, session_id=sid)
    retain_result(db, epoch=epoch, row=row, result=_result(messages, _messages_are_turn_suffix=True))
    return row['admission_id']


def _raw(db, admission_id):
    with db._read_ctx() as conn:
        return json.loads(conn.execute('SELECT value FROM state_meta WHERE key=?',
                                       (RESULT_PREFIX + admission_id,)).fetchone()[0])


def _put(db, admission_id, value):
    db._execute_write(lambda conn: conn.execute('UPDATE state_meta SET value=? WHERE key=?',
                                                (json.dumps(value), RESULT_PREFIX + admission_id)))


def _age(db, admission_id, seconds):
    value = _raw(db, admission_id)
    value['stored_at'] = time.time() - seconds
    _put(db, admission_id, value)


def _strip(db, limit=50):
    return db._execute_write(lambda conn: strip_expired_results(conn, limit=limit))


def test_settlement_stamps_stored_at_and_serves_the_reply(tmp_path):
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's1', 'a1', _tool_messages(1, 50))
        assert abs(_raw(db, aid)['stored_at'] - time.time()) < 60
        assert admission_result(db, aid)['result']['final_response'] == REPLY


def test_strip_removes_only_expired_transcripts_and_keeps_the_reply(tmp_path):
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        old = _settle(db, epoch, 's-old', 'a-old', _tool_messages(2, 100))
        _age(db, old, RETRY_HORIZON_S + 60)
        new = _settle(db, epoch, 's-new', 'a-new', _tool_messages(2, 100))
        legacy = _settle(db, epoch, 's-legacy', 'a-legacy', _tool_messages(2, 100))
        value = _raw(db, legacy)
        del value['stored_at']  # written before the stamp existed: the held backfill owns it
        _put(db, legacy, value)

        assert _strip(db) == (1, True)

        stripped = _raw(db, old)
        assert stripped['result']['messages'] == []
        assert '_turn_user_row' not in stripped['result']
        assert stripped['stored_at']
        assert admission_result(db, old)['result']['final_response'] == REPLY
        assert admission_result(db, old)['usage'] == {'tokens_in': 1, 'tokens_out': 2}
        assert _raw(db, new)['result']['messages']
        assert _raw(db, legacy)['result']['messages']
        assert _strip(db) == (0, True)


def test_strip_is_batched_and_resumes_from_its_cursor(tmp_path):
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        ids = [_settle(db, epoch, f's-{n}', f'a-{n}', _tool_messages(1, 50)) for n in range(3)]
        for aid in ids:
            _age(db, aid, RETRY_HORIZON_S + 60)

        assert _strip(db, limit=1) == (1, False)
        total, done = 1, False
        while not done:
            stripped, done = _strip(db, limit=1)
            total += stripped
        assert total == 3
        assert all(_raw(db, aid)['result']['messages'] == [] for aid in ids)


@pytest.mark.parametrize('window_open', [False, True])
def test_the_prune_pass_strips_live_results_only_inside_the_deletion_window(tmp_path, monkeypatch, window_open):
    monkeypatch.setattr(hermes_cli.maintenance_window, 'deletion_window_open', lambda: window_open)
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's-old', 'a-old', _tool_messages(1, 100))
        _age(db, aid, RETRY_HORIZON_S + 60)

        db.prune_sessions(older_than_days=None, within_deletion_window=window_open)

        assert (_raw(db, aid)['result']['messages'] == []) is window_open
