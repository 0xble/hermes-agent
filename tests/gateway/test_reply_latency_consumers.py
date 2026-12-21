"""Check local delivery reports and the gateway JSONL evidence they consume."""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import reply_latency as latency
from gateway.reply_latency_report import read_records
from tests.gateway.test_reply_latency_logs import Adapter, event, records


def sink_rows(home=None):
    home = Path(home or os.environ['HERMES_HOME'])
    return [json.loads(line) for path in sorted((home / 'logs/reply-latency').glob('*.jsonl'))
            for line in path.read_text().splitlines()]


@pytest.mark.asyncio
async def test_progress_is_visible_before_a_confirmed_text_reply(caplog):
    caplog.set_level('INFO', logger='gateway.reply_latency')
    adapter = Adapter()
    incoming = event(adapter, 'inbound')
    latency.record_admitted(incoming)
    latency.bind_agent_start(incoming)
    receipt = latency.current_receipt()
    latency.record_first_reply(receipt, 'Working', kind='progress_send')
    assert [r['event'] for r in records(caplog)] == ['received', 'agent_start']
    await adapter.send_final_ledgered(incoming, 'route', 'Answer', {}, reply_to=None)
    parsed = records(caplog)
    assert [r['event'] for r in parsed] == ['received', 'agent_start', 'first_reply']
    assert all(r['message_id'] == 'inbound' for r in parsed)
    row, = read_records()
    assert row['first_visible_kind'] == 'progress_send'
    assert row['first_visible'] <= row['final_delivery'] == parsed[-1]['timestamp']
    assert {'admitted', 'first_visible', 'final_delivery'} <= {r['event'] for r in sink_rows()}
    assert [r['delivery_kind'] for r in sink_rows() if r['event'] == 'first_reply'] == ['text_send']


@pytest.mark.asyncio
async def test_report_keeps_the_original_receipt_and_evidence_covers_the_window(monkeypatch):
    clock = [1800000000.0]
    monkeypatch.setattr(latency, 'time', SimpleNamespace(time=lambda: clock[0]))
    adapter = Adapter()
    incoming = event(adapter, 'inbound')
    latency.record_admitted(incoming)
    latency.bind_agent_start(incoming)
    clock[0] += 2
    latency.record_first_reply(latency.current_receipt(), 'Working', kind='progress_send')
    clock[0] += 3
    await adapter.send_final_ledgered(incoming, 'route', 'Answer', {}, reply_to=None)
    # Rehydrating the same logical input must not change its cohort.
    clock[0] += 1
    latency.record_received(event(adapter, 'inbound'))
    rows = sink_rows()
    required = {'schema', 'process_id', 'profile', 'sequence', 'observed_at', 'started_at'}
    assert all(required <= row.keys() for row in rows)
    assert len({r['process_id'] for r in rows}) == 1
    assert [r['sequence'] for r in rows] == list(range(1, len(rows) + 1))
    assert len([r for r in rows if r['event'] == 'instrumentation_start']) == 1
    assert all(r['inbound_identity'] == ['default', 'telegram', 'chat', None, 'inbound']
               for r in rows if r['event'] == 'received')
    # An idle checkpoint extends coverage without inventing a reply.
    clock[0] += 60
    latency.record_coverage()
    checkpoints = [r for r in sink_rows() if r['event'] == 'coverage']
    assert checkpoints[-1]['timestamp'] == clock[0]
    assert [r['coverage_start'] for r in checkpoints] == [1800000000.0] + [
        r['timestamp'] for r in checkpoints[:-1]]
    cohort, = read_records()
    assert cohort['received'] == cohort['admitted'] == cohort['agent_start'] == 1800000000.0
    assert cohort['first_visible'] == 1800000002.0
    assert cohort['final_delivery'] == 1800000005.0
    assert [r['timestamp'] for r in sink_rows() if r['event'] == 'first_reply'] == [1800000005.0]


def test_idless_receipts_are_unique_and_pair_each_reply():
    from gateway.session_envelope import snapshot_native, restore_native

    adapter = Adapter()
    codec = SimpleNamespace(
        config=SimpleNamespace(multiplex_profiles=False),
        session_store=SimpleNamespace(_generate_session_key=lambda source: 'route'),
        _adapter_for_source=lambda source: adapter, _adapter_flag=lambda *args: False,
        _adapter_profile_for_source=lambda source: None,
        _is_user_authorized_for_source=lambda source, **kwargs: True,
        _delivery_adapter_for=lambda source: adapter,
    )
    replies = {}
    for _ in range(2):
        incoming = event(adapter, None)
        original = latency.record_received(incoming)
        restored = restore_native(snapshot_native(codec, incoming), codec)
        receipt = latency.record_received(restored)
        assert receipt.identity['receipt_id'] == original.identity['receipt_id']
        latency.record_final_reply(receipt, 'Answer', SimpleNamespace(success=True))
    for row in sink_rows():
        if row['event'] in {'received', 'first_reply'}:
            replies.setdefault(row['receipt_id'], []).append(row['event'])
    assert len(replies) == 2
    assert all(events[0] == 'received' and events.count('first_reply') == 1 for events in replies.values())


def test_process_sequence_spans_profiles_without_merging_their_inputs():
    for profile in ('default', 'secondary'):
        incoming = event(Adapter(), 'same-message')
        incoming.source.profile = profile
        latency.record_received(incoming)
    rows = sink_rows()
    assert len({r['process_id'] for r in rows}) == 1
    assert [r['sequence'] for r in rows] == list(range(1, len(rows) + 1))
    assert {row['profile'] for row in read_records()} == {'default', 'secondary'}


