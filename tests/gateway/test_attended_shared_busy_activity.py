"""Receipt-time activity across the real adapter, shared busy burst and durable FIFO."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import ANY, Mock

import pytest
import pytest_asyncio

from gateway.platforms.event import MessageEvent
from gateway.session_ingress_burst import burst_gate, holds_busy_burst
from tests.gateway.test_busy_burst_serial_reader import _busy_owner, _rows, _signal


async def flush_busy_burst(adapter, key):
    if burst := getattr(adapter, '_shared_bursts', {}).get(key):
        await burst_gate(adapter, MessageEvent(text='/status', source=burst.head.source), key)


@pytest_asyncio.fixture
async def shared_busy(monkeypatch):
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda: {
        'model': {'default': 'ordinary', 'provider': 'openrouter', 'idle_revert_minutes': 30,
                  'attended': {'model': 'attended', 'provider': 'openrouter'}},
    })
    adapter, source = _signal(monkeypatch)
    owner = await _busy_owner(monkeypatch, adapter, source, busy_text_mode='queue',
                              busy_text_timing=(60, 60))
    runner = owner.runner
    # A clock scoped to receipt logging, not asyncio's timers or SQLite's clocks.
    clock = [1800000000.0]
    monkeypatch.setattr('gateway.reply_latency.time', SimpleNamespace(time=lambda: clock[0]))
    drained = []
    turn = runner._handle_message_with_agent

    async def observe(event, *args):
        drained.append(event)
        return await turn(event, *args)

    monkeypatch.setattr(runner, '_handle_message_with_agent', observe)
    assert runner.session_authority is not None
    assert owner.key in adapter._active_sessions
    env = SimpleNamespace(adapter=adapter, source=source, owner=owner, runner=runner,
                          clock=clock, drained=drained,
                          settled=False)
    yield env
    if not env.settled:
        await flush_busy_burst(adapter, owner.key)
        await owner.settle(1)
    pending = tuple(adapter._background_tasks)
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=10)


@pytest.mark.asyncio
async def test_active_shared_input_stamps_before_burst_commit(shared_busy):
    env = shared_busy
    event = MessageEvent(text='human follow-up', source=env.source, message_id='busy')
    assert env.adapter._shared_runtime_owns_input(event)
    await env.adapter.handle_message(event)
    assert event._attended_activity_received_at == env.clock[0]
    assert holds_busy_burst(env.adapter, env.owner.key)
    assert event._reply_latency_receipt_id


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [
    'internal', 'relay', 'goal_wakeup', 'process_notification', 'bot', 'bot_refused',
    'unauthorized', 'unauthorized_no_control',
])
async def test_nonhuman_or_refused_shared_input_never_logs_human_receipt(
        shared_busy, monkeypatch, caplog, kind):
    env = shared_busy
    source = replace(env.source)
    event = MessageEvent(text='follow-up', source=source, message_id=kind)
    if kind == 'internal':
        event.internal = True
    elif kind == 'relay':
        event.text = '[System: Relay]\nAutomated update'
    elif kind in {'goal_wakeup', 'process_notification'}:
        event.metadata = {'kind': kind}
    elif kind in {'bot', 'bot_refused'}:
        source.is_bot = True
        monkeypatch.setattr(env.runner, '_is_user_authorized_for_source', lambda source: True)
        monkeypatch.setattr(env.runner, '_admit_bot_message_for_source', lambda source, **kwargs: kind != 'bot_refused')
    elif kind.startswith('unauthorized'):
        source.user_id = 'unauthorized-user'
        source.user_name = 'Unauthorized'
        event.allow_gateway_control = kind != 'unauthorized_no_control'
    await env.adapter.handle_message(event)
    assert getattr(event, '_attended_activity_received_at', None) is None
    await flush_busy_burst(env.adapter, env.owner.key)
    if kind.startswith('unauthorized') or kind == 'bot_refused':
        assert not getattr(event, '_gateway_accepted', False)
        assert not any(row['status'] == 'queued' for row in _rows(env.owner.authority))
    if kind.startswith('unauthorized'):
        assert (
            'Dropping message from unauthorized user in active session: '
            f'user=unauthorized-user (Unauthorized), platform=signal, session={env.owner.key}'
        ) in caplog.text
        assert event.text not in caplog.text
    else:
        assert 'Dropping message from unauthorized user' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('user_id', [None, 'unauthorized-user'])
@pytest.mark.parametrize('allow_gateway_control', [False, True])
@pytest.mark.parametrize('busy_input_mode', ['interrupt', 'steer', 'queue'])
@pytest.mark.parametrize('draining', [False, True])
async def test_internal_busy_input_keeps_existing_admission_without_user_auth(
        shared_busy, caplog, user_id, allow_gateway_control, busy_input_mode, draining):
    env = shared_busy
    source = replace(env.source, user_id=user_id)
    assert not env.runner._is_user_authorized_for_source(source)
    assert env.runner._is_session_running(env.owner.key)
    assert env.runner._session_key_for_source(source) == env.owner.key
    # _busy_owner holds the real FIFO turn before model construction. Exercise the running-agent
    # branch a completion actually encounters, rather than the pre-model merge-only sentinel.
    env.runner._busy_input_mode = busy_input_mode
    assert env.runner._effective_busy_input_mode(source) == busy_input_mode
    env.runner._draining = draining
    agent = Mock()
    agent.get_activity_summary.return_value = {'idle_seconds': 0}
    env.runner._session_state(env.owner.key).turn.agent = agent
    event = MessageEvent(text='internal wake', source=source,
                         message_id='internal-wake', internal=True,
                         allow_gateway_control=allow_gateway_control)
    from gateway.wake import admit_internal_event

    if draining:
        # Already-admitted adapter arrivals spool during drain. New producer wakes do not.
        from gateway.wake import WakeNotAccepted
        with pytest.raises(WakeNotAccepted, match="draining"):
            await admit_internal_event(env.adapter, event)
        await env.adapter.handle_message(event)
    else:
        await admit_internal_event(env.adapter, event)
    assert event._gateway_accepted
    assert env.adapter._pending_messages[env.owner.key] is event
    assert not env.runner._overflow_queue(env.owner.key)
    assert env.runner._session_state(env.owner.key).turn.agent is agent
    agent.interrupt.assert_not_called()
    agent.steer.assert_not_called()
    agent.redirect.assert_not_called()
    assert bool(getattr(event, '_drain_deferred', False)) is draining
    assert getattr(event, '_attended_activity_received_at', None) is None
    assert 'Dropping message from unauthorized user' not in caplog.text
    # This is the existing internal adapter FIFO, not a forged external native admission.
    env.adapter._pending_messages.pop(env.owner.key)
    env.runner._draining = False


@pytest.mark.asyncio
async def test_each_merged_shared_receipt_survives_fifo_drain_without_restamping(shared_busy):
    env = shared_busy
    first = MessageEvent(text='first', source=env.source, message_id='first')
    second = MessageEvent(text='second', source=env.source, message_id='second')
    await env.adapter.handle_message(first)
    first_stamp = env.clock[0]
    env.clock[0] += 5
    await env.adapter.handle_message(second)
    second_stamp = env.clock[0]
    assert first._attended_activity_received_at == first_stamp
    assert second._attended_activity_received_at == second_stamp
    env.clock[0] += 3600
    await flush_busy_burst(env.adapter, env.owner.key)
    await env.owner.settle(2)
    env.settled = True
    assert len(env.drained) == 1
    replay = env.drained[0]
    assert replay.text == 'first\nsecond'
    assert replay._attended_activity_received_at == first_stamp
    assert replay.message_id == first.message_id


@pytest.mark.asyncio
async def test_unauthorized_followup_cannot_merge_into_authorized_head(shared_busy, monkeypatch):
    env = shared_busy
    head = MessageEvent(text='allowed', source=env.source, message_id='allowed')
    await env.adapter.handle_message(head)
    monkeypatch.setattr(env.runner, '_is_user_authorized_for_source', lambda source: False)
    refused = MessageEvent(text='refused', source=env.source, message_id='refused')
    await env.adapter.handle_message(refused)
    assert head.text == 'allowed'
    assert not refused._gateway_accepted
    assert getattr(refused, '_reply_latency_receipt_id', None) is None
    monkeypatch.setattr(env.runner, '_is_user_authorized_for_source', lambda source: True)


@pytest.mark.asyncio
async def test_busy_bot_budget_is_not_charged_again_at_fifo_commit(shared_busy, monkeypatch):
    env = shared_busy
    budget = Mock(return_value=True)
    monkeypatch.setattr(env.runner, '_admit_bot_message_for_source', budget)
    monkeypatch.setattr(env.runner, '_is_user_authorized_for_source', lambda source: True)
    event = MessageEvent(text='follow-up', source=replace(env.source, is_bot=True), message_id='budget')
    await env.adapter.handle_message(event)
    await flush_busy_burst(env.adapter, env.owner.key)
    budget.assert_called_once_with(event.source, charge=ANY)


@pytest.mark.asyncio
async def test_native_retry_retains_original_receipt_but_changed_content_still_conflicts(shared_busy):
    from gateway.session_ingress_media import ingress_fingerprint, reconcile_native_retry
    from gateway.session_authority import admission_row
    from persistence.core.errors import AuthorityRefusal

    env = shared_busy
    event = MessageEvent(text='repeatable', source=env.source, message_id='retry')
    await env.adapter.handle_message(event)
    await flush_busy_burst(env.adapter, env.owner.key)
    row = next(row for row in _rows(env.owner.authority) if row['request_id'] == 'retry')
    original = row['payload']
    retry = deepcopy(original)
    retry['native_text_v1']['attended_activity'] = {'received_at': env.clock[0] + 3600, 'marked': False}
    assert ingress_fingerprint(retry) == ingress_fingerprint(original)

    def admit(payload):
        store = env.owner.authority.persistence
        resolved = reconcile_native_retry(store, principal_id=row['principal_id'],
            session_id=row['target_session_id'], request_id=row['request_id'], payload=payload)
        record, _created = store.admissions.admit(epoch=env.owner.authority.epoch,
            principal_id=row['principal_id'], session_id=row['target_session_id'],
            request_id=row['request_id'], payload=resolved)
        return admission_row(record), resolved

    receipt, resolved = await asyncio.to_thread(admit, retry)
    assert receipt['admission_id'] == row['admission_id']
    assert resolved == retry  # reconciliation only owns media, not local receipt identity
    assert receipt['payload'] == original
    retry['text'] = 'changed'
    with pytest.raises(AuthorityRefusal, match='admission_conflict'):
        await asyncio.to_thread(admit, retry)


@pytest.mark.asyncio
@pytest.mark.parametrize('flush', ['timer', 'command'])
async def test_busy_receipt_loads_profile_secrets_off_the_receive_loop(shared_busy, monkeypatch, tmp_path, flush):
    import threading
    import gateway.run as gateway_run
    from tests.waiting import async_wait_until

    env = shared_busy
    # A routed identity: the admitting bot's transport profile differs from the runtime profile.
    transport = tmp_path / 'transport'
    transport.mkdir()
    (transport / '.env').write_text(f'SIGNAL_ALLOWED_USERS={env.source.user_id}\n')
    loads = []
    real_load = gateway_run._load_profile_secret_scope

    def load(profile_home):
        loads.append((str(profile_home), threading.get_ident()))
        return real_load(profile_home)

    monkeypatch.setattr(gateway_run, '_load_profile_secret_scope', load)
    monkeypatch.setattr(env.runner, '_authorization_home_for_source', lambda source: transport)
    if flush == 'timer':  # the burst's own timer commits it
        monkeypatch.setattr(env.adapter, '_busy_text_debounce_seconds', 0.01)
        monkeypatch.setattr(env.adapter, '_busy_text_hard_cap_seconds', 0.01)
    event = MessageEvent(text='scoped follow-up', source=env.source, message_id='scoped')
    await env.adapter.handle_message(event)
    if flush == 'command':  # an early flush from another task, inside the debounce window
        await flush_busy_burst(env.adapter, env.owner.key)
    await async_wait_until(lambda: any(row['request_id'] == 'scoped' for row in _rows(env.owner.authority)),
                           timeout=10, what='the follow-up to commit')
    loop_thread = threading.get_ident()
    # Both the burst gate and handler re-check use the prepared profile.
    assert loads and all(thread != loop_thread for _, thread in loads), loads
    assert [path for path, _ in loads].count(str(transport)) == 1
    assert event._reply_latency_receipt_id


@pytest.mark.asyncio
async def test_profile_scope_reuses_prepared_authorization_secrets(monkeypatch, tmp_path):
    """Any authorization check inside busy ingress (allowlist, bot budget, native role re-check)
    enters its profile with the secrets loaded off the loop, and other homes still load."""
    import gateway.run as gateway_run
    from agent.secret_scope import current_secret_scope

    transport, other = tmp_path / 'transport', tmp_path / 'other'
    for home in (transport, other):
        home.mkdir()
    loads = []
    # Both ingress preparation and the runtime binder now read from this shared loader.
    monkeypatch.setattr('tui_gateway.launch_profile_policy.owner_secret_scope',
                        lambda home: loads.append(str(home)) or {'MARK': str(home)})
    runner = SimpleNamespace(_authorization_home_for_source=lambda source: transport)
    async with gateway_run.prepared_authorization_scope(runner, None):
        assert loads == [str(transport)]
        with gateway_run._profile_runtime_scope(transport):
            assert current_secret_scope()['MARK'] == str(transport)
        assert loads == [str(transport)]
        with gateway_run._profile_runtime_scope(other):
            pass
        assert loads == [str(transport), str(other)]
    with gateway_run._profile_runtime_scope(transport):
        pass
    assert loads == [str(transport), str(other), str(transport)]


@pytest.mark.asyncio
async def test_busy_authorization_observes_refresh_and_isolated_drains(tmp_path, monkeypatch):
    import gateway.run as gateway_run
    from gateway.profile_scope_prefetch import prefetched_profile_scopes
    from hermes_cli.profile_env import invalidate_env_file_cache
    from agent.secret_scope import get_secret

    home = tmp_path / "transport"
    home.mkdir()
    env_file = home / ".env"
    runner = SimpleNamespace(_authorization_home_for_source=lambda source: home)

    async def value():
        async with prefetched_profile_scopes([home]):
            with gateway_run._profile_runtime_scope(home):
                return get_secret("PROBE_TOKEN")

    env_file.write_text("PROBE_TOKEN=first\n")
    async with gateway_run.prepared_authorization_scope(runner, None):
        env_file.write_text("PROBE_TOKEN=manual\n")
        assert await asyncio.create_task(value()) == "first"
        drain = gateway_run.without_prepared_authorization_scope()
        assert await asyncio.create_task(value(), context=drain) == "manual"
        async with prefetched_profile_scopes([home], fresh=True):
            assert await value() == "manual"

        def outage(_home):
            raise OSError("unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(gateway_run, "_load_profile_secret_scope", outage)
            async with prefetched_profile_scopes([home], fresh=True):
                with gateway_run._profile_runtime_scope(home):
                    assert get_secret("PROBE_TOKEN") == "manual"
                assert gateway_run._prepared_authorization_for(home) is None
        env_file.write_text("PROBE_TOKEN=rotated\n")
        invalidate_env_file_cache(env_file)
        assert await asyncio.create_task(value()) == "rotated"


@pytest.mark.asyncio
async def test_merged_receipt_keeps_head_latency_clock_on_restore(shared_busy):
    from gateway.session_ingress_media import ingress_fingerprint

    env = shared_busy
    env.clock[0] = 1_800_000_100.0
    head = MessageEvent(text='head', source=env.source, message_id='merged-head')
    await env.adapter.handle_message(head)

    env.clock[0] = 1_800_000_200.5  # newest instant, not the last merge
    newest = MessageEvent(text='newest', source=env.source, message_id='merged-newest')
    await env.adapter.handle_message(newest)
    env.clock[0] = 1_800_000_150.25
    older = MessageEvent(text='older', source=env.source, message_id='merged-older')
    await env.adapter.handle_message(older)
    assert newest._attended_activity_received_at == 1_800_000_200.5
    assert older._attended_activity_received_at == 1_800_000_150.25

    await flush_busy_burst(env.adapter, env.owner.key)
    row = next(row for row in _rows(env.owner.authority) if row['request_id'] == 'merged-head')
    activity = row['payload']['native_text_v1']['attended_activity']
    assert activity == {'received_at': 1_800_000_100.0, 'marked': False}
    mutated = deepcopy(row['payload'])
    mutated['native_text_v1']['attended_activity'] = {'received_at': 1.0, 'marked': True}
    assert ingress_fingerprint(mutated) == ingress_fingerprint(row['payload'])

    await env.owner.settle(2)
    env.settled = True

    replay = env.drained[0]
    assert replay.text == 'head\nnewest\nolder'
    assert replay._attended_activity_received_at == 1_800_000_100.0
    assert replay.message_id == head.message_id


def _bot_guard(runner, *, max_events):
    from gateway.bot_loop_guard import BotLoopGuard, BotLoopGuardSettings

    guard = BotLoopGuard(
        settings=lambda: BotLoopGuardSettings(max_events=max_events, window_seconds=60, cooldown_seconds=60),
        clock=lambda: 1_000.0,
    )
    runner._bot_loop_guard = guard
    return guard


def _window(guard, conversation):
    return len(guard._events.get(conversation, ()))


@pytest.mark.asyncio
@pytest.mark.parametrize('command', [None, '/stop', '/new', '/reset'])
async def test_discarded_busy_burst_refunds_only_its_bot_loop_charges(shared_busy, monkeypatch, command):
    """A held burst dropped before commit returns exactly the slots it charged, once."""
    from gateway.session_ingress_burst import discard_busy_burst

    env = shared_busy
    monkeypatch.setattr(env.runner, '_is_user_authorized_for_source', lambda source, **kwargs: True)
    guard = _bot_guard(env.runner, max_events=4)
    bot = replace(env.source, is_bot=True)
    conversation = env.runner._bot_loop_guard_conversation(bot)
    other = ('other-profile', 'signal', 'other-chat')
    assert guard.admit(conversation) == (True, 'ok')  # another burst's charge; discard must keep it
    for _ in range(4):
        assert guard.admit(other)[0] is True
    assert guard.admit(other)[0] is False

    for name in ('burst-head', 'burst-follower'):
        await env.adapter.handle_message(MessageEvent(text=name, source=bot, message_id=name))
    assert holds_busy_burst(env.adapter, env.owner.key)
    assert _window(guard, conversation) == 3
    # Bot input deliberately does not merge. The second input commits the first burst and
    # starts a new held one. Neither that committed charge nor the unrelated charge is ours
    # to refund, even if a lifecycle command later cancels the committed turn.
    assert any(row['request_id'] == 'burst-head' for row in _rows(env.owner.authority))
    assert not any(row['request_id'] == 'burst-follower' for row in _rows(env.owner.authority))

    if command is None:
        discard_busy_burst(env.adapter, env.owner.key)
    else:
        await env.adapter.handle_message(MessageEvent(text=command, source=env.source, message_id=f'cmd{command}'))
    discard_busy_burst(env.adapter, env.owner.key)  # idempotent: a second drop refunds nothing
    assert not holds_busy_burst(env.adapter, env.owner.key)
    assert _window(guard, conversation) == 2
    assert guard.admit(conversation)[0] is True
    assert guard.admit(conversation)[0] is True
    assert guard.admit(conversation)[0] is False
    assert guard.blocked(other)
    assert guard.admit(other)[0] is False
