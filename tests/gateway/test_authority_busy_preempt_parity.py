"""The authority's busy preempt keeps main's busy handler: voice steers, steer folds, busy ack."""
import asyncio

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session_authority import SessionAuthority
from tests.fakes.runtime_owner import initialize_session_authority
from gateway.session_authority import admission_row

CHAT = '15551234567@s.whatsapp.net'


class _RunningAgent:
    def __init__(self):
        self.steers, self.interrupts = [], []

    def steer(self, text, *, human=True):
        self.steers.append(text)
        return True

    def interrupt(self, *args, **kwargs):
        self.interrupts.append((args, kwargs))

    def get_activity_summary(self):
        return {}


async def _setup(tmp_path, monkeypatch, mode, *, run_drain=False):
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter
    monkeypatch.setenv('WHATSAPP_ALLOWED_USERS', '15551234567')
    if not run_drain:
        monkeypatch.setattr(SessionAuthority, '_schedule', lambda self, ref: None)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    adapter = WhatsAppAdapter(PlatformConfig(enabled=True, extra={'session_path': str(tmp_path / 'wa')}))
    adapter.gateway_runner, runner.adapters = runner, {Platform.WHATSAPP: adapter}
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='busy')
    runner._wire_adapter_handlers(adapter)
    sent = []

    async def send(chat_id, content, **_):
        sent.append(content)
        return SendResult(success=True, message_id='s')

    monkeypatch.setattr(adapter, 'send', send)
    monkeypatch.setattr(runner, '_effective_busy_input_mode', lambda source: mode)
    source = adapter.build_source(chat_id=CHAT, user_id=CHAT, chat_type='group')
    key = runner._session_key_for_source(source)
    agent = _RunningAgent()
    turn = runner._session_state(key).turn
    turn.agent = agent
    turn.event = MessageEvent(text='unaddressed chatter', source=source, message_id='t0', reply_expected=False)
    return runner, authority, source, agent, sent, turn


async def _commit_busy(runner, authority, event, source, key):
    from tests.waiting import async_wait_until
    task = asyncio.create_task(runner._hm_admit_to_fifo(authority, event, source, key, True))
    try:
        await async_wait_until(lambda: event._gateway_accepted or task.done(), timeout=5, what='busy routing')
        if task.done():
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _admitted(authority):
    return [row for sid in authority.sessions
            for row in map(admission_row, authority.persistence.admissions.list(session_id=sid, pending_only=False))]


@pytest.mark.asyncio
async def test_busy_voice_note_steers_with_transcript_folds_and_acks(tmp_path, monkeypatch):
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')

    async def transcribe(event, adapter, source, text, **_):
        return 'TRANSCRIBED voice follow-up', ['TRANSCRIBED voice follow-up']

    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', transcribe)
    monkeypatch.setattr(runner, '_pending_event_audio_paths', lambda event: list(event.media_urls))
    voice = tmp_path / 'note.ogg'
    voice.write_bytes(b'OggS')
    try:
        handled = asyncio.ensure_future(runner._handle_message(MessageEvent(
            text='', message_type=MessageType.VOICE, source=source, message_id='v1', reply_expected=True,
            media_urls=[str(voice)], media_types=['audio/ogg'])))
        done, _ = await asyncio.wait({handled}, timeout=10)
        handled.cancel()
        assert done, 'the voice note was admitted as a turn behind the running one instead of steering'
        assert len(agent.steers) == 1 and agent.steers[0].endswith('TRANSCRIBED voice follow-up'), agent.steers
        assert turn.event.reply_expected is True  # addressed steer folded: a silence marker can't end it
        assert sent, 'no busy ack'
        assert _admitted(authority) == []  # steered text is inside the run, never replayed
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_busy_voice_note_interrupts_at_once_in_interrupt_mode(tmp_path, monkeypatch):
    """The interrupt carries the media placeholder, never a transcript it waited for (#143961); the
    admitted follow-up keeps the audio and transcribes it as its own turn."""
    runner, authority, source, agent, sent, _turn = await _setup(tmp_path, monkeypatch, 'interrupt')
    monkeypatch.setattr(runner, '_pending_event_audio_paths', lambda event: list(event.media_urls))
    monkeypatch.setattr(runner, '_handle_message_with_agent', lambda *a, **k: None)
    voice = tmp_path / 'note.ogg'
    voice.write_bytes(b'OggS')
    try:
        task = asyncio.ensure_future(runner._handle_message(MessageEvent(
            text='', message_type=MessageType.VOICE, source=source, message_id='v2',
            media_urls=[str(voice)], media_types=['audio/ogg'])))
        from tests.waiting import async_wait_until
        await async_wait_until(lambda: _admitted(authority), timeout=10, what='the voice note admitted')
        task.cancel()
        assert agent.interrupts == [((f'[User sent audio: {voice}]',), {})], agent.interrupts
        assert sent, 'no busy ack'
    finally:
        runner.session_store.close_all_db_handles()


def _goal_turn(runner, source, turn, agent):
    """The running turn is an unattended goal continuation, as after a restart's goal wake."""
    turn.agent = agent
    turn.event = runner._synthetic_prompt_event(
        source, 'Continue working toward the goal.', reply_expected=False, goal_continuation=True,
        goal_session_id='goal-session', goal_instance=1.0)


async def _queued_behind(tmp_path, monkeypatch, opener, message_id, *, publish_pending=False, wait_for_busy=True,
                    active_subagents=False, after_admit=None, message_type=MessageType.TEXT, mode='queue',
                    source_is_bot=False, source_user_id=None, source_chat_type=None, attachment=None,
                    event_metadata=None, preempt_only=False, opener_event=None):
    """Send a typed queue-mode message behind ``opener`` and return its admitted rows, steers and sends."""
    from tests.waiting import async_wait_until
    from gateway.run import _AGENT_PENDING_SENTINEL

    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, mode)
    if source_is_bot:
        source.is_bot = True
    if source_user_id is not None:
        source.user_id = source_user_id
    if source_chat_type is not None:
        source.chat_type = source_chat_type
    # Provenance fields feed the session key. Move the synthetic opener to that slot so the
    # message still exercises the busy path after the source is marked as machine-origin.
    moved = runner._session_state(runner._session_key_for_source(source)).turn
    if moved is not turn:
        moved.agent, moved.event = agent, turn.event
        turn = moved
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda source: 'queue')
    monkeypatch.setattr(runner, '_handle_message_with_agent', lambda *a, **k: None)
    # The row is readable from the worker thread's write before the loop runs the commit step that
    # launches the preemption and queued ack. Reading ``sent`` between the two sees
    # no ack, so wait on the commit step itself.
    committed = asyncio.Event()
    admitted_step = authority._admitted

    def commit_step(*args, **kwargs):
        try:
            return admitted_step(*args, **kwargs)
        finally:
            committed.set()
    monkeypatch.setattr(authority, '_admitted', commit_step)
    if active_subagents:
        monkeypatch.setattr(runner, '_agent_has_active_subagents', lambda _agent: True)
    opener(runner, source, turn, agent)
    if publish_pending:
        turn.agent = _AGENT_PENDING_SENTINEL
        turn.agent_published_event = asyncio.Event()
        turn.turn_ended_event = asyncio.Event()
    try:
        event = MessageEvent(
            text='check now', source=source, message_id=message_id, reply_expected=True,
            message_type=message_type,
            metadata=event_metadata or {},
            media_urls=[str(attachment)] if attachment else [],
            media_types=['application/octet-stream'] if attachment else [],
        )
        if preempt_only:
            monkeypatch.setattr(runner, '_delivery_adapter_for', lambda _source: runner.adapters[Platform.WHATSAPP])
            assert not await runner._hm_busy_preempt(event, source, runner._session_key_for_source(source))
            await asyncio.gather(*getattr(runner, '_background_tasks', ()), return_exceptions=True)
            return [], agent.steers, agent.interrupts, sent
        task = asyncio.ensure_future(runner._hm_admit_to_fifo(
            authority, event, source, runner._session_key_for_source(source), True,
        ))
        await async_wait_until(lambda: _admitted(authority) and committed.is_set(), timeout=10,
                               what='the typed message admitted')
        if after_admit is not None:
            await after_admit(runner, source, turn, agent)
        elif publish_pending:
            turn.publish_agent(agent, None, runner._current_session_run_generation(runner._session_key_for_source(source)))
        if wait_for_busy:
            await async_wait_until(
                lambda: agent.interrupts or any('Queued for the next turn' in str(x) for x in sent),
                timeout=10, what='the busy result',
            )
        await asyncio.wait_for(asyncio.gather(*getattr(runner, '_background_tasks', ()), return_exceptions=True), 10)
        task.cancel()
        return _admitted(authority), agent.steers, agent.interrupts, sent
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_human_steer_gets_own_admission_during_muted_diagnostic(tmp_path, monkeypatch):
    from gateway.turn_context import TurnContext

    def opener(runner, source, turn, agent):
        turn.event = MessageEvent(text='diagnostic', source=source, internal=True, reply_expected=False,
                                  metadata={'notification_category': 'diagnostic'})
        turn.ctx = TurnContext(session_key=runner._session_key_for_source(source), source=source,
                               session_id='session', history=[], mute_notification_reply=True)

    rows, steers, interrupts, _ = await _queued_behind(
        tmp_path, monkeypatch, opener, 'human', mode='steer',
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('human', 'queued')]
    assert steers == []
    assert interrupts == [((None,), {'tool_reason': 'gateway user turn preemption'})]


