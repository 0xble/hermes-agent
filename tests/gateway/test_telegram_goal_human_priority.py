"""User priority through Telegram's real adapter and authority, with no external sends."""
import asyncio
import threading
from json import loads
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, is_goal_continuation_event
from gateway.run import GatewayRunner
from gateway.session_context import scoped_turn_actor
from tests.gateway.test_plugin_injection_result import list_session_admissions
from plugins.platforms.telegram.adapter import TelegramAdapter

from tests.fakes.runtime_owner import initialize_session_authority
from tests.waiting import async_wait_until


@pytest_asyncio.fixture
async def topic(tmp_path, monkeypatch):
    # Shutdown bookkeeping uses the home cached when gateway.run was imported.
    monkeypatch.setattr('gateway.run._hermes_home', tmp_path)
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', '123')
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    # Test ingress, not optional-package discovery or lazy installation.
    adapter = TelegramAdapter(PlatformConfig(
        enabled=True, token='fixture', typing_indicator=False,
    ))
    monkeypatch.setattr(adapter, 'gateway_runner', runner)
    runner.adapters[Platform.TELEGRAM] = adapter
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='goal-priority')
    runner._wire_adapter_handlers(adapter)
    monkeypatch.setattr(adapter, 'send', AsyncMock(return_value=SendResult(success=True, message_id='out')))
    monkeypatch.setattr(runner, '_effective_busy_input_mode', lambda _: 'queue')
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda _: 'queue')
    source = adapter.build_source(chat_id='123', user_id='123', chat_type='dm', thread_id='456')
    key = runner._session_key_for_source(source)

    def rows():
        return [row for sid in authority.sessions
                for row in list_session_admissions(authority, session_id=sid, pending_only=False)]

    try:
        yield runner, adapter, authority, source, key, rows
    finally:
        from gateway.session_runtime_workers import mutation_tasks
        tasks = set(adapter._background_tasks) | set(runner._background_tasks)
        tasks.update(live.task for live in authority.sessions.values() if live.task is not None)
        for task in tasks:
            task.cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
        while pending := mutation_tasks(authority):
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 5)
        authority.persistence.close()
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_typed_message_starts_after_nested_goal_yields(topic, monkeypatch, caplog):
    runner, adapter, _, source, key, rows = topic
    turn = runner._session_state(key).turn
    turn.event = MessageEvent(text='Human opener', source=source, message_id='1', reply_expected=True)
    goal = runner._synthetic_prompt_event(source, 'Continue the goal', reply_expected=False,
                                        goal_continuation=True, goal_session_id='fixture', goal_instance=1.0)
    cut = asyncio.Event()
    interrupts = []

    class Machine:
        def interrupt(self, *args, **kwargs):
            interrupts.append((args, kwargs))
            cut.set()

        def get_activity_summary(self):
            return {}

    turn.agent = Machine()
    run_agent = AsyncMock(return_value={'final_response': 'Reply', 'messages': [], 'api_calls': 0})
    monkeypatch.setattr(runner, '_run_agent', run_agent)
    # In-band completions retain the durable human opener and bind the actual
    # follow-up separately. Stub only the model's cooperative stop boundary.
    with caplog.at_level('INFO', logger='gateway.reply_latency'):
        with scoped_turn_actor(goal, turn):
            await adapter.handle_message(MessageEvent(text='Human follow-up', source=source,
                                                      message_id='2', reply_expected=True))
            await async_wait_until(lambda: rows(), timeout=10, what='human row committed')
            assert [(row['request_id'], row['status']) for row in rows()] == [('2', 'queued')]
            await asyncio.wait_for(cut.wait(), timeout=5)
        runner._release_running_agent_state(key)
        await async_wait_until(lambda: rows()[0]['status'] == 'terminal', timeout=10,
                               what='human row finished')
    assert interrupts == [((None,), {'tool_reason': 'gateway user turn preemption'})]
    run_agent.assert_awaited_once()
    assert run_agent.call_args.kwargs['inbound_message_id'] == '2'
    assert [(row['request_id'], row['outcome']) for row in rows()] == [('2', 'completed')]

    receipts = [loads(record.getMessage().split(' ', 1)[1]) for record in caplog.records
                if record.name == 'gateway.reply_latency' and record.getMessage().startswith('gateway_reply_latency ')]
    starts = [r for r in receipts if r['event'] == 'agent_start' and r['message_id'] == '2']
    assert len(starts) == 1
    received_at = min(r['timestamp'] for r in receipts if r['event'] == 'received' and r['message_id'] == '2')
    assert 0 <= starts[0]['timestamp'] - received_at < 30


