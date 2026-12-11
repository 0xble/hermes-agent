"""Handover cannot stop between a process exit, its watcher, and native delivery."""

import asyncio
import threading

import pytest

from gateway import zero_cut_handover_drain as drain
from tests.gateway.test_handover_owned_notices import owned_route, release_handover
from tests.gateway.test_wake_during_restart_drain_authority import start_human_turn
from tests.waiting import async_wait_until
from terminal_backends.process_registry import ProcessRegistry, ProcessSession


def owned_process(runner, source):
    route = runner.session_store._generate_session_key(source)
    return ProcessSession(
        id='proc_owned_handover', command='printf RESULT', session_key=route,
        parent_session_id=runner.session_store.peek_session_id(route), started_at=1.0,
        notify_on_complete=True, output_buffer='RESULT',
        watcher_platform='discord', watcher_chat_id='42', watcher_user_id='42', watcher_interval=1,
    )


def exhaust_watch_budget(registry, process, budget):
    from terminal_backends.process_registry import WATCH_LIFETIME_MAX_HITS, WATCH_STRIKE_LIMIT

    process.notify_on_complete = False
    process.watcher_interval = 0
    process.watch_patterns = ['READY']
    limit = WATCH_LIFETIME_MAX_HITS if budget == 'lifetime' else WATCH_STRIKE_LIMIT
    for _ in range(limit):
        process._watch_cooldown_until = 0
        registry._check_watch_patterns(process, 'READY\n')
        if budget == 'strikes':
            registry._check_watch_patterns(process, 'READY again\n')
    assert process._watch_disabled and process.notify_on_complete


@pytest.mark.asyncio
@pytest.mark.parametrize('budget', ['lifetime', 'strikes'])
async def test_promoted_watch_completion_has_a_delivery_owner(monkeypatch, budget):
    from gateway.platforms.base import SendResult

    executed, sent = [], []
    runner, adapter, authority, source = await owned_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task))
    await async_wait_until(lambda: not adapter._active_sessions, what='initial send to settle')
    registry = ProcessRegistry()
    monkeypatch.setattr('terminal_backends.process_registry.process_registry', registry)
    # Use startup/post-turn pending-watcher delivery rather than fabricating a watcher.
    monkeypatch.setattr('gateway.run._gateway_runner_ref', lambda: None)
    monkeypatch.setattr(runner, '_load_background_notifications_mode', lambda: 'off')
    runner._completion_notification_batch_window = 0

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append(content)
        return SendResult(success=True, message_id=str(len(sent)))

    monkeypatch.setattr(adapter, 'send', send)
    process = owned_process(runner, source)
    registry._running[process.id] = process
    exhaust_watch_budget(registry, process, budget)
    registry._finish_exited(process, 0)
    release_handover(runner)
    await runner._drain_watch_notifications(registry.completion_queue)
    assert registry.completion_queue.empty()
    assert not process._completion_delivered and not drain.status(runner)['idle']
    watchers, registry.pending_watchers = registry.pending_watchers, []
    for watcher in watchers:
        await asyncio.wait_for(runner._run_process_watcher({**watcher, 'check_interval': .01}), 10)
    assert process._completion_delivered, (
        f'completion lost: watcher_interval={process.watcher_interval}, '
        f'watchers={watchers}, idle={drain.status(runner)["idle"]}, sent={sent}'
    )
    await async_wait_until(lambda: drain.status(runner)['idle'], what='promoted completion to settle')
    assert len(executed) == 2 and 'RESULT' in executed[-1]
    assert len(sent) == 1 and 'RESULT' in sent[0]
    for watcher in watchers:
        await asyncio.wait_for(runner._run_process_watcher({**watcher, 'check_interval': .01}), 10)
    assert len(executed) == 2 and len(sent) == 1, 'accepted completion must never replay'