@pytest.mark.asyncio
@pytest.mark.parametrize('starting', [False, True], ids=['published', 'pending-then-published'])
async def test_typed_text_behind_machine_turn_is_soft_preempted_once(tmp_path, monkeypatch, starting):
    """A queued row is preserved while the authority-owned machine turn is cooperatively cut."""
    from gateway.run import _AGENT_PENDING_SENTINEL

    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, _AGENT_PENDING_SENTINEL if starting else agent)

    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h1', publish_pending=starting,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h1', 'queued')]
    assert steers == []
    assert interrupts == [( (None,), {'tool_reason': 'gateway user turn preemption'})], interrupts
    assert len(sent) == 1 and 'Interrupting' in str(sent[0]), sent


@pytest.mark.asyncio
async def test_bot_typed_text_with_attachment_behind_machine_turn_never_preempts(tmp_path, monkeypatch):
    """A bot's typed caption with an attachment queues instead of cutting a machine turn."""
    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, agent)

    attachment = tmp_path / 'bot-caption.bin'
    attachment.write_bytes(b'bot caption attachment')
    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-bot-caption', source_is_bot=True,
        attachment=attachment, wait_for_busy=False,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-bot-caption', 'queued')]
    from gateway.session_envelope import restore_native
    restored = restore_native(rows[0]['payload'])
    assert restored.media_urls and restored.media_urls[0].endswith(attachment.name)
    assert steers == [] and interrupts == []
    assert not any('Interrupting' in str(x) for x in sent), sent


@pytest.mark.asyncio
@pytest.mark.parametrize('provenance', ['chat-type', 'user-id', 'notification'],
                         ids=['webhook-chat-type', 'webhook-user-id', 'cron-notification'])
async def test_machine_origin_typed_text_with_attachment_never_preempts(
    tmp_path, monkeypatch, provenance,
):
    """Webhook and notification provenance keeps a typed caption queued behind a machine turn."""
    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, agent)

    attachment = tmp_path / 'machine-caption.bin'
    attachment.write_bytes(b'machine caption attachment')
    preempt_only = provenance in {'user-id', 'notification'}
    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-machine-caption-' + provenance,
        source_chat_type='webhook' if provenance == 'chat-type' else None,
        source_user_id='webhook:delivery' if provenance == 'user-id' else None,
        event_metadata={'notification_origin': 'cron_delivery'} if provenance == 'notification' else None,
        preempt_only=provenance in {'user-id', 'notification'},
        attachment=attachment, wait_for_busy=False,
    )
    if preempt_only:
        assert rows == []
    else:
        assert [(row['request_id'], row['status']) for row in rows] == [
            ('h-machine-caption-' + provenance, 'queued'),
        ]
        from gateway.session_envelope import restore_native
        restored = restore_native(rows[0]['payload'])
        assert restored.media_urls and restored.media_urls[0].endswith(attachment.name)
    assert steers == [] and interrupts == []
    assert not any('Interrupting' in str(x) for x in sent), sent


@pytest.mark.asyncio
async def test_webhook_typed_text_without_attachment_never_preempts(tmp_path, monkeypatch):
    """A webhook text event without media is still machine-origin and queues."""
    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, agent)

    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-webhook-text', source_chat_type='webhook',
        wait_for_busy=False,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-webhook-text', 'queued')]
    assert steers == [] and interrupts == []
    assert not any('Interrupting' in str(x) for x in sent), sent


@pytest.mark.asyncio
async def test_typed_text_behind_machine_turn_with_active_subagents_stays_queued(tmp_path, monkeypatch):
    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, agent)

    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-sub', active_subagents=True, wait_for_busy=False,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-sub', 'queued')]
    assert interrupts == [], interrupts
    assert len(sent) == 1 and 'queued for when it finishes' in str(sent[0]).lower(), sent


@pytest.mark.asyncio
async def test_agent_origin_text_behind_machine_turn_does_not_preempt(tmp_path, monkeypatch):
    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, agent)

    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda source: 'queue')
    try:
        event = MessageEvent(
            text='[relay from=agent:other receipt=r1] continue this',
            source=source, message_id='h-agent-origin', reply_expected=True,
        )
        _goal_turn(runner, source, turn, agent)
        assert not await runner._hm_busy_preempt(event, source, runner._session_key_for_source(source))
        assert agent.interrupts == []
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_relay_event_behind_machine_turn_does_not_preempt(tmp_path, monkeypatch):
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda source: 'queue')
    try:
        _goal_turn(runner, source, turn, agent)
        event = MessageEvent(
            text='relay payload', source=source, message_id='h-relay', internal=True,
            reply_expected=False,
        )
        assert not await runner._hm_busy_preempt(event, source, runner._session_key_for_source(source))
        assert agent.interrupts == []
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_typed_text_behind_a_persons_own_turn_still_queues_silently(tmp_path, monkeypatch):
    def opener(runner, source, turn, agent):
        turn.event = MessageEvent(text='do the thing', source=source, message_id='t1', reply_expected=True)
    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h2', wait_for_busy=False,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h2', 'queued')]
    assert steers == [] and interrupts == [] and sent == []