@pytest.mark.asyncio
async def test_continuation_enqueues_after_waiting_human_on_same_authority(topic, monkeypatch):
    from gateway.session_envelope import restore_native
    from hermes_cli.goals import GoalManager

    runner, adapter, authority, source, key, rows = topic
    monkeypatch.setattr(runner, '_handle_message_with_agent', AsyncMock(return_value='Seed reply'))
    await adapter.handle_message(MessageEvent(text='Seed the topic', source=source, message_id='seed'))
    await async_wait_until(lambda: rows() and rows()[0]['status'] == 'terminal' and not adapter._background_tasks,
                           timeout=10, what='seed delivered')
    entry = await runner.async_session_store.lookup_by_session_key(key)
    assert entry is not None
    await runner._warm_goals_session_db('goal priority fixture')
    manager = GoalManager(entry.session_id)
    manager.set('finish the disposable goal')
    monkeypatch.setattr(GoalManager, 'evaluate_after_turn', lambda *a, **k: {
        'should_continue': True, 'continuation_prompt': 'Continue the goal',
    })
    monkeypatch.setattr('gateway.wake.automatic_route_available', AsyncMock(return_value=True))
    monkeypatch.setattr(authority, '_schedule', lambda _: None)  # inspect the pending order before either starts
    await adapter.handle_message(MessageEvent(text='Already waiting', source=source, message_id='waiting'))
    await async_wait_until(lambda: len(rows()) == 2, timeout=10, what='waiting human row committed')
    await runner._post_turn_goal_continuation(session_entry=entry, source=source, final_response='Partway')

    pending = [row for row in rows() if row['status'] == 'queued']
    assert len(pending) == 2, 'continuation bypassed the authority queue'
    assert pending[0]['request_id'] == 'waiting'
    event = restore_native(pending[1]['payload'], runner)
    assert is_goal_continuation_event(event)
    assert event.reply_expected is False
    assert event.metadata['gateway_session_strict'] is True
    assert event.metadata['gateway_session_id'] == entry.session_id
    assert key not in adapter._pending_messages


@pytest.mark.asyncio
@pytest.mark.parametrize('actor', ['goal', 'relay'])
async def test_preempted_unstarted_machine_turn_sends_no_resend_notice(topic, monkeypatch, actor):
    """A typed message cuts a machine turn before its first model call. The person's message is
    queued and answered next, so the cut machine turn must not tell them to send it again."""
    from hermes_cli.goals import GoalManager

    runner, adapter, _, source, key, rows = topic
    goal_running, cut = asyncio.Event(), asyncio.Event()
    starts = []

    class Machine:
        def interrupt(self, *args, **kwargs):
            cut.set()

        def get_activity_summary(self):
            return {}

    async def run_agent(*args, **kwargs):
        turn = runner._session_state(key).turn
        event = turn.event
        if is_goal_continuation_event(event) or event.message_id == 'relay':
            starts.append(actor)
            turn.agent = Machine()
            goal_running.set()
            await cut.wait()
            return {'final_response': '', 'messages': [], 'interrupted': True,
                    'interrupt_source': 'gateway_user_turn_preemption', 'api_calls': 0}
        starts.append(event.message_id)
        return {'final_response': f'Answer to {event.message_id}', 'messages': [], 'api_calls': 1}

    monkeypatch.setattr(runner, '_run_agent', run_agent)
    # The separate busy acknowledgement is not the interrupted turn's reply.
    monkeypatch.setenv('HERMES_GATEWAY_BUSY_ACK_ENABLED', 'false')
    monkeypatch.setattr('gateway.wake.automatic_route_available', AsyncMock(return_value=True))
    await adapter.handle_message(MessageEvent(text='Start', source=source, message_id='opener',
                                              reply_expected=True))
    await async_wait_until(lambda: rows() and rows()[0]['status'] == 'terminal' and not adapter._background_tasks,
                           timeout=10, what='opener answered')
    adapter.send.reset_mock()  # discard the opener reply and first-run notices
    if actor == 'goal':
        entry = await runner.async_session_store.lookup_by_session_key(key)
        await runner._warm_goals_session_db('preempted goal fixture')
        GoalManager(entry.session_id).set('finish the disposable goal')
        monkeypatch.setattr(GoalManager, 'evaluate_after_turn', lambda *a, **k: {
            'should_continue': True, 'continuation_prompt': 'Continue the goal',
        })
        await runner._post_turn_goal_continuation(session_entry=entry, source=source, final_response='Partway')
        # One continuation only: the fixture judge must not queue another behind the cut one.
        monkeypatch.setattr(GoalManager, 'evaluate_after_turn', lambda *a, **k: {'should_continue': False})
    else:
        # Only the relay header identifies this holder as a machine turn.
        await adapter.handle_message(MessageEvent(
            text='[relay from=agent:other receipt=r1]\nContinue the work', source=source, message_id='relay',
        ))
    await asyncio.wait_for(goal_running.wait(), 5)

    await adapter.handle_message(MessageEvent(text='Answer me next', source=source, message_id='new',
                                              reply_expected=True))
    await asyncio.wait_for(cut.wait(), 5)
    await async_wait_until(lambda: all(row['status'] == 'terminal' for row in rows()) and not adapter._background_tasks,
                           timeout=10, what='all admissions settled')

    assert starts == ['opener', actor, 'new']
    assert [row['outcome'] for row in rows() if row['request_id'] == 'new'] == ['completed']
    sent = [str(call.kwargs.get('content', call.args[1] if len(call.args) > 1 else ''))
            for call in adapter.send.await_args_list]
    assert sent == ['Answer to new']


