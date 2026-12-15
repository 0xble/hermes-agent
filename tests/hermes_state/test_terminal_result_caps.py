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
from hermes_state_mutation_retirement import (
    RETRY_HORIZON_S,
    strip_expired_results,
)
from hermes_state_terminal import (
    MESSAGE_CONTENT_CAP,
    RESULT_PREFIX,
    RESULT_ROW_CAP,
    result_age_key,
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


def test_multibyte_tool_content_and_an_oversized_user_row_are_bounded():
    value = stored_result(_result([{'role': 'tool', 'content': '界' * 30_000}],
                                  _messages_are_turn_suffix=True,
                                  _turn_user_row={'role': 'user', 'api_content': 'x' * RESULT_ROW_CAP}),
                          user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    for message in value['result']['messages']:
        assert len(message['content'].encode('utf-8')) <= MESSAGE_CONTENT_CAP


def test_the_row_cap_drops_transcript_but_keeps_the_reply_usage_and_persisted_turn():
    value = stored_result(_result(_tool_messages(200, 100_000), _messages_are_turn_suffix=True,
                                  persisted_turn={'session_id': 's1', 'turn_id': 3}),
                          user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    decoded = load_result(json.dumps(value))
    assert decoded['result']['final_response'] == REPLY
    assert decoded['result']['persisted_turn'] == {'session_id': 's1', 'turn_id': 3}
    assert decoded['usage'] == {'tokens_in': 1, 'tokens_out': 2}
    assert decoded['result']['_messages_dropped'] > 0
    _assert_every_tool_has_its_call(decoded['result']['messages'])


def test_a_reply_that_alone_exceeds_the_cap_is_never_truncated():
    # Exact retry serves final_response byte-exactly inside the horizon. The cap only sheds transcript.
    big = 'r' * (RESULT_ROW_CAP * 2)
    value = stored_result({'result': {'final_response': big, 'messages': [
        {'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': big}],
        '_messages_are_turn_suffix': True}, 'usage': {}}, user_message='q', stored_at=100.0)
    assert load_result(json.dumps(value))['result']['final_response'] == big
    # The closing reply row is kept by reference (stored once), so chained history still sees it.
    assert load_result(json.dumps(value))['result']['messages'] == [{'role': 'assistant', 'content': big}]


def _assert_every_tool_has_its_call(messages):
    calls = {c['id'] for m in messages if m.get('role') == 'assistant' for c in m.get('tool_calls') or []}
    assert all(m['tool_call_id'] in calls for m in messages if m.get('role') == 'tool')


def test_a_row_over_the_cap_first_shrinks_tool_outputs_and_keeps_every_message():
    value = stored_result(_result(_tool_messages(40, 100_000), _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    assert '_messages_dropped' not in value['result']
    assert len(value['result']['messages']) == 82


def test_a_compression_snapshot_is_shortened_never_cut_from_the_front():
    snapshot = [{'role': 'user', 'content': 'SUMMARY-OF-REWRITTEN-PREFIX'}] + _tool_messages(200, 100_000)[1:]
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    messages = load_result(json.dumps(value))['result']['messages']
    assert messages[0]['content'] == 'SUMMARY-OF-REWRITTEN-PREFIX'
    assert _row_size(value) <= RESULT_ROW_CAP
    _assert_every_tool_has_its_call(messages)


def test_the_chained_responses_history_stays_valid_after_the_cap():
    from gateway.platforms.api_server import APIServerAdapter
    value = stored_result(_result(_tool_messages(200, 100_000), _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    decoded = load_result(json.dumps(value))
    history = APIServerAdapter._build_response_conversation_history([], 'q', decoded['result'], REPLY)
    _assert_every_tool_has_its_call(history)
    assert history[-1]['content'] == REPLY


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
    old_key = result_age_key(value['stored_at'], admission_id)
    value['stored_at'] = time.time() - seconds
    _put(db, admission_id, value)
    new_key = result_age_key(value['stored_at'], admission_id)
    assert db._execute_write(lambda conn: conn.execute(
        'UPDATE state_meta SET key=? WHERE key=?', (new_key, old_key)).rowcount) == 1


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


def test_strip_is_batched_and_resumes_with_the_next_due_entry(tmp_path):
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
    import hermes_state_mutation_retirement
    monkeypatch.setattr(hermes_cli.maintenance_window, 'deletion_window_open', lambda: window_open)
    monkeypatch.setattr(hermes_state_mutation_retirement, 'result_strip_window_open', lambda at=None: True)
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's-old', 'a-old', _tool_messages(1, 100))
        _age(db, aid, RETRY_HORIZON_S + 60)

        db.prune_sessions(older_than_days=None, within_deletion_window=window_open)

        assert (_raw(db, aid)['result']['messages'] == []) is window_open


def test_a_new_row_over_the_cap_is_still_stripped(tmp_path):
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's-big', 'a-big', _tool_messages(1, 50))
        value = _raw(db, aid)
        value['result']['final_response'] = value['result']['messages'][-1]['content'] = 'r' * (RESULT_ROW_CAP + 1)
        _put(db, aid, value)
        _age(db, aid, RETRY_HORIZON_S + 60)
        assert _strip(db) == (1, True)
        assert _raw(db, aid)['result']['messages'] == []
        assert len(_raw(db, aid)['result']['final_response']) == RESULT_ROW_CAP + 1


def test_an_old_multi_megabyte_row_is_passed_over_unread(tmp_path):
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's-old', 'a-old', _tool_messages(1, 50))
        value = _raw(db, aid)
        db._execute_write(lambda conn: conn.execute('DELETE FROM state_meta WHERE key=?',
                             (result_age_key(value.pop('stored_at'), aid),)))
        value['result']['messages'][1]['content'] = 'x' * (3 * 1024**2)
        _put(db, aid, value)
        assert _strip(db) == (0, True)
        assert _raw(db, aid)['result']['messages']


def test_a_late_settling_turn_does_not_block_expiry(tmp_path):
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        db.create_session('s-slow', source='api_server')
        rt.admit_session_input(db, epoch=epoch, principal_id='api', session_id='s-slow', request_id='slow',
                               payload={'text': 'input'})
        slow = rt.claim_session_input(db, epoch=epoch, session_id='s-slow')  # started, settles last
        later = _settle(db, epoch, 's-later', 'later', _tool_messages(1, 50))
        _age(db, later, RETRY_HORIZON_S + 60)
        assert _strip(db) == (1, True)  # a slow or abandoned turn cannot hold back other sessions
        retain_result(db, epoch=epoch, row=slow, result=_result(_tool_messages(1, 50), _messages_are_turn_suffix=True))
        _age(db, slow['admission_id'], RETRY_HORIZON_S + 60)
        assert _strip(db) == (1, True)


def test_window_closing_at_writer_acquisition_leaves_work_for_tomorrow(tmp_path, monkeypatch):
    import hermes_state_mutation_retirement
    from hermes_state_mutation_retirement import strip_expired_results_paced
    monkeypatch.setattr(hermes_state_mutation_retirement, 'result_strip_window_open', lambda at=None: True)
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's1', 'a1', _tool_messages(1, 50))
        _age(db, aid, RETRY_HORIZON_S + 60)
        checks = iter((True, False))
        assert strip_expired_results_paced(db, window_open=lambda: next(checks)) == 0
        assert _raw(db, aid)['result']['messages']
        assert _strip(db) == (1, True)


@pytest.mark.parametrize('clock, expected', [
    ('2026-12-15T23:59:59-08:00', False), ('2026-12-16T00:00:00-08:00', True),
    ('2026-12-16T01:14:59-08:00', True), ('2026-12-16T01:15:00-08:00', False),
    ('2026-07-01T00:30:00-07:00', True), ('2026-07-01T07:30:00+00:00', True),
    ('2026-12-16T03:00:00-08:00', False), ('2026-12-16T00:30:00-05:00', False),
])
def test_the_result_strip_window_is_midnight_to_0115_pacific(clock, expected):
    from datetime import datetime
    from hermes_state_mutation_retirement import result_strip_window_open
    assert result_strip_window_open(datetime.fromisoformat(clock)) is expected


@pytest.mark.parametrize('pacific_open', [False, True])
def test_the_strip_needs_the_pacific_window_even_when_the_deletion_window_is_open(tmp_path, monkeypatch, pacific_open):
    # The default deletion window is 02:00-05:00 and an empty one allows every hour.
    import hermes_state_mutation_retirement
    from hermes_state_mutation_retirement import strip_expired_results_paced
    monkeypatch.setattr(hermes_state_mutation_retirement, 'result_strip_window_open',
                        lambda at=None: pacific_open)
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's1', 'a1', _tool_messages(1, 50))
        _age(db, aid, RETRY_HORIZON_S + 60)
        assert strip_expired_results_paced(db, window_open=lambda: True) == int(pacific_open)
        assert (_raw(db, aid)['result']['messages'] == []) is pacific_open


def test_the_pacific_window_closing_at_writer_acquisition_stops_the_strip(tmp_path, monkeypatch):
    import hermes_state_mutation_retirement
    from hermes_state_mutation_retirement import strip_expired_results_paced
    checks = iter((True, False))
    monkeypatch.setattr(hermes_state_mutation_retirement, 'result_strip_window_open', lambda at=None: next(checks))
    with SessionDB(tmp_path / 'state.db') as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        aid = _settle(db, epoch, 's1', 'a1', _tool_messages(1, 50))
        _age(db, aid, RETRY_HORIZON_S + 60)
        assert strip_expired_results_paced(db, window_open=lambda: True) == 0
        assert _raw(db, aid)['result']['messages']


@pytest.fixture
def references(monkeypatch):
    """Release step 2: the reference envelopes beyond ``reply_ref`` are written."""
    import hermes_state_terminal
    monkeypatch.setattr(hermes_state_terminal, 'REFERENCE_WRITES', True)


def test_a_long_cron_answer_keeps_every_recovery_field_when_the_transcript_is_shed(references):
    # A cron settlement stores the answer twice (final_response and cron_result[2]); an answer
    # past half the row cap forces the last-resort outcome, which must keep what recovery reads.
    answer = 'a' * (RESULT_ROW_CAP // 2 + 1024)
    cron_result = [True, 'out', answer, None]
    value = stored_result({'result': {
        'final_response': answer, 'messages': _tool_messages(20, 100_000)[:-1] + [{'role': 'assistant', 'content': answer}],
        'cron_result': cron_result, 'cron_job_flags': {'quota_hold': True}, 'completed': True, 'failed': False,
        'interrupted': True, 'interrupt_message': 'Gateway restarting', '_messages_are_turn_suffix': True,
    }, 'usage': {}}, user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    assert json.dumps(value).count('a' * 1000) == len(answer) // 1000
    decoded = load_result(json.dumps(value))['result']
    assert decoded['final_response'] == answer
    assert decoded['cron_result'] == cron_result
    assert decoded['cron_job_flags'] == {'quota_hold': True}
    assert decoded['interrupt_message'] == 'Gateway restarting'


def test_a_distinct_cron_answer_is_stored_as_is():
    value = stored_result({'result': {'final_response': 'a', 'cron_result': [False, 'out', 'b', 'boom'],
                                      'messages': []}, 'usage': {}}, user_message='q', stored_at=100.0)
    assert value['result']['cron_result'] == [False, 'out', 'b', 'boom']
    assert load_result(json.dumps(value))['result']['cron_result'] == [False, 'out', 'b', 'boom']


def test_a_legacy_row_with_an_inline_cron_answer_reads_unchanged():
    legacy = {'result': {'final_response': 'a', 'cron_result': [True, '', 'a', None], 'messages': []}, 'usage': {}}
    assert load_result(json.dumps(legacy)) == legacy


def test_the_compressor_assistant_summary_after_a_protected_head_survives_the_row_cap():
    # protect_first_n leaves a head ending in an assistant row, so _summary_placement writes the
    # summary as an assistant row behind it, not as a leading user row.
    head = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'first ask'},
            {'role': 'assistant', 'content': 'first answer'}]
    summary = {'role': 'assistant', 'content': 'SUMMARY-OF-REWRITTEN-PREFIX', '_compressed_summary': True}
    snapshot = head + [summary] + _tool_messages(200, 100_000)
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    messages = load_result(json.dumps(value))['result']['messages']
    assert _row_size(value) <= RESULT_ROW_CAP
    assert any(m.get('content') == 'SUMMARY-OF-REWRITTEN-PREFIX' for m in messages)
    assert value['result']['_messages_dropped'] > 0
    _assert_every_tool_has_its_call(messages)


def test_a_summary_merged_into_a_tool_calling_row_keeps_its_call_group():
    merged = {'role': 'assistant', 'content': 'prior\n\nSUMMARY', '_compressed_summary': True,
              'tool_calls': [{'id': 'm0', 'type': 'function'}]}
    snapshot = [{'role': 'user', 'content': 'q'}, merged, {'role': 'tool', 'tool_call_id': 'm0', 'content': 'r'}] \
        + _tool_messages(200, 100_000)[1:]
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    messages = load_result(json.dumps(value))['result']['messages']
    assert _row_size(value) <= RESULT_ROW_CAP
    assert messages[1]['content'] == 'prior\n\nSUMMARY'
    assert messages[2] == {'role': 'tool', 'tool_call_id': 'm0', 'content': 'r'}
    _assert_every_tool_has_its_call(messages)


def test_the_tool_pass_keeps_the_general_cap_on_assistant_and_user_rows():
    # The first pass is over the row cap, so tool output is tightened. Non-tool rows must stay
    # within MESSAGE_CONTENT_CAP, except the closing reply, which is kept by reference.
    messages = [{'role': 'user', 'content': 'u' * 100_000},
                {'role': 'assistant', 'content': 'n' * 100_000}] + _tool_messages(30, 100_000)[1:]
    value = stored_result(_result(messages, _messages_are_turn_suffix=True), user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    assert '_messages_dropped' not in value['result']
    for message in value['result']['messages']:
        if isinstance(message.get('content'), str):
            assert len(message['content'].encode('utf-8')) <= MESSAGE_CONTENT_CAP
    assert load_result(json.dumps(value))['result']['messages'][-1]['content'] == REPLY


def test_lone_surrogates_in_tool_output_do_not_abort_the_row():
    # surrogateescape reads put U+DC80.. in tool output; capping must not raise, or settlement rolls back.
    messages = _tool_messages(2, 50)
    messages[2]['content'] = 'a\udc80b' * 20_000
    value = stored_result(_result(messages, _messages_are_turn_suffix=True), user_message='q', stored_at=100.0)
    assert value['result']['final_response'] == REPLY
    assert len(json.dumps(value, ensure_ascii=False).encode('utf-8', errors='replace')) < RESULT_ROW_CAP


def test_the_last_resort_row_keeps_session_usage_and_a_tool_row_summary():
    merged = {'role': 'tool', 'tool_call_id': 'm0', 'content': 'TOOL-ROW-SUMMARY', '_compressed_summary': True}
    snapshot = [{'role': 'user', 'content': 'q'}, merged] + _tool_messages(200, 100_000)[1:]
    row = _result(snapshot, _compressed=True, _messages_are_turn_suffix=True, cron_result=[True, 'o', 'a' * 140_000, None],
                  cron_job_flags={'pad': 'b' * 140_000})
    row['session_usage'] = {'total': 7}
    value = stored_result(row, user_message='q', stored_at=100.0)
    assert value['session_usage'] == {'total': 7}
    messages = value['result']['messages']
    assert any(m.get('content') == 'TOOL-ROW-SUMMARY' for m in messages)
    # The tool rows left are output skeletons: no payload, every result beside its call.
    assert all(m['content'] == '[output omitted]' for m in messages if m.get('role') == 'tool')
    _assert_every_tool_has_its_call(messages)


def test_a_short_summary_merged_into_an_oversized_carrier_row_keeps_the_summary_text():
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER
    merged = {'role': 'assistant', 'content': 'p' * 100_000 + '\n\n' + _MERGED_SUMMARY_DELIMITER + '\n\nMERGED-SUMMARY-TEXT',
              '_compressed_summary': True}
    snapshot = [{'role': 'user', 'content': 'q'}, merged] + _tool_messages(200, 100_000)[1:]
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    messages = load_result(json.dumps(value))['result']['messages']
    assert _row_size(value) <= RESULT_ROW_CAP
    assert any('MERGED-SUMMARY-TEXT' in m.get('content', '') for m in messages)


def test_a_compressed_row_over_the_cap_still_replays_the_closing_reply():
    from gateway.platforms.api_server import APIServerAdapter
    summary = {'role': 'assistant', 'content': 'SUMMARY-OF-REWRITTEN-PREFIX', '_compressed_summary': True}
    snapshot = [{'role': 'user', 'content': 'q'}, summary] + _tool_messages(200, 100_000)[1:]
    row = _result(snapshot, _compressed=True, _messages_are_turn_suffix=True,
                  cron_result=[True, 'o', 'a' * 140_000, None], cron_job_flags={'pad': 'b' * 140_000})
    value = stored_result(row, user_message='q', stored_at=100.0)
    decoded = load_result(json.dumps(value))
    history = APIServerAdapter._build_response_conversation_history([], 'q', decoded['result'], REPLY)
    assert {k: history[-1][k] for k in ('role', 'content')} == {'role': 'assistant', 'content': REPLY}
    assert len(history[-1].get('reasoning', '')) <= 512
    assert any(m.get('content') == 'SUMMARY-OF-REWRITTEN-PREFIX' for m in history)


def test_a_short_lone_surrogate_in_tool_output_is_serializable():
    messages = _tool_messages(2, 50)
    messages[2]['content'] = 'a\udc80b'
    value = stored_result(_result(messages, _messages_are_turn_suffix=True), user_message='q', stored_at=100.0)
    json.dumps(value, ensure_ascii=False).encode('utf-8')
    assert value['result']['messages'][2]['content'] == 'a?b'


@pytest.mark.parametrize('prepend', [False, True])
def test_a_summary_merged_into_an_oversized_image_carrier_keeps_bounded_handoff_text(prepend):
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER, _SUMMARY_END_MARKER
    from gateway.platforms.api_server import APIServerAdapter
    image = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'A' * 400_000}}
    if prepend:
        content = [{'type': 'text', 'text': 'IMAGE-SUMMARY-TEXT\n\n' + _SUMMARY_END_MARKER + '\n\n'}, image,
                   {'type': 'text', 'text': 'live ask'}]
        snapshot = [{'role': 'user', 'content': content, '_compressed_summary': True}]
    else:
        content = [{'type': 'text', 'text': 'prior'}, image,
                   {'type': 'text', 'text': '\n\n' + _MERGED_SUMMARY_DELIMITER + '\n\nIMAGE-SUMMARY-TEXT\n\n' + _SUMMARY_END_MARKER}]
        snapshot = [{'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': content, '_compressed_summary': True}]
    snapshot += _tool_messages(20, 100_000)[1:]
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    decoded = load_result(json.dumps(value))
    history = APIServerAdapter._build_response_conversation_history([], 'q', decoded['result'], REPLY)
    assert any('IMAGE-SUMMARY-TEXT' in str(m.get('content')) for m in history)
    assert not any('data:image' in str(m.get('content')) for m in history)
    assert history[-1] == {'role': 'assistant', 'content': REPLY}
    if prepend:
        # The carrier also held this turn's live ask; the projection keeps it beside the handoff.
        assert any(m.get('role') == 'user' and 'live ask' in str(m.get('content')) for m in history)


def test_a_short_closing_reply_with_oversized_reasoning_sidecars_stays_under_the_row_cap():
    from gateway.platforms.api_server import APIServerAdapter
    summary = {'role': 'assistant', 'content': 'SUMMARY-OF-REWRITTEN-PREFIX', '_compressed_summary': True}
    snapshot = [{'role': 'user', 'content': 'q'}, summary] + _tool_messages(20, 100_000)[1:]
    thought = 'r' * 140_000
    snapshot[-1] = {'role': 'assistant', 'content': REPLY, 'reasoning': thought, 'reasoning_content': thought,
                    'reasoning_details': [{'type': 'reasoning.text', 'text': thought}]}
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    decoded = load_result(json.dumps(value))
    assert decoded['result']['final_response'] == REPLY
    history = APIServerAdapter._build_response_conversation_history([], 'q', decoded['result'], REPLY)
    assert {k: history[-1][k] for k in ('role', 'content')} == {'role': 'assistant', 'content': REPLY}
    assert len(history[-1].get('reasoning', '')) <= 512
    assert any(m.get('content') == 'SUMMARY-OF-REWRITTEN-PREFIX' for m in history)


def test_a_compressed_row_over_the_cap_keeps_the_current_user_row_as_the_turn_boundary():
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.platforms.api_server_turn_boundary import response_turn_start_index
    summary = {'role': 'assistant', 'content': 'SUMMARY', '_compressed_summary': True,
               'tool_calls': [{'id': 'old', 'type': 'function', 'function': {'name': 'old_tool', 'arguments': '{}'}}]}
    image = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'A' * 400_000}}
    snapshot = [{'role': 'user', 'content': 'first'}, summary,
                {'role': 'tool', 'tool_call_id': 'old', 'content': 'old output'},
                {'role': 'user', 'content': [{'type': 'text', 'text': 'current ask'}, image]},
                {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(snapshot, _compressed=True), user_message='current ask', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    result = load_result(json.dumps(value))['result']
    assert any(m.get('role') == 'user' and 'current ask' in str(m.get('content')) for m in result['messages'])
    start = response_turn_start_index([], 'current ask', result)
    items = APIServerAdapter._extract_output_items(result, start)
    assert [i['type'] for i in items] == ['message']
    history = APIServerAdapter._build_response_conversation_history([], 'current ask', result, REPLY)
    assert any(m.get('role') == 'user' and 'current ask' in str(m.get('content')) for m in history)
    assert history[-1] == {'role': 'assistant', 'content': REPLY}


@pytest.mark.parametrize('role', ['user', 'assistant'])
def test_list_text_parts_are_capped_even_when_the_row_fits(role):
    messages = [{'role': 'user', 'content': 'q'},
                {'role': role, 'content': [{'type': 'text', 'text': 'x' * 100_000}]},
                {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(messages, _messages_are_turn_suffix=True), user_message='q', stored_at=100.0)
    text = value['result']['messages'][1]['content'][0]['text']
    assert len(text.encode('utf-8')) <= MESSAGE_CONTENT_CAP
    assert text.endswith('truncated]')


def test_list_capping_keeps_the_merged_handoff_text():
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER
    carrier = {'role': 'assistant', '_compressed_summary': True,
               'content': [{'type': 'text', 'text': 'p' * 100_000},
                           {'type': 'text', 'text': _MERGED_SUMMARY_DELIMITER + '\n\nLIST-HANDOFF'}]}
    messages = [{'role': 'user', 'content': 'q'}, carrier, {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(messages, _compressed=True), user_message='q', stored_at=100.0)
    parts = value['result']['messages'][1]['content']
    assert sum(len(p['text'].encode('utf-8')) for p in parts) <= MESSAGE_CONTENT_CAP
    assert 'LIST-HANDOFF' in parts[1]['text']


def test_the_last_resort_shrinks_handoff_rows_to_fit_beside_a_long_answer():
    long_reply = 'z' * 256_000
    summary = {'role': 'assistant', 'content': 'S' * 30_000, '_compressed_summary': True}
    snapshot = [{'role': 'user', 'content': 'u' * 30_000}, summary] + _tool_messages(20, 100_000)[1:-1]
    snapshot.append({'role': 'assistant', 'content': long_reply})
    row = {'result': {'final_response': long_reply, 'messages': snapshot, '_compressed': True},
           'usage': {'tokens_in': 1}}
    value = stored_result(row, user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    decoded = load_result(json.dumps(value))['result']
    assert decoded['final_response'] == long_reply
    assert decoded['messages'][-1] == {'role': 'assistant', 'content': long_reply}
    assert any(str(m.get('content', '')).startswith('S') for m in decoded['messages'][:-1])

@pytest.mark.parametrize('handoff_first', [False, True])
def test_several_oversized_list_text_parts_share_one_budget(handoff_first):
    from agent.context_compressor import _MERGED_SUMMARY_DELIMITER
    parts = [{'type': 'text', 'text': 'a' * 100_000}, {'type': 'text', 'text': 'b' * 100_000},
             {'type': 'text', 'text': 'c' * 100_000}]
    message = {'role': 'assistant', 'content': parts}
    if handoff_first:
        parts.insert(0, {'type': 'text', 'text': _MERGED_SUMMARY_DELIMITER + '\n\n' + 'H' * 100_000})
        message['_compressed_summary'] = True
    messages = [{'role': 'user', 'content': 'q'}, message, {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(messages, _messages_are_turn_suffix=True), user_message='q', stored_at=100.0)
    texts = [p['text'] for p in value['result']['messages'][1]['content']]
    assert sum(len(t.encode('utf-8')) for t in texts) <= MESSAGE_CONTENT_CAP
    if handoff_first:
        assert 'H' in texts[0]


def test_a_short_lone_surrogate_in_a_list_text_part_is_serializable():
    messages = [{'role': 'user', 'content': 'q'},
                {'role': 'assistant', 'content': [{'type': 'text', 'text': 'a\udc80b'}]},
                {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(messages, _messages_are_turn_suffix=True), user_message='q', stored_at=100.0)
    json.dumps(value, ensure_ascii=False).encode('utf-8')
    assert value['result']['messages'][1]['content'][0]['text'] == 'a?b'


def test_a_turn_runner_result_stores_a_long_answer_once_and_fits():
    """The gateway result repeats the answer as delivery_text and _model_final_response."""
    answer = 'z' * 100_000
    snapshot = [{'role': 'user', 'content': 'q'},
                {'role': 'assistant', 'content': 'SUMMARY', '_compressed_summary': True}]
    snapshot += _tool_messages(20, 100_000)[1:-1] + [{'role': 'assistant', 'content': answer}]
    row = {'result': {'final_response': answer, 'delivery_text': answer, '_model_final_response': answer,
                      'messages': snapshot, '_compressed': True, 'interrupt_message': None},
           'usage': {'tokens_in': 1}}
    value = stored_result(row, user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    assert json.dumps(value).count('z' * 1000) == 100
    decoded = load_result(json.dumps(value))['result']
    assert decoded['final_response'] == answer
    assert decoded['messages'][-1] == {'role': 'assistant', 'content': answer}
    from hermes_cli.goal_turn_outcome import model_final_response
    assert model_final_response(decoded) == answer


def test_a_distinct_delivery_copy_is_kept():
    row = {'result': {'final_response': '', 'delivery_text': 'sorry, that failed', '_model_final_response': '',
                      'messages': [{'role': 'user', 'content': 'q'}]}, 'usage': {}}
    value = stored_result(row, user_message='q', stored_at=100.0)
    assert value['result']['delivery_text'] == 'sorry, that failed'
    assert '_model_final_response' not in value['result']


def test_the_last_resort_sheds_reasoning_so_a_near_cap_reply_fits():
    long_reply = 'z' * 240_000
    summary = {'role': 'assistant', 'content': 'SUMMARY', '_compressed_summary': True}
    snapshot = [{'role': 'user', 'content': 'q'}, summary] + _tool_messages(20, 100_000)[1:-1]
    snapshot.append({'role': 'assistant', 'content': long_reply})
    row = {'result': {'final_response': long_reply, 'messages': snapshot, '_compressed': True,
                      'last_reasoning': 'r' * 40_000},
           'usage': {'tokens_in': 1}}
    value = stored_result(row, user_message='q', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    decoded = load_result(json.dumps(value))['result']
    assert decoded['final_response'] == long_reply
    assert decoded['messages'][-1] == {'role': 'assistant', 'content': long_reply}


@pytest.mark.parametrize('form', ['string', 'list'])
@pytest.mark.parametrize('last_resort', [False, True])
def test_an_oversized_leading_summary_keeps_the_live_ask(form, last_resort):
    from agent.context_compressor import _SUMMARY_END_MARKER, user_originated_turn_view
    from gateway.platforms.api_server import APIServerAdapter
    handoff = 'S' * 100_000 + '\n\n' + _SUMMARY_END_MARKER + '\n\n'
    if form == 'string':
        content = handoff + 'LIVE-ASK'
    else:
        content = [{'type': 'text', 'text': handoff}, {'type': 'text', 'text': 'LIVE-ASK'}]
    carrier = {'role': 'user', 'content': content, '_compressed_summary': True}
    # Pinned system rows force projection even after oversized reasoning is removed.
    closing = ({'role': 'assistant', 'content': REPLY, 'reasoning': 'r' * RESULT_ROW_CAP} if last_resort
               else {'role': 'assistant', 'content': REPLY})
    pinned = [{'role': 'system', 'content': 'p' * 30000} for _ in range(9 if last_resort else 0)]
    snapshot = pinned + [carrier] + (_tool_messages(20, 100_000)[1:-1] if last_resort else []) + [closing]
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='LIVE-ASK', stored_at=100.0)
    assert _row_size(value) <= RESULT_ROW_CAP
    result = load_result(json.dumps(value))['result']
    if last_resort:
        # The projection ran: transcript reduced to handoff, live ask, output skeletons and the reply.
        assert all(m['content'] == '[output omitted]' for m in result['messages'] if m.get('role') == 'tool')
        assert {k: result['messages'][-1][k] for k in ('role', 'content')} == {'role': 'assistant', 'content': REPLY}
        # Pinned system rows only shrink to bounded text inside the projection.
        assert all(len(m['content']) <= 4096 for m in result['messages'] if m.get('role') == 'system')
    else:
        stored = result['messages'][0]
        assert len(json.dumps(stored['content'], ensure_ascii=False).encode('utf-8')) <= MESSAGE_CONTENT_CAP + 64
        assert 'LIVE-ASK' in str(user_originated_turn_view(stored)['content'])
    history = APIServerAdapter._build_response_conversation_history([], 'LIVE-ASK', result, REPLY)
    assert any(m.get('role') == 'user' and 'LIVE-ASK' in str(m.get('content')) for m in history)
    assert any('S' * 100 in str(m.get('content')) for m in history)
    assert {k: history[-1][k] for k in ('role', 'content')} == {'role': 'assistant', 'content': REPLY}


@pytest.mark.parametrize('short_content', [False, True])
def test_a_compressed_snapshot_does_not_keep_an_oversized_api_content_sidecar(short_content):
    from agent.turn_context import substitute_api_content
    ask = 'q' if short_content else 'u' * 80 * 1024
    user = {'role': 'user', 'content': ask, 'api_content': 'memory ' + 'm' * 81 * 1024 + ask}
    snapshot = [{'role': 'user', 'content': 'SUMMARY', '_compressed_summary': True},
                {'role': 'assistant', 'content': 'ok'}, user, {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message=ask, stored_at=100.0)
    assert _row_size(value) <= 2 * MESSAGE_CONTENT_CAP
    stored = load_result(json.dumps(value))['result']['messages'][2]
    assert 'api_content' not in stored
    replay = dict(stored)
    substitute_api_content(replay)
    assert replay['content'] == stored['content']


def test_a_short_api_content_sidecar_on_unchanged_content_is_kept():
    user = {'role': 'user', 'content': 'q', 'api_content': 'memory q'}
    snapshot = [{'role': 'user', 'content': 'SUMMARY', '_compressed_summary': True}, user,
                {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(snapshot, _compressed=True, _messages_are_turn_suffix=True),
                          user_message='q', stored_at=100.0)
    assert value['result']['messages'][1] == user


def test_an_oversized_turn_user_row_is_not_stored_uncut():
    from gateway.platforms.api_server import APIServerAdapter
    ask = 'u' * 80 * 1024
    messages = [{'role': 'user', 'content': ask, 'api_content': 'memory ' + 'm' * 81 * 1024 + ask},
                {'role': 'assistant', 'content': REPLY}]
    value = stored_result(_result(messages), user_message=ask, stored_at=100.0)
    assert _row_size(value) <= 2 * MESSAGE_CONTENT_CAP
    result = load_result(json.dumps(value))['result']
    history = APIServerAdapter._build_response_conversation_history([], ask, result, REPLY)
    assert any(m.get('role') == 'user' and m.get('content') == ask for m in history)
    assert history[-1] == {'role': 'assistant', 'content': REPLY}

@pytest.mark.parametrize('script', [False, True])
def test_cron_document_reuses_the_exact_answer(script, references):
    answer = 'answer\r\nmore\r' * 12000
    logged = answer.replace('\r\n', '\n').replace('\r', '\n')
    doc = ('header\n---\n\n' + answer + '\n' if script else
           f'prompt\n**Response Characters:** {len(logged)}\n## Response\n\n{logged}\n')
    cron = [True, doc, answer, None]
    row = stored_result(_result([], final_response=answer, cron_result=cron), user_message='', stored_at=1)
    assert _row_size(row) <= RESULT_ROW_CAP
    assert load_result(json.dumps(row))['result']['cron_result'] == cron


def test_optional_replay_is_bounded_even_below_the_row_limit():
    messages = _tool_messages(1, 8)
    messages[1]['tool_calls'][0]['function'] = {'name': 'call', 'arguments': json.dumps({'x': 'x' * 60000})}
    messages[-1]['reasoning'] = 'r' * 60000
    messages.insert(0, {'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'x' * 60000}}]})
    row = stored_result(_result(messages, _compressed=True), user_message='q', stored_at=1)
    replay = load_result(json.dumps(row))['result']['messages']
    assert all(_row_size(m) <= MESSAGE_CONTENT_CAP for m in replay)
    _assert_every_tool_has_its_call(replay)
    assert replay[-1]['content'] == REPLY


@pytest.mark.parametrize('handoff', [False, True])
@pytest.mark.parametrize('pressure', [False, True])
def test_compressed_live_image_and_promoted_reply_replay(handoff, pressure):
    from agent.context_compressor import _SUMMARY_END_MARKER
    from agent.turn_context import substitute_api_content
    from gateway.platforms.api_server import APIServerAdapter
    ask = [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'a' * 80000}}]
    prefix = [{'type': 'text', 'text': 'HANDOFF\n\n' + _SUMMARY_END_MARKER + '\n\n'}] if handoff else []
    answer = 'a reply ' * 9000
    messages: list[dict] = [{'role': 'system', 'content': 's' * 30000} for _ in range(8 if pressure else 0)]
    messages += [{'role': 'user', 'content': prefix + ask, '_compressed_summary': handoff},
                 {'role': 'assistant', 'content': '', 'api_content': answer}]
    row = stored_result(_result(messages, final_response=answer, _compressed=True), user_message=ask, stored_at=1)
    assert _row_size(row) <= RESULT_ROW_CAP
    assert 'data:image' not in json.dumps(row)
    result = load_result(json.dumps(row))['result']
    history = APIServerAdapter._build_response_conversation_history([], ask, result, answer)
    assert any(m['role'] == 'user' and m['content'] == ask for m in history)
    if handoff:
        assert any('HANDOFF' in str(m['content']) for m in history)
    closing = history[-1].copy()
    assert closing['content'] == ''
    substitute_api_content(closing)
    assert closing['content'] == answer

def _base_load_result(text):
    """The reader every retained release carries: it decodes only ``reply_ref``."""
    result = json.loads(text)
    envelope = result.get('_stored') if isinstance(result, dict) else None
    if not isinstance(envelope, dict):
        return result
    value, ref = result.get('result'), envelope.get('reply_ref')
    if envelope.keys() != {'v', 'reply_ref'}:
        return result
    messages = value['messages']
    messages[ref] = {k: value['final_response'] if k == 'content' else v for k, v in messages[ref].items()}
    del result['_stored']
    return result


def _media_tagged(model):
    reply = model + '\nMEDIA:/tmp/chart.png'
    return reply, {'result': {'final_response': reply, 'delivery_text': reply, '_model_final_response': model,
                              'messages': [{'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': model}],
                              '_messages_are_turn_suffix': True}, 'usage': {}}


@pytest.mark.parametrize('shape', ['cron', 'promoted', 'media'])
def test_the_default_writer_stays_readable_by_a_release_rolled_back_by_pointer(shape):
    answer = 'answer\r\n' * 4000
    if shape == 'cron':
        row = _result([{'role': 'assistant', 'content': answer}], final_response=answer,
                      cron_result=[True, 'doc\n' + answer, answer, None])
    elif shape == 'promoted':
        row = _result([{'role': 'user', 'content': 'q'}, {'role': 'assistant', 'content': '', 'api_content': answer}],
                      final_response=answer, _messages_are_turn_suffix=True)
    else:
        _, row = _media_tagged(answer)
    expected = load_result(json.dumps(stored_result(row, user_message='q', stored_at=1)))
    stored = stored_result(row, user_message='q', stored_at=1)
    assert set(stored.get('_stored', {'v': 1})) <= {'v', 'reply_ref'}
    assert _base_load_result(json.dumps(stored)) == expected
    if shape == 'cron':
        assert expected['result']['cron_result'] == row['result']['cron_result']


@pytest.mark.parametrize('step2', [False, True])
def test_a_media_tagged_reply_keeps_the_model_text_and_closing_row_whole(step2, monkeypatch):
    import hermes_state_terminal
    monkeypatch.setattr(hermes_state_terminal, 'REFERENCE_WRITES', step2)
    from hermes_cli.goal_turn_outcome import model_final_response
    model = 'm' * 140_000
    reply, row = _media_tagged(model)
    value = stored_result(row, user_message='q', stored_at=1)
    decoded = load_result(json.dumps(value))['result']
    assert decoded['final_response'] == reply
    assert model_final_response(decoded) == model
    assert decoded['messages'][-1] == {'role': 'assistant', 'content': model}
    assert 'delivery_text' not in decoded
    if step2:
        assert json.dumps(value).count('m' * 1000) == 140
        assert _row_size(value) <= RESULT_ROW_CAP


def test_a_media_tagged_reply_survives_the_last_resort(references):
    model = 'm' * 120_000
    reply, row = _media_tagged(model)
    row['result']['messages'] = _tool_messages(20, 100_000)[:-1] + [
        {'role': 'assistant', 'content': model, 'reasoning': 'r' * 50_000}]
    value = stored_result(row, user_message='q', stored_at=1)
    assert _row_size(value) <= RESULT_ROW_CAP
    decoded = load_result(json.dumps(value))['result']
    assert decoded['final_response'] == reply
    assert decoded['messages'][-1]['content'] == model
    assert set(decoded['messages'][-1]) <= {'role', 'content', 'reasoning'}


def test_retiring_a_legacy_unstamped_cron_row_keeps_the_legacy_encoding(tmp_path, references):
    from hermes_state_mutation_retirement import _compact_result
    answer = 'answer ' * 2000
    legacy = {'result': {'final_response': answer, 'cron_result': [True, 'doc\n' + answer, answer, None],
                         'messages': [{'role': 'assistant', 'content': 'tool chatter'}]}, 'usage': {}}
    with SessionDB(tmp_path / 'state.db') as db:
        db._execute_write(lambda conn: conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                                                    (RESULT_PREFIX + 'old', json.dumps(legacy))))
        db._execute_write(lambda conn: _compact_result(conn, 'old'))
        raw = _raw(db, 'old')
    assert '_stored' not in raw
    assert raw['result']['messages'] == []
    assert raw['result']['cron_result'] == legacy['result']['cron_result']
    assert _base_load_result(json.dumps(raw)) == raw


@pytest.mark.parametrize('handoff', [False, True])
@pytest.mark.parametrize('image_only', [False, True])
def test_the_admitted_image_anchor_matches_the_decorated_execution_input(handoff, image_only, monkeypatch, tmp_path):
    # prepare_api_execution runs restore_api_images: hints are appended to the text part, and an
    # image-only request gains a question. The stored payload text is the undecorated original.
    import gateway.session_api_media as media
    from agent.context_compressor import _SUMMARY_END_MARKER
    from gateway.platforms.api_server import APIServerAdapter
    monkeypatch.setattr(media, 'get_image_cache_dir', lambda: tmp_path, raising=False)
    image = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'iVBORw0K' * 10_000}}
    admitted = [image] if image_only else [{'type': 'text', 'text': 'what is this'}, image]
    monkeypatch.setattr('gateway.session_ingress_media.restore_native_media',
                        lambda refs: ['/media/abc/img.png'])
    decorated = media.restore_api_images(admitted, [{'path': 'x', 'sha256': 'abc', 'size': 1}])
    assert decorated != admitted
    prefix = [{'type': 'text', 'text': 'HANDOFF\n\n' + _SUMMARY_END_MARKER + '\n\n'}] if handoff else []
    messages = [{'role': 'system', 'content': 's' * 30000} for _ in range(8)]
    messages += [{'role': 'user', 'content': prefix + decorated, '_compressed_summary': handoff},
                 {'role': 'assistant', 'content': REPLY}]
    row = stored_result(_result(messages, _compressed=True), user_message=admitted, stored_at=1)
    assert _row_size(row) <= RESULT_ROW_CAP
    assert 'data:image' not in json.dumps(row)
    result = load_result(json.dumps(row))['result']
    history = APIServerAdapter._build_response_conversation_history([], admitted, result, REPLY)
    assert any(m['role'] == 'user' and m['content'] == admitted for m in history)
    if handoff:
        assert any('HANDOFF' in str(m['content']) for m in history)


def _image(size):
    return {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'iVBORw0K' * (size // 8)}}


def test_a_sub_cap_live_image_row_keeps_its_admitted_anchor_under_row_pressure():
    from gateway.platforms.api_server import APIServerAdapter
    admitted = [{'type': 'text', 'text': 'what is this'}, _image(24_000)]
    decorated = [{'type': 'text', 'text': 'what is this\n[attached: img.png]'}, admitted[1]]
    answer = 'a reply ' * 25_000
    messages = [{'role': 'system', 'content': 's' * 30_000} for _ in range(8)]
    messages += [{'role': 'user', 'content': decorated}, {'role': 'assistant', 'content': answer}]
    row = stored_result(_result(messages, final_response=answer, _compressed=True), user_message=admitted, stored_at=1)
    assert _row_size(row) <= RESULT_ROW_CAP
    result = load_result(json.dumps(row))['result']
    history = APIServerAdapter._build_response_conversation_history([], admitted, result, answer)
    assert any(m['role'] == 'user' and m['content'] == admitted for m in history)


def test_the_media_anchor_replaces_the_current_row_not_an_identical_historical_one():
    image = _image(40_000)
    admitted = [{'type': 'text', 'text': 'what is this'}, image]
    decorated = [{'type': 'text', 'text': 'what is this\n[attached: img.png]'}, image]
    messages = [{'role': 'user', 'content': admitted}, {'role': 'assistant', 'content': 'earlier answer'},
                {'role': 'user', 'content': decorated}, {'role': 'assistant', 'content': REPLY}]
    row = stored_result(_result(messages, _compressed=True, current_turn_user_idx=2),
                        user_message=admitted, stored_at=1)
    stored = load_result(json.dumps(row))['result']['messages']
    anchors = [i for i, m in enumerate(stored) if m.get('_admitted_input')]
    assert anchors == [2]
    assert not stored[0].get('_admitted_input')


def test_a_stale_current_turn_index_is_not_stored_after_rows_are_split():
    from agent.context_compressor import _SUMMARY_END_MARKER
    admitted = [_image(40_000)]
    prefix = [{'type': 'text', 'text': 'HANDOFF\n\n' + _SUMMARY_END_MARKER + '\n\n'}]
    messages = [{'role': 'user', 'content': prefix + admitted, '_compressed_summary': True},
                {'role': 'assistant', 'content': REPLY}]
    row = stored_result(_result(messages, _compressed=True, current_turn_user_idx=0), user_message=admitted, stored_at=1)
    result = load_result(json.dumps(row))['result']
    assert len(result['messages']) == 3
    assert 'current_turn_user_idx' not in result


def _identity(items):
    return [(i['type'], i.get('call_id'), i.get('name')) for i in items]


@pytest.mark.parametrize('pressure', [False, True])
def test_capping_keeps_this_turns_output_item_identities(pressure):
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.platforms.api_server_turn_boundary import response_turn_start_index
    big_args = json.dumps({'content': 'x' * 40_000})
    messages = [{'role': 'user', 'content': 'q'},
                {'role': 'assistant', 'content': '', 'reasoning': 'think ' * 8_000, 'tool_calls': [
                    {'id': 'a', 'type': 'function', 'function': {'name': 'write_file', 'arguments': big_args}}]},
                {'role': 'tool', 'tool_call_id': 'a', 'content': 'ok'},
                {'role': 'assistant', 'content': '', 'reasoning': 'more', 'tool_calls': [
                    {'id': 'b', 'type': 'function', 'function': {'name': 'read_file', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': 'b', 'content': 'y' * (100_000 if pressure else 10)}]
    if pressure:
        for n in range(40):
            messages += [{'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': f'c{n}', 'type': 'function', 'function': {'name': 'grep', 'arguments': '{}'}}]},
                {'role': 'tool', 'tool_call_id': f'c{n}', 'content': 'z' * 60_000}]
    messages.append({'role': 'assistant', 'content': REPLY})
    original = _result(messages)['result']
    expected = _identity(APIServerAdapter._extract_output_items(
        original, response_turn_start_index([], 'q', original), response_id='resp_x'))
    row = stored_result(_result(messages), user_message='q', stored_at=1)
    assert _row_size(row) <= RESULT_ROW_CAP
    result = load_result(json.dumps(row))['result']
    items = APIServerAdapter._extract_output_items(
        result, response_turn_start_index([], 'q', result), response_id='resp_x')
    assert _identity(items) == expected
    full = APIServerAdapter._extract_output_items(
        original, response_turn_start_index([], 'q', original), response_id='resp_x')
    assert [i['id'] for i in items] == [i['id'] for i in full]
    _assert_every_tool_has_its_call(result['messages'])