@pytest.mark.asyncio
async def test_pending_machine_turn_never_published_gets_one_queued_ack_and_no_interrupt(tmp_path, monkeypatch):
    """The bound expires with no publication: no interrupt, exactly one existing queued ack (as on main)."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    monkeypatch.setattr('gateway.run_turn_lease_wait.lease_wait_max_seconds', lambda: 0.01)

    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, _AGENT_PENDING_SENTINEL)

    async def never_publish(runner, source, turn, agent):
        pass  # the pending sentinel is never replaced and the turn never ends

    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-never', publish_pending=True, after_admit=never_publish,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-never', 'queued')]
    assert interrupts == [] and steers == []
    assert len(sent) == 1 and 'Queued for the next turn' in str(sent[0]), sent


@pytest.mark.asyncio
@pytest.mark.parametrize('starting', [False, True], ids=['published', 'pending-then-published'])
@pytest.mark.parametrize('message_type', [MessageType.VOICE, MessageType.AUDIO, MessageType.PHOTO,
                                          MessageType.VIDEO, MessageType.DOCUMENT],
                         ids=['voice', 'audio', 'photo', 'video', 'document'])
async def test_media_behind_machine_turn_is_soft_preempted_once(tmp_path, monkeypatch, starting, message_type):
    """Every preempting media type cuts a machine turn in queue mode exactly as typed text does."""
    from gateway.run import _AGENT_PENDING_SENTINEL

    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, _AGENT_PENDING_SENTINEL if starting else agent)

    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-media', publish_pending=starting, message_type=message_type,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-media', 'queued')]
    assert steers == []
    assert interrupts == [((None,), {'tool_reason': 'gateway user turn preemption'})], interrupts
    assert len(sent) == 1 and 'Interrupting' in str(sent[0]), sent


@pytest.mark.asyncio
async def test_webhook_media_behind_machine_turn_never_preempts(tmp_path, monkeypatch):
    """Machine-ingress provenance queues media instead of cutting the machine turn."""
    import dataclasses

    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    attachment = tmp_path / 'webhook-media.bin'
    attachment.write_bytes(b'webhook attachment')
    monkeypatch.setattr(runner, '_delivery_adapter_for', lambda _source: runner.adapters[Platform.WHATSAPP])
    try:
        event_source = dataclasses.replace(source, chat_type='webhook')
        _goal_turn(runner, source, turn, agent)
        event = MessageEvent(
            text='check now', source=event_source, message_id='h-webhook-media', reply_expected=True,
            message_type=MessageType.PHOTO, media_urls=[str(attachment)], media_types=['image/jpeg'],
        )
        assert not await runner._hm_busy_preempt(event, event_source, runner._session_key_for_source(source))
        await asyncio.gather(*getattr(runner, '_background_tasks', ()), return_exceptions=True)
        assert agent.interrupts == [] and agent.steers == []
        assert not any('Interrupting' in str(x) for x in sent), sent
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_notification_media_behind_machine_turn_never_preempts(tmp_path, monkeypatch):
    """Notification provenance queues media instead of cutting the machine turn."""
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    attachment = tmp_path / 'notification-media.bin'
    attachment.write_bytes(b'notification attachment')
    try:
        monkeypatch.setattr(runner, '_delivery_adapter_for', lambda _source: runner.adapters[Platform.WHATSAPP])
        _goal_turn(runner, source, turn, agent)
        event = MessageEvent(
            text='check now', source=source, message_id='h-notification-media', reply_expected=True,
            message_type=MessageType.DOCUMENT, metadata={'notification_origin': 'cron_delivery'},
            media_urls=[str(attachment)], media_types=['application/octet-stream'],
        )
        assert not await runner._hm_busy_preempt(event, source, runner._session_key_for_source(source))
        await asyncio.gather(*getattr(runner, '_background_tasks', ()), return_exceptions=True)
        assert agent.interrupts == [] and agent.steers == []
        assert not any('Interrupting' in str(x) for x in sent), sent
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
async def test_upstream_relay_media_behind_machine_turn_never_preempts(tmp_path, monkeypatch):
    """Connector-relayed media queues instead of cutting the machine turn."""
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    source.delivered_via_upstream_relay = True
    attachment = tmp_path / 'relayed-media.bin'
    attachment.write_bytes(b'relayed attachment')
    try:
        monkeypatch.setattr(runner, '_delivery_adapter_for', lambda _source: runner.adapters[Platform.WHATSAPP])
        _goal_turn(runner, source, turn, agent)
        event = MessageEvent(
            text='check now', source=source, message_id='h-relayed-media', reply_expected=True,
            message_type=MessageType.VOICE, media_urls=[str(attachment)], media_types=['audio/ogg'],
        )
        assert not await runner._hm_busy_preempt(event, source, runner._session_key_for_source(source))
        await asyncio.gather(*getattr(runner, '_background_tasks', ()), return_exceptions=True)
        assert agent.interrupts == [] and agent.steers == []
        assert not any('Interrupting' in str(x) for x in sent), sent
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('message_type', [MessageType.DOCUMENT, MessageType.PHOTO])
async def test_bot_media_behind_machine_turn_never_preempts(tmp_path, monkeypatch, message_type):
    """An authorized bot's attachment queues behind a machine turn; only the person's media preempts."""
    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, agent)

    attachment = tmp_path / 'bot-media.bin'
    attachment.write_bytes(b'bot attachment')
    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-bot-media', message_type=message_type, source_is_bot=True,
        wait_for_busy=False, attachment=attachment,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-bot-media', 'queued')]
    from gateway.session_envelope import restore_native
    restored = restore_native(rows[0]['payload'])
    assert restored.media_urls and restored.media_urls[0].endswith(attachment.name)
    assert interrupts == [] and steers == [], (interrupts, steers)
    assert not any('Interrupting' in str(x) for x in sent), sent


@pytest.mark.asyncio
@pytest.mark.parametrize('flavor', ['internal', 'no-gateway-control', 'heartbeat'])
@pytest.mark.parametrize('message_type', [MessageType.DOCUMENT, MessageType.VOICE, MessageType.PHOTO])
async def test_machine_origin_attachment_behind_machine_turn_never_preempts(tmp_path, monkeypatch, flavor, message_type):
    """A cron, relay or heartbeat attachment is not the person speaking: it queues, nothing is cut."""
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda source: 'queue')
    attachment = tmp_path / 'report.bin'
    attachment.write_bytes(b'machine attachment')
    flags = {'internal': {'internal': True}, 'no-gateway-control': {'allow_gateway_control': False},
             'heartbeat': {}}[flavor]
    try:
        _goal_turn(runner, source, turn, agent)
        event = MessageEvent(text='', source=source, message_id='h-machine-media', reply_expected=False,
                             message_type=message_type, media_urls=[str(attachment)],
                             media_types=['application/octet-stream'], **flags)
        if flavor == 'heartbeat':
            event._heartbeat_session_id = 'hb-1'
        task = asyncio.create_task(runner._hm_admit_to_fifo(
            authority, event, source, runner._session_key_for_source(source), True,
        ))
        if flavor == 'internal':
            # Native admission refuses an internal event outright: no row carries it, nothing is cut.
            assert await asyncio.wait_for(task, 10) == (True, None)
            assert _admitted(authority) == []
            assert agent.interrupts == [] and agent.steers == []
            assert not any('Interrupting' in str(x) for x in sent), sent
            return
        from tests.waiting import async_wait_until
        await async_wait_until(lambda: _admitted(authority), timeout=10, what='the machine media admitted')
        rows = _admitted(authority)
        assert [(row['request_id'], row['status']) for row in rows] == [('h-machine-media', 'queued')]
        from gateway.session_envelope import restore_native
        restored = restore_native(rows[0]['payload'])
        assert restored.media_urls and restored.media_urls[0].endswith(attachment.name)
        if not task.done():
            task.cancel()
        assert agent.interrupts == [] and agent.steers == []
        assert not any('Interrupting' in str(x) for x in sent), sent
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('message_type', [MessageType.VOICE, MessageType.PHOTO, MessageType.DOCUMENT])
async def test_persons_media_behind_another_users_turn_never_preempts(tmp_path, monkeypatch, message_type):
    """Another person's own turn is theirs: media from a different user queues behind it silently."""
    import dataclasses

    def opener(runner, source, turn, agent):
        other = dataclasses.replace(source, user_id='15559990000@s.whatsapp.net')
        turn.event = MessageEvent(text='do the thing', source=other, message_id='t-other', reply_expected=True)

    attachment = tmp_path / 'note.bin'
    attachment.write_bytes(b'person media')
    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-other-user', message_type=message_type, wait_for_busy=False,
        attachment=attachment,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-other-user', 'queued')]
    assert steers == [] and interrupts == [], (steers, interrupts)
    assert not any('Interrupting' in str(x) for x in sent), sent


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['queue', 'steer'])
async def test_queued_voice_note_behind_machine_turn_is_transcribed_once_after_delayed_prep(tmp_path, monkeypatch, mode):
    """The real FIFO drain restores and delivers the queued voice note exactly once."""
    from gateway.run_inbound_transcription import _HANDED_OFF
    from tests.waiting import async_wait_until

    calls, delivered = [], []
    preparation_started, release_preparation = asyncio.Event(), asyncio.Event()

    def transcribe_audio(path, model=None, source=None):
        calls.append(path)
        return {'success': True, 'transcript': 'queued words', 'provider': 'fake'}

    monkeypatch.setattr('speech.transcription.transcriber.transcribe_audio', transcribe_audio)
    _HANDED_OFF.clear()
    runner, authority, source, agent, sent, turn = await _setup(
        tmp_path, monkeypatch, mode, run_drain=True,
    )
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda source: 'queue')
    monkeypatch.setattr(runner, '_should_echo_stt_transcripts', lambda: False)
    original_preparer = runner._prepare_profile_scoped_inbound_message_text

    prepared = []

    async def held_preparer(**kwargs):
        prepared.append(kwargs['event'].message_id)
        preparation_started.set()
        await release_preparation.wait()
        return await original_preparer(**kwargs)

    monkeypatch.setattr(runner, '_prepare_profile_scoped_inbound_message_text', held_preparer)

    async def fake_run_agent(**kwargs):
        delivered.append(kwargs['inbound_message_id'])
        return {'final_response': 'queued reply', 'messages': [], 'api_calls': 0}

    monkeypatch.setattr(runner, '_run_agent', fake_run_agent)
    _goal_turn(runner, source, turn, agent)
    clip = tmp_path / 'note.ogg'
    clip.write_bytes(b'OggS queued behind a machine turn')
    task = None
    try:
        event = MessageEvent(text='', message_type=MessageType.VOICE, source=source, message_id='v-fifo',
                             reply_expected=True, media_urls=[str(clip)], media_types=['audio/ogg'])
        task = asyncio.ensure_future(runner._hm_admit_to_fifo(
            authority, event, source, runner._session_key_for_source(source), True))
        await async_wait_until(lambda: _admitted(authority), timeout=10, what='the voice note admitted')
        await async_wait_until(lambda: agent.interrupts, timeout=10, what='the machine turn cut')
        runner._release_running_agent_state(runner._session_key_for_source(source))
        await asyncio.wait_for(preparation_started.wait(), 10)
        release_preparation.set()
        await asyncio.wait_for(asyncio.shield(task), 10)
        assert prepared == ['v-fifo'], prepared
        assert delivered == ['v-fifo'], delivered
        assert len(calls) == 1, calls
    finally:
        release_preparation.set()
        if task is not None and not task.done():
            task.cancel()
        authority.persistence.close()


@pytest.mark.asyncio
async def test_steer_mode_preempts_a_pending_machine_turn(tmp_path, monkeypatch):
    """Steer mode cannot steer into an agent that is still starting, so a person's message is
    kept as a queued row and the machine turn yields, never holding the person behind it (#6531)."""
    from gateway.run import _AGENT_PENDING_SENTINEL

    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, _AGENT_PENDING_SENTINEL)

    case = 'steer-mode'
    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-' + case, publish_pending=True, mode='steer',
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-' + case, 'queued')]
    assert steers == []
    assert interrupts == [((None,), {'tool_reason': 'gateway user turn preemption'})], interrupts
    assert len(sent) <= 1 and not any('Queued for the next turn' in str(x) for x in sent), sent