@pytest.mark.asyncio
@pytest.mark.parametrize('commit', ['prompt', 'held-writer'])
async def test_typed_message_passes_queued_goal_burst_after_preempting_first(topic, monkeypatch, caplog, commit):
    from hermes_cli.goals import GoalManager
    from gateway.session_authority import SessionAuthority

    runner, adapter, _, source, key, rows = topic
    opener_running, release_opener, goal_running, cut = (asyncio.Event() for _ in range(4))
    starts, interrupts = [], []
    if commit == 'held-writer':
        # The person's row commits only after the cut turn would have settled: a cut that ran
        # before the commit let that turn's drain claim the next queued continuation first.
        # Nothing sets this event: it holds the worker-thread write like a busy SQLite writer.
        writer = threading.Event()
        write = SessionAuthority._admit_native_write

        def held_write(self, *, request_id, **kwargs):
            if request_id == 'new':
                writer.wait(timeout=0.5)
            return write(self, request_id=request_id, **kwargs)
        monkeypatch.setattr(SessionAuthority, '_admit_native_write', held_write)

    class Machine:
        def interrupt(self, *args, **kwargs):
            interrupts.append(kwargs.get('tool_reason'))
            cut.set()

        def get_activity_summary(self):
            return {}

    async def send(text, message_id):
        await adapter.handle_message(MessageEvent(text=text, source=source, message_id=message_id,
                                                  reply_expected=True))
        await async_wait_until(lambda: any(row['request_id'] == message_id for row in rows()),
                               timeout=5, what=f'{message_id} committed')

    async def run_agent(*args, **kwargs):
        turn = runner._session_state(key).turn
        event = turn.event
        is_goal = is_goal_continuation_event(event)
        starts.append('goal' if is_goal else event.message_id)
        if event.message_id == 'opener':
            opener_running.set()
            await release_opener.wait()
        if is_goal and not goal_running.is_set():
            turn.agent = Machine()
            goal_running.set()
            await cut.wait()
            return {'final_response': '', 'messages': [], 'interrupted': True,
                    'interrupt_source': 'gateway_user_turn_preemption', 'api_calls': 1}
        return {'final_response': 'Reply', 'messages': [], 'api_calls': 0}

    monkeypatch.setattr(runner, '_run_agent', run_agent)
    monkeypatch.setattr('gateway.wake.automatic_route_available', AsyncMock(return_value=True))
    await send('Start', 'opener')
    await asyncio.wait_for(opener_running.wait(), 5)
    entry = await runner.async_session_store.lookup_by_session_key(key)
    await runner._warm_goals_session_db('goal burst fixture')
    GoalManager(entry.session_id).set('finish the disposable goal')
    monkeypatch.setattr(GoalManager, 'evaluate_after_turn', lambda *a, **k: {'should_continue': False})
    await send('Waiting first', 'first')
    await send('Waiting second', 'second')
    assert all(row['status'] == 'queued' for row in rows() if row['request_id'] in {'first', 'second'})
    # Repeated judgments in one round share a waiting row. Once it starts,
    # another burst can leave a successor the next typed message must pass.
    async def burst():
        with monkeypatch.context() as judge:
            judge.setattr(GoalManager, 'evaluate_after_turn', lambda *a, **k: {
                'should_continue': True, 'continuation_prompt': 'Continue the goal',
            })
            for _ in range(3):
                await runner._post_turn_goal_continuation(session_entry=entry, source=source,
                                                          final_response='Partway')

    await burst()
    release_opener.set()
    await asyncio.wait_for(goal_running.wait(), 5)
    assert starts == ['opener', 'first', 'second', 'goal']
    assert sum(row['status'] == 'queued' for row in rows()) == 0
    await burst()
    assert sum(row['status'] == 'queued' for row in rows()) == 1

    with caplog.at_level('INFO', logger='gateway.reply_latency'):
        await send('Answer me next', 'new')
        await asyncio.wait_for(cut.wait(), 5)
        await async_wait_until(lambda: len(starts) == 6, timeout=5, what='remaining turns start')
    assert starts == ['opener', 'first', 'second', 'goal', 'new', 'goal']
    assert interrupts == ['gateway user turn preemption']
    await async_wait_until(lambda: all(row['status'] == 'terminal' for row in rows()),
                           timeout=5, what='all admissions settled')
    assert [row['outcome'] for row in rows() if row['request_id'] == 'new'] == ['completed']
    receipts = [loads(record.getMessage().split(' ', 1)[1]) for record in caplog.records
                if record.name == 'gateway.reply_latency' and record.getMessage().startswith('gateway_reply_latency ')]
    received = next(r['timestamp'] for r in receipts if r['event'] == 'received' and r['message_id'] == 'new')
    started = [r['timestamp'] for r in receipts if r['event'] == 'agent_start' and r['message_id'] == 'new']
    assert len(started) == 1
    assert 0 <= started[0] - received < 30


