"""A person's message survives a state.db writer held past its patience (#6594).

The in-process writer mutex refuses before BEGIN (``WriterMutexTimeout``), so nothing committed. The
admission retries the same write instead of failing the turn with "Sorry, I encountered an error.",
tells the chat once that the message is queued, and the message then runs and is answered.
"""
import asyncio

import pytest

from agent.i18n import t
from gateway.platforms.event import MessageEvent
from hermes_state_write import WriterMutexTimeout
from tests.gateway.test_shared_busy_receive_loop import _busy_owner, _statuses
from tests.waiting import async_wait_until


@pytest.mark.asyncio
async def test_admission_commit_refused_by_writer_mutex_still_runs_the_message(monkeypatch):
    from gateway import session_authority
    real_admit = session_authority.admit_session_input
    refusals = []

    def held_writer(*args, **kwargs):
        if len(refusals) < 2:
            refusals.append(kwargs['request_id'])
            raise WriterMutexTimeout('database is locked (in-process state.db writer mutex exceeded write patience)')
        return real_admit(*args, **kwargs)
    monkeypatch.setattr(session_authority, 'admit_session_input', held_writer)

    async def answer():
        return 'ANSWERED'
    authority, adapter, source = await _busy_owner(monkeypatch, {'hello': answer})
    try:
        await adapter.handle_message(MessageEvent(text='hello', source=source, message_id='m1'))
        await async_wait_until(lambda: 'ANSWERED' in adapter.sent and not adapter._background_tasks,
                               timeout=15, what='the message answered')
        assert refusals == ['m1', 'm1']
        assert _statuses(authority) == {'hello': 'terminal'}
        turn_error = t('gateway.notify.turn_error')
        assert not [text for text in adapter.sent if turn_error in text]
        waiting = [text for text in adapter.sent if t('gateway.busy.storage_wait') in text]
        assert len(waiting) == 1, adapter.sent
    finally:
        authority.db.close()