class _RedirectableAgent(_RunningAgent):
    _executing_tools = False
    _turn_user_intervened = False
    _interrupt_requested = False
    _supports_active_turn_redirect = True

    def __init__(self):
        super().__init__()
        self.redirects = []

    def redirect(self, text, *, on_delivered=None, human=True):
        self.redirects.append(text)
        if on_delivered is not None:
            on_delivered()
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize('origin', ['bot', 'relay', 'notification'])
@pytest.mark.parametrize('mode', ['queue', 'steer'])
async def test_adapter_never_injects_machine_voice(tmp_path, monkeypatch, origin, mode):
    runner, authority, source, _, _, _ = await _setup(tmp_path, monkeypatch, mode)
    source.is_bot = origin == 'bot'
    source.delivered_via_upstream_relay = origin == 'relay'
    key = runner._session_key_for_source(source)
    agent = _RedirectableAgent()
    _goal_turn(runner, source, runner._session_state(key).turn, agent)
    event = MessageEvent(text='', message_type=MessageType.VOICE, source=source,
                         media_urls=['note.ogg'], media_types=['audio/ogg'], reply_expected=True)
    if origin == 'notification':
        event.metadata = {'notification_origin': 'cron_delivery'}

    async def transcribe(*args, **kwargs):
        return 'speech', ['speech']

    queued = []
    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', transcribe)
    monkeypatch.setattr(runner, '_queue_or_replace_pending_event', lambda key, item: queued.append(item))
    try:
        assert await runner._handle_active_session_busy_message(event, key)
        assert not agent.redirects and not agent.steers and not agent.interrupts
        assert queued == [event] and event.media_urls == ['note.ogg']
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['queue', 'steer'])
@pytest.mark.parametrize('path', ['adapter', 'priority'])
@pytest.mark.parametrize('owner', ['automation', 'human', 'grace', 'setup'])
async def test_classic_voice_capacity_refused(tmp_path, monkeypatch, mode, path, owner):
    from gateway.session_ingress import QUEUE_FULL_REPLY
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, mode)
    from gateway.run import _AGENT_PENDING_SENTINEL
    if owner == 'automation':
        _goal_turn(runner, source, turn, agent)
    if owner == 'setup':
        turn.agent = _AGENT_PENDING_SENTINEL
    if owner == 'grace':
        monkeypatch.setattr(runner, '_hm_in_telegram_grace', lambda *args: True)

    async def partial(*args, **kwargs):
        return 'partial', ['partial']

    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', partial)
    key = runner._session_key_for_source(source)
    adapter = runner._delivery_adapter_for(source)
    older = MessageEvent(text='first', source=source, reply_expected=True)
    adapter._pending_messages[key] = older
    monkeypatch.setattr(runner, '_BUSY_QUEUE_MAX_PENDING', 1)
    event = MessageEvent(text='caption', message_type=MessageType.VOICE, source=source,
                         media_urls=['a.ogg', 'b.ogg'], media_types=['audio/ogg'] * 2, reply_expected=True)
    try:
        if path == 'adapter':
            assert await runner._handle_active_session_busy_message(event, key)
            assert sent == [QUEUE_FULL_REPLY]
        else:
            assert await runner._hm_handle_running_session_message(event, source, key) == QUEUE_FULL_REPLY
        assert not event._gateway_accepted and adapter._pending_messages[key] is older
        assert not agent.steers and not agent.interrupts
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['queue', 'steer'])
async def test_machine_voice_keeps_envelope_before_takeover(tmp_path, monkeypatch, mode):
    runner, authority, source, _, _, turn = await _setup(tmp_path, monkeypatch, mode)
    agent = _RedirectableAgent()
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    adapter = runner._delivery_adapter_for(source)
    first, second = [MessageEvent(text='caption', message_type=MessageType.VOICE, source=source,
                                  media_urls=[name], media_types=['audio/ogg'], message_id=name,
                                  reply_expected=True) for name in ('a.ogg', 'b.ogg')]
    started, release = asyncio.Event(), asyncio.Event()

    async def transcribe(*args, **kwargs):
        started.set()
        await release.wait()
        return 'speech', ['speech']

    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', transcribe)
    try:
        task = asyncio.create_task(runner._handle_active_session_busy_message(first, key))
        await asyncio.wait_for(started.wait(), 3)
        assert adapter._pending_messages.get(key) is first
        agent._turn_user_intervened = True
        if mode == 'queue':
            assert await runner._handle_active_session_busy_message(second, key)
            assert runner._overflow_queue(key) == [second]
        assert not agent.redirects and not agent.steers
        assert first.media_urls == ['a.ogg'] and first.message_id == 'a.ogg'
    finally:
        release.set()
        await task
        await asyncio.gather(*getattr(runner, '_background_tasks', ()))
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['adapter', 'priority'])
async def test_classic_recording_during_machine_setup(tmp_path, monkeypatch, path):
    from gateway.run import _AGENT_PENDING_SENTINEL
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    key = runner._session_key_for_source(source)
    _goal_turn(runner, source, turn, _AGENT_PENDING_SENTINEL)
    turn.agent_published_event = asyncio.Event()
    turn.turn_ended_event = asyncio.Event()
    voice = MessageEvent(text='', source=source, message_type=MessageType.VOICE,
                         media_urls=['a.ogg'], media_types=['audio/ogg'])
    tasks = []
    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    try:
        if path == 'adapter':
            assert await runner._handle_active_session_busy_message(voice, key)
        else:
            assert await runner._hm_handle_running_session_message(voice, source, key) is None
        assert runner._delivery_adapter_for(source)._pending_messages[key] is voice
        turn.publish_agent(agent, None, runner._current_session_run_generation(key))
        await asyncio.gather(*tasks)
        assert len(agent.interrupts) == 1 and not sent
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_shutdown_during_captionless_drain(tmp_path, monkeypatch):
    import json
    from gateway.session_identity import replace_source
    runner, authority, source, _, _, turn = await _setup(tmp_path, monkeypatch, 'queue')
    key = runner._session_key_for_source(source)
    adapter = runner._delivery_adapter_for(source)
    voice = MessageEvent(text='', source=replace_source(source, user_id='other'), message_id='note',
                         message_type=MessageType.VOICE, media_urls=['a.ogg'], media_types=['audio/ogg'])
    adapter._pending_messages[key] = voice

    async def transcribe(*args, **kwargs):
        runner._draining = True
        return 'speech', ['speech']

    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', transcribe)
    monkeypatch.setattr(runner, '_is_shared_session_source', lambda _: True)
    monkeypatch.setattr('gateway.shutdown_flush._get_flush_dir', lambda: tmp_path)
    try:
        assert await runner._run_agent_drain_pending({'interrupted': True}, adapter, source, key) == (None, None)
        spool, = tmp_path.glob('pending-*.json')
        data = json.loads(spool.read_text())['data']
        assert data['source_user_id'] == 'other' and data['message_id'] == 'note'
        assert data['media_urls'] == ['a.ogg'] and data['message_type'] == MessageType.VOICE.value
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['authority', 'adapter', 'priority'])
@pytest.mark.parametrize('arrival', ['voice', 'text_before_drain', 'text_after_clear', 'natural'])
async def test_input_during_machine_settlement(tmp_path, monkeypatch, path, arrival):
    from agent.interrupt_control import InterruptControlMixin

    import threading

    class Agent(InterruptControlMixin, _RunningAgent):
        quiet_mode = True
        _active_children_lock = threading.Lock()
        _active_children = ()
        _execution_thread_id = None
        _interrupt_requested = False

    runner, authority, source, _, _, turn = await _setup(tmp_path, monkeypatch, 'steer')
    agent = Agent()
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    adapter = runner._delivery_adapter_for(source)
    if arrival == 'natural':
        from gateway.turn_context import TurnContext
        turn.ctx = TurnContext(session_key=key, source=source, session_id='session', history=[])
        monkeypatch.setattr(runner, '_agent_has_active_subagents', lambda _: True)
    first, second = [MessageEvent(text='', message_type=MessageType.VOICE, source=source,
                                  media_urls=[name], media_types=['audio/ogg'], message_id=name)
                     for name in ('a.ogg', 'b.ogg')]

    async def transcribe(*args, **kwargs):
        return 'speech', ['speech']

    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', transcribe)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    tasks = []
    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    try:
        if arrival != 'voice':
            second = MessageEvent(text='next', source=source, message_id='next')
        if path == 'authority':
            clip = tmp_path / 'a.ogg'
            clip.write_bytes(b'OggS')
            first.media_urls = [str(clip)]
            monkeypatch.setattr(runner, '_prefetch_admitted_voice', lambda *args: None)
            await _commit_busy(runner, authority, first, source, key)
        else:
            assert await runner._handle_active_session_busy_message(first, key)
        await asyncio.gather(*tasks)
        assert agent._interrupt_requested == (arrival != 'natural')
        if arrival not in ('text_before_drain', 'natural'):
            assert agent._drain_leftover_steer() is None
            agent.clear_interrupt()
            assert agent._turn_user_intervened and not agent._interrupt_requested
        if path == 'authority':
            assert not await runner._hm_busy_preempt(second, source, key)
        else:
            if path == 'priority':
                await runner._hm_handle_running_session_message(second, source, key)
            else:
                assert await runner._handle_active_session_busy_message(second, key)
            assert adapter._pending_messages[key] is first and runner._overflow_queue(key) == [second]
            if arrival in ('text_after_clear', 'natural'):
                result = {'interrupted': arrival != 'natural'}
                if arrival == 'natural':
                    turn.ctx.result_holder[0] = result
                third = MessageEvent(text='last', source=source, message_id='last')

                async def during_drain(event, *args, **kwargs):
                    assert event is first and adapter._pending_messages[key] is second
                    if path == 'priority':
                        await runner._hm_handle_running_session_message(third, source, key)
                    else:
                        assert await runner._handle_active_session_busy_message(third, key)
                    return 'speech', ['speech']

                monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', during_drain)
                assert await runner._run_agent_drain_pending(
                    result, adapter, source, key) == (first, 'speech')
                assert adapter._pending_messages[key] is second and runner._overflow_queue(key) == [third]
        assert not agent._drain_leftover_steer()
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['queue', 'steer'])
@pytest.mark.parametrize('path', ['adapter', 'priority', 'authority'])
async def test_text_waits_behind_machine_media(tmp_path, monkeypatch, mode, path):
    runner, authority, source, _, _, turn = await _setup(tmp_path, monkeypatch, mode)
    agent = _RedirectableAgent()
    agent._executing_tools = True
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    first = MessageEvent(text='', source=source, message_type=MessageType.VOICE,
                         media_urls=['a.ogg'], media_types=['audio/ogg'])
    second = MessageEvent(text='next', source=source)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    tasks = []
    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    try:
        clip = tmp_path / 'a.ogg'
        clip.write_bytes(b'OggS')
        first.media_urls = [str(clip)]
        monkeypatch.setattr(runner, '_prefetch_admitted_voice', lambda *args: None)
        for event, mid in ((first, 'recording'), (second, 'next')):
            event.message_id = mid
            if path == 'authority':
                await _commit_busy(runner, authority, event, source, key)
            elif path == 'priority':
                await runner._hm_handle_running_session_message(event, source, key)
            else:
                assert await runner._handle_active_session_busy_message(event, key)
            await asyncio.sleep(0)
        assert not agent.steers and not agent.redirects and not agent.interrupts
        if path == 'authority':
            assert [row['request_id'] for row in _admitted(authority)] == ['recording', 'next']
        else:
            assert runner._overflow_queue(key) == [second]
    finally:
        agent._executing_tools = False
        await asyncio.gather(*tasks)
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['priority', 'adapter'])
async def test_text_after_grace_yields_behind_voice(tmp_path, monkeypatch, path):
    runner, authority, source, agent, _, _ = await _setup(tmp_path, monkeypatch, 'steer')
    adapter = runner._delivery_adapter_for(source)
    source.platform = Platform.TELEGRAM
    source.user_id = '12345'
    monkeypatch.setenv('TELEGRAM_ALLOWED_USERS', source.user_id)
    runner.adapters[Platform.TELEGRAM] = adapter
    key = runner._session_key_for_source(source)
    turn = runner._session_state(key).turn
    _goal_turn(runner, source, turn, agent)
    voice = MessageEvent(text='', source=source, message_type=MessageType.VOICE,
                         media_urls=['a.ogg'], media_types=['audio/ogg'], raw_message=object())
    text = MessageEvent(text='next', source=source, raw_message=object())
    turn.started_ts = voice.timestamp.timestamp() - 1
    text.timestamp = text.timestamp.fromtimestamp(turn.started_ts + 5, tz=text.timestamp.tzinfo)
    tasks = []
    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    try:
        await runner._hm_handle_running_session_message(voice, source, key)
        await asyncio.gather(*tasks)
        assert not agent.interrupts and adapter._pending_messages[key] is voice
        agent._executing_tools = True
        if path == 'priority':
            await runner._hm_handle_running_session_message(text, source, key)
        else:
            assert await runner._handle_active_session_busy_message(text, key)
        await asyncio.sleep(0)
        assert not agent.steers and not agent.interrupts
        assert adapter._pending_messages[key] is voice and runner._overflow_queue(key) == [text]
    finally:
        agent._executing_tools = False
        await asyncio.gather(*tasks)
        runner.session_store.close_all_db_handles()
    assert len(agent.interrupts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('followup', [True, False])
@pytest.mark.parametrize('mode', ['steer', 'queue'])
async def test_priority_photo_yields_after_tools(tmp_path, monkeypatch, followup, mode):
    runner, authority, source, agent, _, turn = await _setup(tmp_path, monkeypatch, mode)
    _goal_turn(runner, source, turn, agent)
    agent._executing_tools = True
    key = runner._session_key_for_source(source)
    photo = MessageEvent(text='caption', source=source, message_type=MessageType.PHOTO,
                         media_urls=['a.jpg'], media_types=['image/jpeg'])
    tasks = []
    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    try:
        await runner._hm_handle_running_session_message(photo, source, key)
        if followup:
            await runner._hm_handle_running_session_message(MessageEvent(text='next', source=source), source, key)
        await asyncio.sleep(0)
        assert not agent.steers and not agent.interrupts
    finally:
        agent._executing_tools = False
        await asyncio.gather(*tasks)
        runner.session_store.close_all_db_handles()
    assert len(agent.interrupts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('full', [True, False])
@pytest.mark.parametrize('machine', [True, False])
async def test_photo_burst_ends_at_queued_voice(tmp_path, monkeypatch, full, machine):
    from gateway.session_ingress import QUEUE_FULL_REPLY
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    if machine:
        _goal_turn(runner, source, turn, agent)
    else:
        turn.event.reply_expected = True
    agent._executing_tools = True
    key = runner._session_key_for_source(source)
    photo = MessageEvent(text='photo', source=source, message_type=MessageType.PHOTO,
                         media_urls=['a.jpg'], media_types=['image/jpeg'])
    voice = MessageEvent(text='', source=source, message_type=MessageType.VOICE,
                         media_urls=['b.ogg'], media_types=['audio/ogg'])
    text = MessageEvent(text='after voice', source=source, reply_expected=True)
    if not machine:
        text = MessageEvent(text='after voice', source=source, message_type=MessageType.PHOTO,
                            media_urls=['c.jpg'], media_types=['image/jpeg'], reply_expected=True)
    tasks = []
    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    monkeypatch.setattr(runner, '_BUSY_QUEUE_MAX_PENDING', 2 if full else 3)
    try:
        for event in (photo, voice, text):
            sent.clear()
            assert await runner._handle_active_session_busy_message(event, key)
        assert photo.text == 'photo'
        assert runner._overflow_queue(key) == ([voice] if full else [voice, text])
        assert sent == ([QUEUE_FULL_REPLY] if full else [])
    finally:
        agent._executing_tools = False
        await asyncio.gather(*tasks)
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', ['compression', 'consume', 'handoff', 'ack', 'none'])
async def test_partial_voice_stop_before_fifo(tmp_path, monkeypatch, stop):
    runner, authority, source, agent, sent, _ = await _setup(tmp_path, monkeypatch, 'steer')
    key = runner._session_key_for_source(source)
    event = MessageEvent(text='caption', message_type=MessageType.VOICE, source=source,
                         media_urls=['a.ogg', 'b.ogg'], media_types=['audio/ogg'] * 2, reply_expected=True)
    admitted = []

    async def partial(*args, **kwargs):
        event.__dict__.update(_gateway_pending_stt_clips={'a.ogg': ('speech', '')})
        return 'speech', ['speech']

    async def compression(*args):
        if stop == 'compression':
            authority.fence_route(key)
        return False

    async def ack(*args):
        sent.append('ack')
        if stop == 'ack':
            authority.fence_route(key)

    async def consume(*args):
        if stop == 'consume':
            authority.fence_route(key)
        return False, None

    def handoff(*args):
        if stop == 'handoff':
            authority.fence_route(key)

    async def admit(owner, message):
        admitted.append(message)

    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', partial)
    monkeypatch.setattr(runner, '_session_has_compression_in_flight', compression)
    monkeypatch.setattr(runner, '_send_busy_ack_reply', ack)
    monkeypatch.setattr(runner, '_hm_post_admission_consume', consume)
    monkeypatch.setattr('gateway.run_inbound_transcription.hand_prepared_voice_to_turn', handoff)
    monkeypatch.setattr('gateway.session_ingress.admit_message', admit)
    try:
        assert await runner._hm_admit_to_fifo(authority, event, source, key, True) == (True, None)
        assert admitted == ([event] if stop == 'none' else [])
        assert sent == ([] if stop == 'compression' else ['ack'])
        assert not agent.steers and not agent.interrupts
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('classic', [True, False])
async def test_cancelled_recording_does_not_end_machine_work(tmp_path, monkeypatch, classic):
    from gateway.session_contract import SessionActor, SessionRef
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    voice = tmp_path / 'note.ogg'
    voice.write_bytes(b'OggS')
    event = MessageEvent(text='', source=source, message_type=MessageType.VOICE, message_id='cancel',
                         media_urls=[str(voice)], media_types=['audio/ogg'], reply_expected=True)
    agent._executing_tools = True
    waiting = asyncio.Event()
    tasks = []

    async def probe(*args):
        waiting.set()
        return False

    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    monkeypatch.setattr(runner, '_session_has_compression_in_flight', probe)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    monkeypatch.setattr(runner, '_prefetch_admitted_voice', lambda *args: None)
    try:
        if classic:
            assert await runner._handle_active_session_busy_message(event, key)
            await asyncio.wait_for(waiting.wait(), 5)
            assert runner._delivery_adapter_for(source)._pending_messages.pop(key) is event
        else:
            delivery = asyncio.create_task(runner._hm_admit_to_fifo(authority, event, source, key, True))
            await asyncio.wait_for(waiting.wait(), 5)
            row, = _admitted(authority)
            actor = SessionActor('human', 'default', frozenset({'session:submit', 'session:control'}), 'cli')
            ref = SessionRef('default', next(iter(authority.sessions)))
            await authority.cancel_queued(actor, ref, row['admission_id'])
            await asyncio.wait_for(delivery, 5)
        agent._executing_tools = False
        await asyncio.gather(*tasks)
        assert not agent.interrupts and not sent
    finally:
        agent._executing_tools = False
        await asyncio.gather(*tasks)
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('full', [False, True])
@pytest.mark.parametrize('setup', [False, True])
async def test_priority_burst_boundary(tmp_path, monkeypatch, full, setup):
    from gateway.run import _AGENT_PENDING_SENTINEL
    from gateway.session_ingress import QUEUE_FULL_REPLY
    runner, authority, source, _, _, turn = await _setup(tmp_path, monkeypatch, 'queue')
    turn.event.reply_expected = True
    if setup:
        turn.agent = _AGENT_PENDING_SENTINEL
    key = runner._session_key_for_source(source)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    monkeypatch.setattr(runner, '_BUSY_QUEUE_MAX_PENDING', 2 if full else 3)
    photo = MessageEvent(text='photo', source=source, message_type=MessageType.PHOTO,
                         media_urls=['a.jpg'], media_types=['image/jpeg'])
    voice = MessageEvent(text='', source=source, message_type=MessageType.VOICE,
                         media_urls=['b.ogg'], media_types=['audio/ogg'])
    last = MessageEvent(text='after', source=source, reply_expected=True)
    if not setup:
        last.message_type, last.media_urls, last.media_types = MessageType.PHOTO, ['c.jpg'], ['image/jpeg']
    try:
        for event in (photo, voice, last):
            reply = await runner._hm_handle_running_session_message(event, source, key)
        assert (reply == QUEUE_FULL_REPLY) == full
        assert photo.text == 'photo' and photo.media_urls == ['a.jpg']
        assert runner._overflow_queue(key) == ([voice] if full else [voice, last])
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_locked_viewer_still_yields(tmp_path, monkeypatch, cancel):
    import sqlite3
    from gateway.session_contract import SessionActor, SessionRef
    runner, authority, source, agent, _, turn = await _setup(tmp_path, monkeypatch, 'queue')
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    tasks = []
    monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
    publish = authority._publish_pending

    def locked(ref):
        monkeypatch.setattr(authority, '_publish_pending', publish)
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(authority, '_publish_pending', locked)
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda _: 'queue')
    try:
        event = MessageEvent(text='hello', source=source, message_id='lock', reply_expected=True)
        await _commit_busy(runner, authority, event, source, key)
        row, = _admitted(authority)
        if cancel:
            actor = SessionActor('human', 'default', frozenset({'session:submit', 'session:control'}), 'cli')
            ref = SessionRef('default', next(iter(authority.sessions)))
            await authority.cancel_queued(actor, ref, row['admission_id'])
        while tasks:
            await asyncio.wait_for(tasks.pop(0), 5)
        assert len(agent.interrupts) == int(not cancel)
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['queue', 'steer'])
async def test_priority_text_refused_after_voice_overflow(tmp_path, monkeypatch, mode):
    from gateway.session_ingress import QUEUE_FULL_REPLY
    runner, authority, source, agent, _, turn = await _setup(tmp_path, monkeypatch, mode)
    turn.event.reply_expected = True
    key = runner._session_key_for_source(source)
    monkeypatch.setattr(agent, 'steer', lambda *args, **kwargs: False)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    monkeypatch.setattr(runner, '_BUSY_QUEUE_MAX_PENDING', 2)
    photo = MessageEvent(text='photo', source=source, message_type=MessageType.PHOTO,
                         media_urls=['a.jpg'], media_types=['image/jpeg'])
    voice = MessageEvent(text='', source=source, message_type=MessageType.VOICE,
                         media_urls=['b.ogg'], media_types=['audio/ogg'])
    try:
        for event in (photo, voice):
            assert runner._queue_or_replace_pending_event(key, event)
        text = MessageEvent(text='after voice', source=source, reply_expected=True)
        assert await runner._hm_handle_running_session_message(text, source, key) == QUEUE_FULL_REPLY
        assert photo.text == 'photo' and runner._overflow_queue(key) == [voice]
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('late', [False, True])
async def test_cancel_during_voice_prefetch(tmp_path, monkeypatch, late):
    from copy import copy
    from gateway.session_contract import SessionActor, SessionRef
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    voice = tmp_path / 'note.ogg'
    voice.write_bytes(b'OggS')
    event = MessageEvent(text='', source=source, message_type=MessageType.VOICE, message_id='cancel',
                         media_urls=[str(voice)], media_types=['audio/ogg'], reply_expected=True)
    started, release = asyncio.Event(), asyncio.Event()
    agent._executing_tools = True
    tasks = []

    async def transcribe(*args):
        started.set()
        await release.wait()
        return 'speech', ['speech']

    monkeypatch.setattr(runner, '_retain_background_task', lambda task: tasks.append(task) or task)
    monkeypatch.setattr(runner, '_transcribe_pending_audio_event_once', transcribe)
    monkeypatch.setattr(runner, '_should_echo_stt_transcripts', lambda: True)
    delivery = asyncio.create_task(runner._hm_authority_admission(event, source, key, False))
    try:
        await asyncio.wait_for(started.wait(), 5)
        row, = _admitted(authority)
        actor = SessionActor('human', 'default', frozenset({'session:submit', 'session:control'}), 'cli')
        ref = SessionRef('default', next(iter(authority.sessions)))
        await authority.cancel_queued(actor, ref, row['admission_id'])
        await asyncio.wait_for(delivery, 5)
        if late:
            # The ordered worker read the queued row before cancellation settled on the loop.
            authority._admitted(ref, copy(event), row)
        agent._executing_tools = False
        release.set()
        await asyncio.gather(*tasks)
        assert not agent.interrupts
        assert not sent
    finally:
        release.set()
        agent._executing_tools = False
        delivery.cancel()
        await asyncio.gather(delivery, *tasks, return_exceptions=True)
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_cancel_settled_after_delivery_returns_still_fences_echo(tmp_path, monkeypatch):
    """The cancel commits while the delivery caller is still reading its row, so the caller sees it
    terminal and returns before ``_settle_cancelled`` runs (seen under CI load). The recording's
    queued echo must still be fenced."""
    from gateway.session_contract import SessionRef
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    voice = tmp_path / 'note.ogg'
    voice.write_bytes(b'OggS')
    event = MessageEvent(text='', source=source, message_type=MessageType.VOICE, message_id='late-settle',
                         media_urls=[str(voice)], media_types=['audio/ogg'], reply_expected=True)
    release = asyncio.Event()
    agent._executing_tools = True
    tasks = []

    async def transcribe(*args):
        await release.wait()
        return 'speech', ['speech']

    admissions = authority.persistence.admissions
    read = admissions.get
    owed = []

    def cancel_then_read(*, admission_id):
        if not owed and admission_id in authority.native_waiters:
            authority.cancel_obligations[admission_id] = None
            row = admissions.cancel(epoch=authority.epoch, admission_id=admission_id)
            assert (row.status, row.outcome) == ('terminal', 'cancelled')
            owed.append(admission_id)
        return read(admission_id=admission_id)

    monkeypatch.setattr(runner, '_retain_background_task', lambda task: tasks.append(task) or task)
    monkeypatch.setattr(runner, '_transcribe_pending_audio_event_once', transcribe)
    monkeypatch.setattr(runner, '_should_echo_stt_transcripts', lambda: True)
    monkeypatch.setattr(admissions, 'get', cancel_then_read)
    try:
        assert await asyncio.wait_for(runner._hm_authority_admission(event, source, key, False), 5) == (True, None)
        admission_id, = owed
        authority._settle_cancelled(SessionRef('default', next(iter(authority.sessions))), admission_id)
        agent._executing_tools = False
        release.set()
        await asyncio.gather(*tasks)
        assert not agent.interrupts
        assert not sent
    finally:
        release.set()
        agent._executing_tools = False
        await asyncio.gather(*tasks, return_exceptions=True)
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_stop_before_native_admission_task_starts(tmp_path, monkeypatch):
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    event = MessageEvent(text='voice', source=source, message_type=MessageType.VOICE,
                         media_urls=['note.ogg'], media_types=['audio/ogg'])

    async def consume(*args):
        asyncio.get_running_loop().call_soon(authority.fence_route, key)
        return False, None

    monkeypatch.setattr(runner, '_hm_post_admission_consume', consume)
    entered = []

    async def capture(*args):
        entered.append(event)
        raise AssertionError('cancelled recording reached native capture')

    monkeypatch.setattr(authority, '_admit_native', capture)
    try:
        assert await runner._hm_admit_to_fifo(authority, event, source, key, True) == (True, None)
        assert not entered and not sent
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('reverse', [True, False])
@pytest.mark.parametrize('full', [True, False])
async def test_voice_never_joins_photo_burst(tmp_path, monkeypatch, reverse, full):
    runner, authority, source, _, _, _ = await _setup(tmp_path, monkeypatch, 'queue')
    key = runner._session_key_for_source(source)
    photo = MessageEvent(text='', source=source, message_type=MessageType.PHOTO,
                         media_urls=['a.jpg'], media_types=['image/jpeg'])
    voice = MessageEvent(text='caption', source=source, message_type=MessageType.TEXT,
                         media_urls=['a.ogg'], media_types=['audio/ogg'])
    head, last = (voice, photo) if reverse else (photo, voice)
    older = MessageEvent(text='older', source=source, message_type=MessageType.VOICE)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    monkeypatch.setattr(runner, '_BUSY_QUEUE_MAX_PENDING', 2 if full else 3)
    try:
        assert runner._queue_or_replace_pending_event(key, head)
        assert runner._queue_or_replace_pending_event(key, older)
        assert runner._queue_or_replace_pending_event(key, last) is not full
        assert runner._overflow_queue(key) == ([older] if full else [older, last])
        assert voice.media_urls == ['a.ogg'] and photo.media_urls == ['a.jpg']
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('race', ['interrupted', 'caption', 'successor', 'replacement', 'generation', 'stop'])
@pytest.mark.parametrize('path', ['adapter', 'authority'])
async def test_voice_steer_ownership(tmp_path, monkeypatch, race, path):
    runner, authority, source, agent, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')
    key = runner._session_key_for_source(source)
    if race == 'interrupted':
        _goal_turn(runner, source, turn, agent)
        agent._turn_user_intervened = agent._interrupt_requested = True
    text = '[relay from=agent:other receipt=r1] continue this' if race == 'caption' else ''
    event = MessageEvent(text=text, message_type=MessageType.VOICE, source=source, message_id='second',
                         media_urls=['second.ogg'], media_types=['audio/ogg'])

    async def transcribe(*args):
        if race == 'successor':
            turn.event = MessageEvent(text='next', source=source, message_id='next')
        if race == 'replacement':
            turn.agent = _RunningAgent()
        if race == 'generation':
            runner._begin_session_run_generation(key)
        if race == 'stop':
            authority.fence_route(key)
        return 'speech', ['speech']

    monkeypatch.setattr(runner, '_transcribe_pending_audio_event_once', transcribe)
    monkeypatch.setattr(runner, '_prefetch_queued_voice_transcript', lambda *args: None)
    try:
        if path == 'adapter':
            assert await runner._handle_active_session_busy_message(event, key)
            pending = runner._delivery_adapter_for(source)._pending_messages.get(key)
            assert pending is (None if race == 'stop' else event)
        else:
            assert await runner._hm_busy_preempt(event, source, key) == (race == 'stop')
        assert not agent.steers and not agent.interrupts
        if race == 'stop':
            assert not sent
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('stop', [True, False])
async def test_stop_before_voice_echo(tmp_path, monkeypatch, stop):
    runner, authority, source, _, sent, _ = await _setup(tmp_path, monkeypatch, 'queue')
    key = runner._session_key_for_source(source)
    event = MessageEvent(text='', message_type=MessageType.VOICE, source=source, message_id='stop-echo',
                         media_urls=['note.ogg'], media_types=['audio/ogg'])

    async def transcribe(*args):
        event.__dict__.update(_gateway_pending_stt_text='speech', _gateway_pending_stt_transcripts=['speech'])
        if stop:
            authority.fence_route(key)
        return 'speech', ['speech']

    monkeypatch.setattr(runner, '_transcribe_pending_audio_event_once', transcribe)
    monkeypatch.setattr(runner, '_should_echo_stt_transcripts', lambda: True)
    try:
        runner._prefetch_admitted_voice(event)
        restored = MessageEvent(text='', message_type=MessageType.VOICE, source=source, message_id='stop-echo',
                                media_urls=['saved/note.ogg'], media_types=['audio/ogg'])
        await runner._adopt_admitted_voice(restored)
        assert len(sent) == int(not stop)
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('disabled', [True, False])
async def test_failed_voice_marker_follows_durable_copy(tmp_path, monkeypatch, disabled):
    runner, authority, source, *_ = await _setup(tmp_path, monkeypatch, 'steer')
    def voice(path):
        return MessageEvent(text='caption', message_type=MessageType.VOICE, source=source, message_id='v1',
                            media_urls=[str(path)], media_types=['audio/ogg'])

    live, restored = voice(tmp_path / 'note.ogg'), voice(tmp_path / 'saved' / 'note.ogg')
    def marker(path):
        if disabled:
            return f'[The user sent a voice message: {path} (duration: 4s)]'
        return runner._untranscribed_audio_note(path)

    live._gateway_pending_stt_text = marker(live.media_urls[0]) + '\n\ncaption'
    try:
        runner._prefetch_admitted_voice(live)
        await runner._adopt_admitted_voice(restored)
        assert restored._gateway_pending_stt_text == marker(restored.media_urls[0]) + '\n\ncaption'
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('race', ['child', 'successor', 'normal', 'silent', 'tools', 'takeover'])
async def test_voice_admission_precedes_stt_and_rechecks_children(tmp_path, monkeypatch, race):
    runner, authority, source, _, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')
    agent = _RedirectableAgent()
    _goal_turn(runner, source, turn, agent)
    key = runner._session_key_for_source(source)
    if race == 'silent':
        monkeypatch.setenv('HERMES_GATEWAY_BUSY_STEER_ACK_ENABLED', 'false')
    children = []
    probing = asyncio.Event()

    async def compression(*args):
        if race in ('tools', 'takeover') and not probing.is_set():
            agent._executing_tools = True
            probing.set()
        if race == 'child':
            children.append(object())
        elif race == 'successor':
            turn.follow_up_event = runner._synthetic_prompt_event(
                source, 'next goal', reply_expected=False, goal_continuation=True,
                goal_session_id='goal-session', goal_instance=2.0)
        return False

    async def transcribe(*args, **kwargs):
        return 'caption plus speech', ['speech']

    monkeypatch.setattr(runner, '_agent_has_active_subagents', lambda _: bool(children))
    monkeypatch.setattr(runner, '_session_has_compression_in_flight', compression)
    monkeypatch.setattr(runner, '_transcribe_and_echo_pending_voice', transcribe)
    try:
        event = MessageEvent(text='caption', message_type=MessageType.VOICE, source=source,
                             media_urls=['note.ogg'], media_types=['audio/ogg'], reply_expected=True)
        tasks = []
        monkeypatch.setattr(runner, '_retain_background_task', tasks.append)
        assert not await runner._hm_busy_preempt(event, source, key)
        assert not agent.redirects and not agent.steers and not agent.interrupts
        assert event.media_urls == ['note.ogg'] and event.text == 'caption'
        monkeypatch.setattr(runner, '_prefetch_admitted_voice', lambda *args: None)
        authority._start_queued_work(1, event)
        if race in ('tools', 'takeover'):
            await asyncio.wait_for(probing.wait(), 3)
            try:
                assert not agent.interrupts
                agent._turn_user_intervened = race == 'takeover'
            finally:
                agent._executing_tools = False
        await asyncio.gather(*tasks)
        assert len(agent.interrupts) == int(race in ('normal', 'silent', 'tools'))
        if race == 'silent':
            assert not sent
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
@pytest.mark.parametrize('machine', [True, False], ids=['machine-turn', 'persons-turn'])
async def test_steer_mode_redirects_a_live_machine_turn_at_once(tmp_path, monkeypatch, machine):
    """A person's text reaches a live machine turn's model now, not at its next tool boundary (#6531).

    Steer only lands when the running turn's current model call returns and a tool result is
    written, often 30 to 120 s later. Redirect re-issues the in-flight request with the message.
    A person's follow-up to their own turn keeps plain steer.
    """
    runner, authority, source, _agent, sent, turn = await _setup(tmp_path, monkeypatch, 'steer')
    agent = _RedirectableAgent()
    if machine:
        _goal_turn(runner, source, turn, agent)
    else:
        turn.agent = agent
        turn.event = MessageEvent(text='my own question', source=source, message_id='u0', reply_expected=True)
    try:
        event = MessageEvent(text='check now', source=source, message_id='h-live', reply_expected=True)
        key = runner._session_key_for_source(source)
        assert await runner._hm_busy_preempt(event, source, key) is True  # folded into the running turn
        if machine:
            assert len(agent.redirects) == 1 and agent.redirects[0].endswith('check now'), agent.redirects
            assert agent.steers == [] and agent.interrupts == []
        else:
            assert agent.redirects == [] and len(agent.steers) == 1, (agent.redirects, agent.steers)
        assert _admitted(authority) == []  # inside the run, never replayed as its own turn
    finally:
        authority.persistence.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('successor', ['ended', 'successor-turn', 'generation-bump'])