@pytest.mark.asyncio
@pytest.mark.parametrize('busy_mode', ['queue', 'steer'])
async def test_typed_message_passes_queued_kanban_wake(topic, monkeypatch, busy_mode):
    """A running wake that cannot take a steer yields, then the queue favors the human."""
    from gateway.session_automation import admit_route_wake

    runner, adapter, _, source, key, rows = topic
    runner._busy_input_mode = runner._busy_text_mode = busy_mode
    wake_running, cut = asyncio.Event(), asyncio.Event()
    starts = []
    interrupts = []

    class Machine:
        def interrupt(self, *args, **kwargs):
            interrupts.append(kwargs.get('tool_reason'))
            cut.set()

        def get_activity_summary(self):
            return {}

    async def run_agent(*args, **kwargs):
        turn = runner._session_state(key).turn
        event = turn.event
        starts.append('wake' if event.internal else event.message_id)
        if event.internal and not wake_running.is_set():
            turn.agent = Machine()
            wake_running.set()
            await cut.wait()
            return {'final_response': '', 'messages': [], 'interrupted': True,
                    'interrupt_source': 'gateway_user_turn_preemption', 'api_calls': 1}
        return {'final_response': 'Reply', 'messages': [], 'api_calls': 0}

    monkeypatch.setattr(runner, '_run_agent', run_agent)
    monkeypatch.setattr('gateway.wake.automatic_route_available', AsyncMock(return_value=True))
    await adapter.handle_message(MessageEvent(text='Seed the topic', source=source, message_id='seed'))
    await async_wait_until(lambda: rows() and rows()[0]['status'] == 'terminal' and not adapter._background_tasks,
                           timeout=10, what='seed delivered')
    assert await admit_route_wake(runner, adapter, source, '[kanban] Task t_1 gave up', 'kanban-wake')
    await asyncio.wait_for(wake_running.wait(), 5)
    assert await admit_route_wake(runner, adapter, source, '[kanban] Task t_2 gave up', 'kanban-wake')
    assert len(rows()) == 3 and rows()[-1]['status'] == 'queued'
    await adapter.handle_message(MessageEvent(text='Answer me', source=source, message_id='user',
                                              reply_expected=True))
    await asyncio.wait_for(cut.wait(), 5)
    await async_wait_until(lambda: len(rows()) == 4 and all(row['status'] == 'terminal' for row in rows()),
                           timeout=5, what='all admissions settled')
    assert interrupts == ['gateway user turn preemption']
    assert starts == ['seed', 'wake', 'user', 'wake']
    assert [row['outcome'] for row in rows() if row['request_id'] == 'user'] == ['completed']
