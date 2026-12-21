"""A queued session-relay note yields to a person's input queued behind it.

Replays the admission envelopes of a topic where two relay notes queued ahead of a photo
ran first and held the person's turn for 11 minutes: the relay's background wait ended, but its
own model work did not. Other plugin turns keep their FIFO place.
"""
import asyncio
import json
from types import SimpleNamespace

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


@pytest.fixture
def _no_retry_clock(monkeypatch):
    monkeypatch.setattr(retry, 'retry_state', lambda store, admission_id: {})
    monkeypatch.setattr(retry, 'authority_persistence', lambda authority: None)
    return SimpleNamespace(sessions={})


@pytest.mark.asyncio
async def test_queued_relay_notes_yield_to_the_person_behind_them(_no_retry_clock):
    relay_a = _plugin_row('relay-a', 'session-relay', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
    relay_b = _plugin_row('relay-b', 'session-relay', 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')
    photo = _person_row('photo', 'm-photo', media=['image/jpg'])
    row, passing, _ = await retry.claimable_head(_no_retry_clock, [relay_a, relay_b, photo])
    assert row is photo
    assert passing == ('relay-a', 'relay-b')
    # The relay notes run, in order, once the person's input is gone.
    row, passing, _ = await retry.claimable_head(_no_retry_clock, [relay_a, relay_b])
    assert row is relay_a and passing == ()


@pytest.mark.asyncio
async def test_people_keep_their_own_order_ahead_of_a_relay(_no_retry_clock):
    relay = _plugin_row('1', 'session-relay', 'a')
    photo = _person_row('2', 'm1', media=['image/jpg'])
    text = _person_row('3', 'm2')
    row, passing, _ = await retry.claimable_head(_no_retry_clock, [relay, photo, text])
    assert row is photo and passing == ('1',)


@pytest.mark.asyncio
async def test_unproven_input_does_not_pass_a_relay(_no_retry_clock):
    relay = _plugin_row('1', 'session-relay', 'a')
    unknown = _person_row('2', 'm1')
    del unknown['payload']['native_text_v1']['attended_activity']
    person = _person_row('3', 'm2')
    assert await retry.claimable_head(_no_retry_clock, [relay, unknown, person]) == (relay, (), None)
    identity = '["completion","job",123]'
    note = {'admission_id': '4', 'status': 'queued', 'principal_id': 'automation:local',
            'request_id': identity, 'payload': {'local_automation_v1': {'identity': identity}}}
    assert await retry.claimable_head(_no_retry_clock, [relay, note, person]) == (relay, (), None)


@pytest.mark.asyncio
async def test_deferred_relay_still_allows_desktop_submission(_no_retry_clock, monkeypatch):
    relay = _plugin_row('1', 'session-relay', 'a')
    local = {'admission_id': '2', 'principal_id': 'desktop', 'request_id': 'submit',
             'status': 'queued', 'payload': {'text': 'help'}}
    assert await retry.claimable_head(_no_retry_clock, [relay, local]) == (relay, (), None)
    monkeypatch.setattr(retry, 'retry_state', lambda store, admission_id: {'due_at': float('inf')})
    assert await retry.claimable_head(_no_retry_clock, [relay, local]) == (local, ('1',), float('inf'))


@pytest.mark.asyncio
async def test_other_plugin_turns_keep_their_fifo_place(_no_retry_clock):
    other = _plugin_row('1', 'desk', 'a')
    person = _person_row('2', 'm1')
    row, passing, _ = await retry.claimable_head(_no_retry_clock, [other, person])
    assert row is other and passing == ()
    # A relay behind a non-yielding plugin turn never lets a person jump that turn.
    relay = _plugin_row('3', 'session-relay', 'b')
    row, passing, _ = await retry.claimable_head(_no_retry_clock, [relay, other, person])
    assert row is relay and passing == ()


@pytest.mark.asyncio
@pytest.mark.parametrize('deferred_until', [0, 5, 'cancel_head', 'expiry_at_write', 'expiry_at_denial', 'conflicts'])
async def test_relay_gets_a_turn_even_under_continuous_native_input(tmp_path, monkeypatch, deferred_until):
    from gateway.reply_latency import stamp_received
    from gateway.session_contract import SessionRef
    from gateway.platforms.event import MessageEvent
    from gateway.session_ingress_context import native_callback
    from gateway.session_results import execution_result
    from tests.gateway.test_automation_notification_category import _SOURCE, _native_owner

    runner, authority, adapter, source, metadata = await _native_owner(tmp_path, monkeypatch, 'seed')
    ref = SessionRef(authority.profile_id, metadata['gateway_session_id'])
    seen = []

    async def execute(event):
        seen.append(event.text)
        result = execution_result.get()
        assert result is not None
        result['result'] = {'final_response': '', 'messages': [], 'api_calls': 1}

    monkeypatch.setattr(runner, '_handle_message', execute)
    try:
        await authority._drain(ref)
        seen.clear()
        cancelled = []
        if deferred_until == 'cancel_head':
            cancelled.append('cancelled')
            assert await runner._admit_plugin_injection(
                adapter, source, session_key=metadata['gateway_session_key'], session_id=ref.session_id,
                content='cancelled', plugin_id='session-relay')
            admissions = authority.persistence.admissions
            claim = admissions.claim

            def cancel_first(**kwargs):
                monkeypatch.setattr(admissions, 'claim', claim)
                admissions.cancel(epoch=authority.epoch, admission_id=kwargs['passing'][0])
                return claim(**kwargs)

            monkeypatch.setattr(admissions, 'claim', cancel_first)
            deferred_until = 0
        if deferred_until in ('expiry_at_write', 'expiry_at_denial'):
            from types import SimpleNamespace

            now = 1
            monkeypatch.setattr(retry, 'time', SimpleNamespace(time=lambda: now))
            monkeypatch.setattr(retry, 'retry_state', lambda store, admission_id: {'due_at': 2})
            admissions = authority.persistence.admissions
            claim = admissions.claim

            def expire(**kwargs):
                nonlocal now
                if len(seen) == 4:
                    now = 2
                return claim(**kwargs)

            if deferred_until == 'expiry_at_write':
                monkeypatch.setattr(admissions, 'claim', expire)
            else:
                from gateway import session_envelope
                from persistence.core.errors import AuthorityRefusal
                check = session_envelope.check_native_route

                async def deny_once(owner, payload, *args):
                    nonlocal now
                    if payload['text'] == '4' and now == 1:
                        now = 2
                        raise AuthorityRefusal('permission_denied')
                    return await check(owner, payload, *args)

                monkeypatch.setattr(session_envelope, 'check_native_route', deny_once)
        elif isinstance(deferred_until, int) and deferred_until:
            monkeypatch.setattr(retry, 'retry_state', lambda store, admission_id: {
                'due_at': float('inf') if len(seen) < deferred_until else 0})
        assert await runner._admit_plugin_injection(
            adapter, source, session_key=metadata['gateway_session_key'], session_id=ref.session_id,
            content='relay', plugin_id='session-relay')

        async def person(i):
            event = MessageEvent(text=str(i), source=adapter.build_source(**_SOURCE, message_id=str(i)),
                                 message_id=str(i))
            assert stamp_received(event) is not None
            with native_callback(runner, event, tmp_path):
                await authority.admit_native(event)
        if deferred_until == 'conflicts':
            await person(0)
            conflicts = _cancel_conflicting_people(monkeypatch, authority, ref, person)
            expected = ['relay']
            cancelled.extend(['0', '1'])
        else:
            for i in range(6):
                await person(i)
            expected = list('012345')
            expected.insert(5 if deferred_until == 5 else 4, 'relay')
        await authority._drain(ref)
        if deferred_until == 'conflicts':
            assert conflicts == ['0', '1']
        assert seen == expected
        _outcomes(authority, ref, ['human', *expected], cancelled)
    finally:
        runner.session_store.close_all_db_handles()


def _outcomes(authority, ref, completed, cancelled=(), queued=()):
    rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
    expected = [(text, 'terminal', 'completed') for text in completed]
    expected.extend((text, 'terminal', 'cancelled') for text in cancelled)
    expected.extend((text, 'queued', None) for text in queued)
    assert sorted((row.payload['text'], row.status, row.outcome) for row in rows) == sorted(expected)


def _cancel_conflicting_people(monkeypatch, authority, ref, person):
    from gateway import session_envelope
    from persistence.core.errors import AuthorityRefusal

    check = session_envelope.check_native_route
    loop = asyncio.get_running_loop()
    conflicts = []

    def queue_second_after_snapshot(store, admission_id):
        monkeypatch.setattr(retry, 'retry_state', original)
        asyncio.run_coroutine_threadsafe(person(1), loop).result(timeout=5)
        return original(store, admission_id)

    original = retry.retry_state

    async def conflict(runner, payload, *args):
        if payload['text'] not in ('0', '1'):
            return await check(runner, payload, *args)
        row = next(item for item in authority._pending_rows(ref) if item['payload']['text'] == payload['text'])
        authority.persistence.admissions.cancel(epoch=authority.epoch, admission_id=row['admission_id'])
        conflicts.append(payload['text'])
        if len(conflicts) == 1:
            # Discard the stale verdict, then admit another person during relay selection.
            monkeypatch.setattr(retry, 'retry_state', queue_second_after_snapshot)
        raise AuthorityRefusal('admission_conflict')

    monkeypatch.setattr(session_envelope, 'check_native_route', conflict)
    return conflicts


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', ['none', 'before_photo', 'during_claim', 'late_photo', 'at_write', 'cancel_held',
                                  'cancel_denied', 'snapshot_denied', 'still_denied', 'deny_relay', 'repeat_conflict'])