async def test_pending_wait_ending_or_successor_turn_is_never_interrupted(tmp_path, monkeypatch, successor):
    """The machine turn ends during the pending wait, or a successor reuses the slot: nothing is interrupted."""
    from gateway.run import _AGENT_PENDING_SENTINEL

    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, _AGENT_PENDING_SENTINEL)

    async def end_turn(runner, source, turn, agent):
        key = runner._session_key_for_source(source)
        generation = runner._current_session_run_generation(key)
        if successor == 'successor-turn':
            turn.event = MessageEvent(text='next', source=source, message_id='succ', reply_expected=True)
            turn.publish_agent(agent, None, generation)  # the successor's agent, a different opener
        if successor == 'generation-bump':
            # Same opener event and a real publication, but the run generation moved on (/new, /stop).
            turn.publish_agent(agent, None, runner._begin_session_run_generation(key))
        turn.turn_ended_event.set()

    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-' + successor, publish_pending=True, wait_for_busy=False,
        after_admit=end_turn,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-' + successor, 'queued')]
    assert interrupts == [] and steers == []
    assert sent == []


def test_adopt_agent_keeps_a_soft_preemption_but_still_drops_a_stale_stop(tmp_path, monkeypatch):
    """A preemption seen in the publish-to-adopt gap survives; a stale earlier-generation Stop is dropped."""
    from agent.interrupt_control import InterruptControlMixin
    from tests.gateway.test_session_authority_cancel_settlement import _authority

    class Agent(InterruptControlMixin):
        def __init__(self):
            self._interrupt_requested = False
            self._interrupt_message = self._tool_interrupt_reason = self._interrupt_source = None
            self._pending_steer = self._pending_redirect = None

        def clear_interrupt(self, **_):
            self._interrupt_requested = False
            self._interrupt_message = self._tool_interrupt_reason = self._interrupt_source = None

    db, authority = _authority(tmp_path, monkeypatch)
    with db:
        preempted, stale = Agent(), Agent()
        preempted._interrupt_requested, preempted._tool_interrupt_reason = True, 'gateway user turn preemption'
        preempted._interrupt_source = 'system'
        stale._interrupt_requested, stale._tool_interrupt_reason = True, 'explicit stop requested'
        for agent in (preempted, stale):
            authority.delivered_stops['s'] = 1  # a Stop delivered for an earlier generation
            authority.adopt_agent('s', 2, agent)
        assert preempted._interrupt_requested is True
        assert stale._interrupt_requested is False