def test_deleted_sink_directory_is_recreated():
    incoming = event(Adapter(), 'inbound')
    receipt = latency.record_received(incoming)
    for path in receipt.log_dir.iterdir():
        path.unlink()
    receipt.log_dir.rmdir()
    latency.bind_agent_start(incoming)
    assert any(row['event'] == 'agent_start' for row in sink_rows())


@pytest.mark.asyncio
async def test_failed_native_finalize_rolls_back_without_final_observation():
    from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
    from tests.gateway.test_stream_consumer_wecom_native import _make_native_streaming_adapter

    latency.bind_agent_start(event(Adapter(), 'inbound'))
    adapter = _make_native_streaming_adapter(finalize_succeeds=False)
    stream = GatewayStreamConsumer(adapter, 'chat', StreamConsumerConfig(cursor=''))
    stream._accumulated = 'Answer'
    assert await stream._native_push('Answer', finalize=False, is_turn_final=False)
    assert await stream._native_push('Answer', finalize=True, is_turn_final=True) is None
    assert not stream._final_content_delivered
    assert not [r for r in sink_rows() if r['event'] == 'final_delivery']


def test_report_skips_bad_utf8_and_unreadable_files_with_counts(tmp_path, caplog, monkeypatch):
    row = dict(platform='telegram', chat_id='c', thread_id=None, message_id='m',
               event='received', timestamp=100)
    good = json.dumps(row).encode() + b'\n'
    tail = json.dumps(dict(row, message_id='tail')).encode() + b'\n'
    (tmp_path / '2026-11-07.jsonl').write_bytes(good + b'\xff\n' + tail + b'{partial\n')
    unreadable = tmp_path / '2026-11-08.jsonl'
    unreadable.mkdir()
    assert {r['message_id'] for r in read_records(tmp_path)} == {'m', 'tail'}
    assert '2 invalid lines' in caplog.text
    assert '1 unreadable files' in caplog.text


@pytest.mark.asyncio
async def test_worker_status_mixin_scopes_confirmed_progress(monkeypatch):
    from gateway.run_turn_progress import GatewayTurnProgressMixin
    from gateway.run_turn_runner import TurnRunner
    from gateway.turn_context import TurnContext

    adapter = Adapter()
    latency.bind_agent_start(event(adapter, 'inbound'))
    receipt = latency.current_receipt()
    ctx = TurnContext(source=event(adapter, 'source').source, _status_adapter_pinned=adapter,
                      _status_chat_id='chat', _status_thread_metadata={},
                      _run_still_current=lambda: True, _cleanup_progress=False)
    runner = TurnRunner(SimpleNamespace(_delivery_adapter_for=lambda source: adapter), ctx)
    scheduled = []
    monkeypatch.setattr(runner, '_schedule', lambda coro, *args: scheduled.append(coro))
    seen = []
    original = adapter.send

    async def send(chat_id, content, **kwargs):
        seen.append(latency.current_receipt())
        return latency.transport_confirmed(content, await original(chat_id, content, **kwargs),
                                           chat_id=chat_id)

    monkeypatch.setattr(adapter, 'send', send)
    await asyncio.to_thread(GatewayTurnProgressMixin._status_callback_sync, runner, 'lifecycle', 'Working')
    latency.restore_receipt(None)
    for coro in scheduled:
        await coro
    assert seen == [receipt]
    assert [r['delivery_kind'] for r in sink_rows() if r['event'] == 'first_visible'] == ['progress_send']


@pytest.mark.parametrize('scope', ['context', 'process'])
def test_receipt_sink_uses_isolated_home_even_inside_foreign_profile_scope(tmp_path, scope):
    from hermes_constants import (pin_process_hermes_home, reset_hermes_home_override,
                                  set_hermes_home_override)

    isolated = Path(os.environ['HERMES_HOME'])
    foreign = tmp_path / 'foreign-profile'
    token = set_hermes_home_override(str(foreign))
    if scope == 'process':
        pin_process_hermes_home(foreign)
    try:
        receipt = latency.record_received(event(Adapter(), 'inbound'))
    finally:
        reset_hermes_home_override(token)
        if scope == 'process':
            pin_process_hermes_home(None)
    assert receipt.log_dir == isolated / 'logs/reply-latency'
    assert not foreign.exists()
    assert any(r['event'] == 'received' for r in sink_rows(isolated))


@pytest.mark.asyncio
async def test_intentional_human_silence_is_recorded_without_a_reply(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock
    from tests.gateway.test_gateway_silence_tokens import _event, _runner

    runner = _runner(monkeypatch, tmp_path)
    incoming = _event(reply_expected=False)
    receipt = latency.record_received(incoming)
    runner._run_agent = AsyncMock(return_value={
        'final_response': '[SILENT]', 'messages': [], 'tools': [], 'history_offset': 0,
        'last_prompt_tokens': 0, 'api_calls': 1, 'failed': False,
    })
    assert await runner._handle_message_with_agent(incoming, incoming.source, 'route', 1) == ''
    rows = [r for r in sink_rows() if r['event'] == 'no_reply']
    assert len(rows) == 1
    assert rows[0]['message_id'] == receipt.identity['message_id']
    assert rows[0]['receipt_id'] == receipt.identity['receipt_id']
    assert not any(r['event'] in {'first_reply', 'final_delivery'} for r in sink_rows())
    cohort, = read_records()
    assert cohort['message_id'] == receipt.identity['message_id'] and 'final_delivery' not in cohort