@pytest.mark.asyncio
async def test_unrouted_promotion_keeps_its_queue_consumer_contract(monkeypatch):
    from agent.completion_notices.rendering import acknowledge_survivor_notifications

    executed = []
    runner, adapter, authority, source = await owned_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task))
    await async_wait_until(lambda: not adapter._active_sessions, what='initial send to settle')
    registry = ProcessRegistry()
    monkeypatch.setattr('terminal_backends.process_registry.process_registry', registry)
    process = owned_process(runner, source)
    process.watcher_platform = ''  # Standalone CLI/TUI use the queue, not a gateway watcher.
    registry._running[process.id] = process
    exhaust_watch_budget(registry, process, 'lifetime')
    registry._finish_exited(process, 0)
    release_handover(runner)
    assert not registry.pending_watchers and process.watcher_interval == 0
    notifications = registry.drain_notifications(process.session_key, skip_poll_observed=False)
    completions = [(evt, text) for evt, text in notifications if evt['type'] == 'completion']
    assert len(completions) == 1 and 'RESULT' in completions[0][1]
    assert not drain.status(runner)['idle'], 'detaching the queue must not ACK the result'
    acknowledge_survivor_notifications(registry, completions)
    assert process._completion_delivered and drain.status(runner)['idle']
    assert registry.drain_notifications(process.session_key) == []


@pytest.mark.asyncio
async def test_handover_waits_for_process_result_publication(monkeypatch):
    executed = []
    runner, adapter, authority, source = await owned_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task))
    await async_wait_until(lambda: not adapter._active_sessions, what="initial adapter send to settle")
    registry = ProcessRegistry()
    monkeypatch.setattr('terminal_backends.process_registry.process_registry', registry)
    process = owned_process(runner, source)
    registry._running[process.id] = process
    publishing, release = threading.Event(), threading.Event()
    publish = registry._publish_finished

    def publish_after_barrier(session, was_running):
        publishing.set()
        assert release.wait(10), 'test must release process finalization'
        publish(session, was_running)

    monkeypatch.setattr(registry, '_publish_finished', publish_after_barrier)
    release_handover(runner)
    finishing = asyncio.create_task(asyncio.to_thread(registry._finish_exited, process, 0))
    try:
        assert await asyncio.to_thread(publishing.wait, 10)
        assert process.exited and registry.completion_queue.empty()
        assert drain.status(runner)['idle'] is False, 'exit is not publication of the result'
    finally:
        release.set()
        await finishing
    assert not registry.completion_queue.empty()
    assert drain.status(runner)['idle'] is False


@pytest.mark.asyncio
async def test_queue_drain_leaves_completion_owned_until_watcher_sends(monkeypatch):
    executed, sent = [], []
    runner, adapter, authority, source = await owned_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task))
    await async_wait_until(lambda: not adapter._active_sessions, what="initial adapter send to settle")
    from gateway.platforms.base import SendResult

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append(content)
        return SendResult(success=True, message_id=str(len(sent)))

    monkeypatch.setattr(adapter, 'send', send)
    registry = ProcessRegistry()
    monkeypatch.setattr('terminal_backends.process_registry.process_registry', registry)
    monkeypatch.setattr(runner, '_load_background_notifications_mode', lambda: 'off')
    runner._completion_notification_batch_window = 0
    process = owned_process(runner, source)
    registry._running[process.id] = process
    registry._finish_exited(process, 0)
    watcher = {
        'session_id': process.id, 'session_key': process.session_key,
        'parent_session_id': process.parent_session_id, 'platform': 'discord',
        'chat_id': '42', 'user_id': '42', 'chat_type': 'dm',
        'check_interval': .01, 'notify_on_complete': True,
    }
    release_handover(runner)
    await runner._drain_watch_notifications(registry.completion_queue)
    assert registry.completion_queue.empty(), 'ordinary completions belong to the process watcher'
    assert drain.status(runner)['idle'] is False, 'popping a completion is not its delivery'
    await asyncio.wait_for(runner._run_process_watcher(watcher), 10)
    await async_wait_until(lambda: drain.status(runner)['idle'], what='watcher and authority send to settle')
    assert len(executed) == 2 and 'RESULT' in executed[-1]
    assert len(sent) == 1 and 'RESULT' in sent[0]
    assert process._completion_delivered
    await asyncio.wait_for(runner._run_process_watcher(watcher), 10)
    assert len(executed) == 2 and len(sent) == 1