@pytest.mark.asyncio
async def test_pending_timeout_ack_is_not_sent_once_the_slot_belongs_to_another_turn(tmp_path, monkeypatch):
    """The bound expires after the opener ended and a successor took the slot: no stale queued ack."""
    from gateway.run import _AGENT_PENDING_SENTINEL
    monkeypatch.setattr('gateway.run_turn_lease_wait.lease_wait_max_seconds', lambda: 2.0)  # long enough to swap the slot first

    def opener(runner, source, turn, agent):
        _goal_turn(runner, source, turn, _AGENT_PENDING_SENTINEL)

    async def successor_takes_slot(runner, source, turn, agent):
        turn.event = MessageEvent(text='next', source=source, message_id='succ-ack', reply_expected=True)

    rows, steers, interrupts, sent = await _queued_behind(
        tmp_path, monkeypatch, opener, 'h-stale-ack', publish_pending=True, wait_for_busy=False,
        after_admit=successor_takes_slot,
    )
    assert [(row['request_id'], row['status']) for row in rows] == [('h-stale-ack', 'queued')]
    assert interrupts == [] and steers == [] and sent == []


class _CachedAgent:
    """A cached agent with the real interrupt-state semantics the next turn's first iteration reads."""

    def __init__(self):
        self._interrupt_requested = False
        self._interrupt_message = self._tool_interrupt_reason = self._interrupt_source = None
        self.api_calls = 0

    def interrupt(self, message=None, *, tool_reason=None, **_):
        self._interrupt_message, self._tool_interrupt_reason = message, tool_reason
        self._interrupt_source = 'system'
        self._interrupt_requested = True

    def clear_interrupt(self, **_):
        self._interrupt_requested = False
        self._interrupt_message = self._tool_interrupt_reason = self._interrupt_source = None

    def run_first_iteration(self):
        """agent/turn_iteration_prep.py: an interrupt pending here breaks out with zero API calls."""
        if self._interrupt_requested:
            return False
        self.api_calls += 1
        return True