async def test_telegram_photo_preserves_media_and_stop_order(tmp_path, monkeypatch, stop):
    from pathlib import Path

    from gateway import session_envelope, session_queue_hold
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.reply_latency import record_received
    from gateway.session_ingress_context import native_callback, register_transport_home
    from gateway.session_results import execution_result
    from plugins.platforms.telegram.adapter import TelegramAdapter
    from tests.gateway.test_automation_notification_category import _authority

    from gateway.session_authority import SessionAuthority

    schedule = SessionAuthority._schedule
    runner, authority = await _authority(tmp_path, monkeypatch)
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', '42,43')
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token='fixture', typing_indicator=False))
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._wire_adapter_handlers(adapter)
    register_transport_home(runner, None, tmp_path)
    source = adapter.build_source(chat_id='-10042', chat_type='group', user_id='42', thread_id='77')
    sender = adapter.build_source(chat_id='-10042', chat_type='group', user_id='43', thread_id='77')
    route = runner.session_store._generate_session_key(source)
    image = tmp_path / 'photo.png'
    data = b'\x89PNG\r\n\x1a\nphoto'
    image.write_bytes(data)
    seen, photos, generations = [], [], []
    conflicts, frames = [], []
    from unittest.mock import AsyncMock
    interrupt = AsyncMock(wraps=authority.interrupt)
    monkeypatch.setattr(authority, 'interrupt', interrupt)
    check = session_envelope.check_native_route
    relay_waiter = asyncio.get_running_loop().create_future()

    async def deny_photo(owner, payload, *args):
        from persistence.core.errors import AuthorityRefusal

        if payload['text'] != 'look':
            return await check(owner, payload, *args)
        if stop == 'repeat_conflict':
            conflicts.append(authority.sessions[ref.session_id].passed_head)
            raise AuthorityRefusal('admission_conflict')
        if stop == 'snapshot_denied':
            admissions = authority.persistence.admissions
            get = admissions.get
            loop = asyncio.get_running_loop()

            def cancel_after_read(**kwargs):
                row = get(**kwargs)
                monkeypatch.setattr(admissions, 'get', get)
                asyncio.run_coroutine_threadsafe(
                    authority._commit_cancel(ref, row.admission_id), loop).result(timeout=5)
                return row

            monkeypatch.setattr(admissions, 'get', cancel_after_read)
        if stop == 'cancel_denied':
            admissions = authority.persistence.admissions
            photo_row = next(r for r in admissions.list(session_id=ref.session_id) if r.payload['text'] == 'look')
            await authority._commit_cancel(ref, photo_row.admission_id)
        raise AuthorityRefusal('permission_denied')

    async def admit(event):
        with native_callback(runner, event, tmp_path):
            assert record_received(event) is not None
            return await authority.admit_native(event)

    async def execute(event):
        seen.append(event.text)
        if event.text == 'seed':
            for content in ('first', 'second'):
                assert await runner._admit_plugin_injection(
                    adapter, source, session_key=route, session_id=ref.session_id,
                    content=content, plugin_id='session-relay')
            generation = authority._handle(ref).execution_generation
            if stop in ('before_photo', 'cancel_held'):
                assert session_queue_hold.hold(authority, ref, generation)
            async def photo():
                await admit(MessageEvent(text='look', source=sender, message_id='2', message_type=MessageType.PHOTO,
                                         media_urls=[str(image)], media_types=['image/png']))
                image.unlink()
                generations.append((generation, authority._handle(ref).execution_generation))

            if stop == 'deny_relay':
                async def deny_relay(owner, payload, *args):
                    from persistence.core.errors import AuthorityRefusal
                    if payload['text'] == 'first' and not generations:
                        await photo()
                        row = next(r for r in authority._pending_rows(ref) if r['payload']['text'] == 'look')
                        authority.waiters[row['admission_id']] = relay_waiter
                        raise AuthorityRefusal('permission_denied')
                    return await check(owner, payload, *args)

                monkeypatch.setattr(session_envelope, 'check_native_route', deny_relay)
            elif stop not in ('late_photo', 'at_write'):
                await photo()
            if stop == 'repeat_conflict':
                authority.sessions[ref.session_id].event_stream.observers.add(frames.append)
                monkeypatch.setattr(session_envelope, 'check_native_route', deny_photo)
            if stop in ('cancel_denied', 'snapshot_denied', 'still_denied'):
                first = next(r for r in authority._pending_rows(ref) if r['payload']['text'] == 'first')
                authority.waiters[first['admission_id']] = relay_waiter
                monkeypatch.setattr(session_envelope, 'check_native_route', deny_photo)
            if stop == 'at_write':
                loop = asyncio.get_running_loop()
                admissions = authority.persistence.admissions
                claim = admissions.claim

                def admit_before_write(**kwargs):
                    monkeypatch.setattr(admissions, 'claim', claim)
                    asyncio.run_coroutine_threadsafe(photo(), loop).result(timeout=5)
                    return claim(**kwargs)

                monkeypatch.setattr(admissions, 'claim', admit_before_write)
            if stop == 'cancel_held':
                ready = retry.retry_deadline
                authority.sessions[ref.session_id].task = asyncio.current_task()
                monkeypatch.setattr(authority, '_schedule', schedule.__get__(authority))

                async def cancel_held(owner, row):
                    monkeypatch.setattr(retry, 'retry_deadline', ready)
                    for item in authority._pending_rows(ref):
                        if item['request_id'] in authority.sessions[ref.session_id].held_requests:
                            await authority._commit_cancel(ref, item['admission_id'])
                    return await ready(owner, row)

                monkeypatch.setattr(retry, 'retry_deadline', cancel_held)
            if stop in ('during_claim', 'late_photo'):
                original = authority._classic_turn_holds

                async def race(key):
                    monkeypatch.setattr(authority, '_classic_turn_holds', original)
                    if stop == 'late_photo':
                        # Restore the real scheduling hook with this manual drain as the active task.
                        authority.sessions[ref.session_id].task = asyncio.current_task()
                        monkeypatch.setattr(authority, '_schedule', schedule.__get__(authority))
                        await photo()
                    else:
                        assert session_queue_hold.hold(authority, ref, generation)
                    return False

                monkeypatch.setattr(authority, '_classic_turn_holds', race)
        if event.message_type == MessageType.PHOTO:
            photos.append((event.source.user_id, runner.session_store._generate_session_key(event.source),
                           event.media_types, Path(event.media_urls[0]).read_bytes()))
        result = execution_result.get()
        assert result is not None
        result['result'] = {'final_response': '', 'messages': [], 'api_calls': 1}

    monkeypatch.setattr(runner, '_handle_message', execute)
    try:
        ref = (await admit(MessageEvent(text='seed', source=source, message_id='1'))).ref
        await authority._drain(ref)
        interrupt.assert_not_called()
        assert len(generations) == 1
        if stop == 'none':
            assert generations[0][0] == generations[0][1]
        if stop == 'deny_relay':
            assert relay_waiter.exception() is None
        if stop == 'still_denied':
            from persistence.core.errors import AuthorityRefusal
            with pytest.raises(AuthorityRefusal, match='permission_denied'):
                relay_waiter.result()
            assert seen == ['seed']
            _outcomes(authority, ref, seen, queued=['first', 'second', 'look'])
            return
        if stop in ('cancel_denied', 'snapshot_denied', 'repeat_conflict'):
            if stop == 'repeat_conflict':
                assert conflicts == [('', 0), ('', 0)]
                rows = authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
                key = next(row.admission_id for row in rows if row.payload['text'] == 'look')
                assert len([f for f in frames if f['params']['type'] == 'message.complete'
                            and f['params']['admission_id'] == key]) == 1
            else:
                assert relay_waiter.exception() is None
            _outcomes(authority, ref, seen, ['look'])
            assert seen == ['seed', 'first', 'second']
            assert not photos
            return
        if stop in ('before_photo', 'during_claim'):
            assert seen == ['seed']
            assert authority.sessions[ref.session_id].passed_head == ('', 0)
            stops = authority.sessions[ref.session_id].hold_stops
            assert session_queue_hold.release(authority, ref, stops=stops)
            await authority._drain(ref)
        assert seen == (['seed', 'look'] if stop == 'cancel_held' else ['seed', 'look', 'first', 'second'])
        assert photos == [('43', route, ['image/png'], data)]
        _outcomes(authority, ref, seen, ['first', 'second'] if stop == 'cancel_held' else [])
    finally:
        runner.session_store.close_all_db_handles()