"""A person's message survives a state.db writer held past its patience (#6594).

The in-process writer mutex refuses before BEGIN (``WriterMutexTimeout``), so nothing committed. The
admission reruns the same write in its worker thread instead of failing the turn with "Sorry, I
encountered an error.", tells the chat once that the message is queued, and the message then runs
once and is answered, even after the ingress caller stopped waiting on it. A writer still held past
the admission's whole retry window gets a plain "not saved" notice for every such message, never the
generic turn error.
"""
import pytest

from agent.i18n import t
from gateway import session_authority
from gateway.platforms.event import MessageEvent
from hermes_state_write import WriterMutexTimeout
from tests.gateway.test_shared_busy_receive_loop import _busy_owner
from tests.waiting import async_wait_until

_LOCKED = 'database is locked (in-process state.db writer mutex exceeded write patience)'


def _refuse(monkeypatch, owner, name, times):
    real, refusals = getattr(owner, name), []

    def held_writer(*args, **kwargs):
        if len(refusals) < times:
            refusals.append(name)
            raise WriterMutexTimeout(_LOCKED)
        return real(*args, **kwargs)
    monkeypatch.setattr(owner, name, held_writer)
    return refusals


def _rows(authority):
    from hermes_state_runtime import list_session_admissions
    return [row for session_id in authority.sessions
            for row in list_session_admissions(authority.db, session_id=session_id, pending_only=False)]


@pytest.fixture
def quick_backoff(monkeypatch):
    monkeypatch.setattr(session_authority, '_ADMIT_RETRY_MIN_S', 0.01)
    monkeypatch.setattr(session_authority, '_ADMIT_RETRY_MAX_S', 0.02)


@pytest.mark.asyncio
async def test_writer_mutex_refusals_still_run_the_message_once(monkeypatch, quick_backoff):
    reserve = _refuse(monkeypatch, session_authority.SessionAuthority, '_reserve_route', 1)
    admit = _refuse(monkeypatch, session_authority, 'admit_session_input', 2)
    runs = []

    async def answer():
        runs.append('hello')
        return 'ANSWERED'
    authority, adapter, source = await _busy_owner(monkeypatch, {'hello': answer})
    deleted = []

    async def delete_message(chat_id, message_id):
        deleted.append(message_id)
        return True
    adapter.delete_message = delete_message
    try:
        await adapter.handle_message(MessageEvent(text='hello', source=source, message_id='m1'))
        await async_wait_until(lambda: 'ANSWERED' in adapter.sent and not adapter._background_tasks
                               and deleted, timeout=15, what='the message answered and its notice deleted')
        assert (reserve, admit) == (['_reserve_route'], ['admit_session_input'] * 2)
        assert runs == ['hello']
        assert adapter.sent.count('ANSWERED') == 1
        assert [(row['request_id'], row['status']) for row in _rows(authority)] == [('m1', 'terminal')]
        assert not [text for text in adapter.sent if t('gateway.notify.turn_error') in text]
        notices = [index for index, text in enumerate(adapter.sent) if t('gateway.busy.storage_wait') in text]
        assert len(notices) == 1, adapter.sent
        assert deleted == [f'sent-{notices[0] + 1}']
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_writer_freed_after_the_caller_stopped_waiting_still_answers_once(monkeypatch, quick_backoff):
    # The ingress caller gives up long before the writer frees: the admission finishes on its own
    # and the drain sends the reply, with no resend.
    monkeypatch.setattr(session_authority, '_ADMIT_CALLER_PATIENCE_S', 0.05)
    admit = _refuse(monkeypatch, session_authority, 'admit_session_input', 15)
    runs = []
    import gateway.session_finite as finite
    real_execute = finite.execute_finite_admission
    authority, adapter, source = await _busy_owner(monkeypatch, {})
    # The real claim path, so the drain itself owes and sends the reply (``deliver_settled``): only
    # the model turn is a stand-in.
    monkeypatch.setattr(finite, 'execute_finite_admission', real_execute)
    runner, ingress = authority.runner, authority.runner._handle_message

    async def handle(event):
        from gateway.session_ingress import executing_admission
        if not executing_admission.get():
            return await ingress(event)
        runs.append(event.text)
        return 'ANSWERED'
    monkeypatch.setattr(runner, '_handle_message', handle)
    try:
        await adapter.handle_message(MessageEvent(text='hello', source=source, message_id='m1'))
        await async_wait_until(lambda: 'ANSWERED' in adapter.sent, timeout=15, what='the late answer')
        assert len(admit) == 15 and runs == ['hello']
        assert adapter.sent.count('ANSWERED') == 1
        assert [(row['request_id'], row['status']) for row in _rows(authority)] == [('m1', 'terminal')]
        assert not [text for text in adapter.sent if t('gateway.notify.turn_error') in text]
        assert not [text for text in adapter.sent if t('gateway.busy.storage_unsaved') in text]
        assert len([text for text in adapter.sent if t('gateway.busy.storage_wait') in text]) == 1
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_writer_held_past_admission_patience_says_not_saved_each_time(monkeypatch, quick_backoff):
    monkeypatch.setattr(session_authority, '_ADMIT_LOCK_PATIENCE_S', 0.05)
    _refuse(monkeypatch, session_authority, 'admit_session_input', 10_000)

    async def answer():
        return 'ANSWERED'
    authority, adapter, source = await _busy_owner(monkeypatch, {'hello': answer, 'again': answer})
    unsaved = t('gateway.busy.storage_unsaved')
    try:
        for text, message_id in (('hello', 'm1'), ('again', 'm2')):
            await adapter.handle_message(MessageEvent(text=text, source=source, message_id=message_id))
            await async_wait_until(lambda: not adapter._background_tasks, timeout=15, what=f'{text} settled')
        assert adapter.sent.count(unsaved) == 2, adapter.sent
        assert 'ANSWERED' not in adapter.sent
        assert not [text for text in adapter.sent if t('gateway.notify.turn_error') in text]
        assert _rows(authority) == []
    finally:
        authority.db.close()


@pytest.mark.asyncio
async def test_lock_after_the_commit_still_runs_the_message(monkeypatch):
    # The row is durable before the viewer refresh reads the queue: a lock there must not report
    # the message unsaved or strand it without a drain.
    published = _refuse(monkeypatch, session_authority.SessionAuthority, '_publish_pending', 1)
    runs = []

    async def answer():
        runs.append('hello')
        return 'ANSWERED'
    authority, adapter, source = await _busy_owner(monkeypatch, {'hello': answer})
    try:
        await adapter.handle_message(MessageEvent(text='hello', source=source, message_id='m1'))
        await async_wait_until(lambda: 'ANSWERED' in adapter.sent and not adapter._background_tasks,
                               timeout=15, what='the answer')
        assert published == ['_publish_pending'] and runs == ['hello']
        assert adapter.sent == ['ANSWERED']
        assert [(row['request_id'], row['status']) for row in _rows(authority)] == [('m1', 'terminal')]
    finally:
        authority.db.close()