def _wire_turn(agent, ctx):
    """The gateway's real per-turn adoption of a (cached) agent by the turn owning *ctx*."""
    from gateway.turn_context import TurnContext
    TurnContext.bind_agent_lifetime(ctx, agent)


def _ctx():
    import types
    return types.SimpleNamespace(agent_holder=[None], _worker=None)


def test_preemption_from_a_previous_generation_is_cleared_when_the_next_turn_adopts_the_agent():
    """A preemption left on the cached agent never interrupts the user's next turn."""
    from gateway.run_turn_pending_preemption import stamp_preemption_target

    agent, machine_ctx, user_ctx = _CachedAgent(), _ctx(), _ctx()
    stamp_preemption_target(agent, machine_ctx)
    agent.interrupt(None, tool_reason='gateway user turn preemption')  # aimed at the machine turn
    _wire_turn(agent, user_ctx)  # generation N+1 adopts the same cached agent
    assert agent._interrupt_requested is False
    assert not hasattr(agent, '_gateway_preempt_ctx')
    assert agent.run_first_iteration() is True and agent.api_calls == 1


def test_preemption_aimed_at_the_adopting_turn_is_kept():
    from gateway.run_turn_pending_preemption import stamp_preemption_target

    agent, ctx = _CachedAgent(), _ctx()
    stamp_preemption_target(agent, ctx)
    agent.interrupt(None, tool_reason='gateway user turn preemption')
    _wire_turn(agent, ctx)
    assert agent._interrupt_requested is True
    assert agent._tool_interrupt_reason == 'gateway user turn preemption'
    assert not hasattr(agent, '_gateway_preempt_ctx')