@pytest.mark.asyncio
async def test_suppressed_child_completion_is_settled(monkeypatch):
    executed = []
    runner, adapter, authority, source = await owned_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task))
    await async_wait_until(lambda: not adapter._active_sessions, what="initial adapter send to settle")
    registry = ProcessRegistry()
    monkeypatch.setattr('terminal_backends.process_registry.process_registry', registry)
    monkeypatch.setattr(runner, '_load_background_notifications_mode', lambda: 'concise')
    process = owned_process(runner, source)
    process.owner_task_id = 'sa-child'
    registry._running[process.id] = process
    registry._finish_exited(process, 0)
    watcher = {
        'session_id': process.id, 'session_key': process.session_key,
        'parent_session_id': process.parent_session_id, 'platform': 'discord',
        'chat_id': '42', 'user_id': '42', 'chat_type': 'dm',
        'check_interval': .01, 'notify_on_complete': True,
    }
    release_handover(runner)
    await asyncio.wait_for(runner._run_process_watcher(watcher), 10)
    assert process._completion_delivered


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['rejected', 'raised'])
async def test_failed_plain_notice_keeps_handover_owned_until_delivered(monkeypatch, failure):
    from gateway.platforms.base import SendResult

    executed, delivered = [], []
    runner, adapter, authority, source = await owned_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task))
    await async_wait_until(lambda: not adapter._active_sessions, what="initial adapter send to settle")
    registry = ProcessRegistry()
    monkeypatch.setattr('terminal_backends.process_registry.process_registry', registry)
    monkeypatch.setattr(runner, '_load_background_notifications_mode', lambda: 'concise')
    retry_started, allow_delivery = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def send(chat_id, content, reply_to=None, metadata=None):
        nonlocal attempts
        attempts += 1
        assert attempts <= 2, 'successful completion must not be replayed'
        if attempts == 1:
            if failure == 'raised':
                raise ConnectionError('network down')
            return SendResult(success=False)
        retry_started.set()
        await allow_delivery.wait()
        delivered.append(content)
        return SendResult(success=True, message_id='completion')

    monkeypatch.setattr(adapter, 'send', send)
    process = owned_process(runner, source)
    registry._running[process.id] = process
    registry._finish_exited(process, 0)
    watcher = {
        'session_id': process.id, 'session_key': process.session_key,
        'parent_session_id': process.parent_session_id, 'platform': 'discord',
        'chat_id': '42', 'user_id': '42', 'chat_type': 'dm',
        'check_interval': .01, 'notify_on_complete': False,
    }
    release_handover(runner)
    await runner._drain_watch_notifications(registry.completion_queue)
    assert registry.completion_queue.empty(), 'ordinary completions belong to the process watcher'
    watching = asyncio.create_task(runner._run_process_watcher(watcher))
    try:
        await async_wait_until(
            lambda: retry_started.is_set() or watching.done(), what='failed notice to retry',
        )
        assert retry_started.is_set(), 'failed notice was discarded instead of retried'
        assert not process._completion_delivered
        assert not drain.status(runner)['idle'], 'handover must retain an undelivered result'
    finally:
        allow_delivery.set()
        await asyncio.wait_for(watching, 10)
    await async_wait_until(lambda: drain.status(runner)['idle'], what='delivered notice to settle')
    assert process._completion_delivered
    await asyncio.wait_for(runner._run_process_watcher(watcher), 10)
    assert attempts == 2 and len(delivered) == 1


@pytest.mark.asyncio
async def test_empty_completion_notice_is_settled(monkeypatch):
    executed = []
    runner, adapter, authority, source = await owned_route(monkeypatch, executed)
    await start_human_turn(runner, adapter, authority, source, None)
    await asyncio.gather(*(live.task for live in authority.sessions.values() if live.task))
    await async_wait_until(lambda: not adapter._active_sessions, what="initial adapter send to settle")
    registry = ProcessRegistry()
    monkeypatch.setattr('terminal_backends.process_registry.process_registry', registry)
    monkeypatch.setattr(runner, '_load_background_notifications_mode', lambda: 'off')
    monkeypatch.setattr('agent.completion_notices.rendering.format_process_notification', lambda _event: '')
    process = owned_process(runner, source)
    registry._running[process.id] = process
    registry._finish_exited(process, 0)
    watcher = {
        'session_id': process.id, 'session_key': process.session_key,
        'parent_session_id': process.parent_session_id, 'platform': 'discord',
        'chat_id': '42', 'user_id': '42', 'chat_type': 'dm',
        'check_interval': .01, 'notify_on_complete': True,
    }
    release_handover(runner)
    await asyncio.wait_for(runner._run_process_watcher(watcher), 10)
    assert process._completion_delivered