def test_an_unstamped_user_interrupt_survives_adoption():
    agent = _CachedAgent()
    agent.interrupt('stop that', tool_reason='user interrupt')
    agent._interrupt_source = None
    _wire_turn(agent, _ctx())
    assert agent._interrupt_requested is True


@pytest.mark.asyncio
async def test_preemption_after_the_machine_agent_finished_does_not_interrupt_the_next_user_turn(tmp_path, monkeypatch):
    """The finalizer already cleared interrupts but the slot is not yet released: the late preemption is stale."""
    from tests.waiting import async_wait_until

    runner, authority, source, _agent, sent, turn = await _setup(tmp_path, monkeypatch, 'queue')
    monkeypatch.setattr(runner, '_effective_busy_text_mode', lambda source: 'queue')
    monkeypatch.setattr(runner, '_handle_message_with_agent', lambda *a, **k: None)
    finished, machine_ctx = _CachedAgent(), _ctx()
    _goal_turn(runner, source, turn, finished)
    turn.ctx = machine_ctx  # the machine turn finished its run (finalizer cleared interrupts); slot still held
    try:
        event = MessageEvent(text='check now', source=source, message_id='h-late', reply_expected=True)
        task = asyncio.ensure_future(runner._hm_admit_to_fifo(
            authority, event, source, runner._session_key_for_source(source), True,
        ))
        await async_wait_until(lambda: finished._interrupt_requested, timeout=10, what='the late preemption')
        await asyncio.wait_for(asyncio.gather(*getattr(runner, '_background_tasks', ()), return_exceptions=True), 10)
        task.cancel()
        _wire_turn(finished, _ctx())  # the user's queued turn reuses the cached agent
        assert finished._interrupt_requested is False
        assert finished.run_first_iteration() is True and finished.api_calls == 1
    finally:
        runner.session_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_agent_published_generation_is_never_none_for_a_pending_waiter():
    """The cold path matches ``agent_published_generation == holder.generation``; None never matches."""
    import types
    from gateway.run_turn import GatewayTurnMixin
    from gateway.session_state import TurnState

    agent, turn = _CachedAgent(), TurnState()
    state = types.SimpleNamespace(turn=turn)
    runner = types.SimpleNamespace(
        _is_session_run_current=lambda key, generation: True,
        _session_state=lambda key: state,
        _current_session_run_generation=lambda key: 7,
        _draining=False,
    )
    ctx = types.SimpleNamespace(session_key='k', run_generation=None, agent_holder=[agent])
    await GatewayTurnMixin._run_agent_track_agent(runner, ctx)
    assert turn.agent is agent and turn.agent_published_generation == 7
