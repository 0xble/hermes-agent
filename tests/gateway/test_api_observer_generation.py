"""Disposable owner/SQLite regression for notification-only API callbacks (upstream #161699)."""
from types import SimpleNamespace

import pytest

from gateway.run_turn_progress import publish_worker_tool_event
from gateway.session_api_turn import admit_api_turn, wire_api_observers
from persistence.core.errors import AuthorityRefusal
from tests.gateway.session_claims import claim
from tests.fixtures.storage_holder import raw_holder


def _claim(api, request_id):
    owner, ref, queued = admit_api_turn(api, session_id='observer-fence', request_id=request_id,
                                       user_message='hello', conversation_history=[])
    live = owner.sessions[ref.session_id]
    row = owner._stamp_claim(ref, live, claim(owner, ref, queued))
    return ref, live, row


def _sinks(seen, *keys):
    def sink(key):
        return lambda *args, **kwargs: seen.append((key, args, kwargs))
    return {key + '_callback': sink(key) for key in keys}


def _callbacks(owner, ref, generation, native):
    agent = SimpleNamespace(**_sinks(native, 'status', 'interim_assistant', 'tool_progress'))
    wire_api_observers(agent, (owner, ref.session_id, generation), True)
    return agent


def _emit(owner, ref, generation, agent):
    args = {'path': 'notes.txt'}
    start = dict(type='tool.start', tool_call_id='call-1', name='read_file', args=args)
    end = dict(start, type='tool.complete', result='notes', is_error=False)
    assert publish_worker_tool_event(owner, ref.session_id, generation, start)
    assert publish_worker_tool_event(owner, ref.session_id, generation, end)
    agent.reasoning_callback('thinking')
    agent.status_callback('running', 'status')
    agent.interim_assistant_callback('commentary', already_streamed=True)
    agent.tool_progress_callback('tool.completed', 'read_file', None, None, is_error=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('observing', [True, False], ids=['api-observers', 'no-api-observer'])
async def test_live_notifications_deliver_without_sqlite(api, owner, monkeypatch, observing):
    ref, live, row = _claim(api, 'first')
    structured, progress, native, viewer = [], [], [], []
    live.event_stream.observers.add(viewer.append)
    if observing:
        owner.api_observers = {row['admission_id']: [
            _sinks(structured, 'tool_start', 'tool_complete', 'reasoning', 'status', 'interim_assistant'),
            _sinks(progress, 'tool_progress'),
        ]}
    agent = _callbacks(owner, ref, row['generation'], native)

    def no_read(*args, **kwargs):
        pytest.fail('progress publication tried to read SQLite')

    with monkeypatch.context() as patch:
        patch.setattr(raw_holder(owner.persistence), '_read_ctx', no_read)
        _emit(owner, ref, row['generation'], agent)

    assert [frame['params']['type'] for frame in viewer] == ['tool.start', 'tool.complete']
    assert [key for key, _, _ in native] == ['status', 'interim_assistant', 'tool_progress']
    if observing:
        assert structured == [
            ('tool_start', ('call-1', 'read_file', {'path': 'notes.txt'}), {}),
            ('tool_complete', ('call-1', 'read_file', {'path': 'notes.txt'}, 'notes'), {}),
            ('reasoning', ('thinking',), {}),
            ('status', ('running', 'status'), {}),
            ('interim_assistant', ('commentary',), {'already_streamed': True}),
        ]
        assert [args[0] for _, args, _ in progress] == ['tool.started', 'tool.completed', 'tool.completed']
    else:
        assert not structured and not progress


@pytest.mark.asyncio
async def test_late_notifications_cannot_reach_old_or_successor_observers(api, owner, monkeypatch):
    from gateway import session_finite

    ref, live, first = _claim(api, 'first')
    generation = first['generation']
    seen = []
    sinks = _sinks(seen, 'tool_start', 'tool_complete', 'tool_progress', 'reasoning', 'status', 'interim_assistant')
    owner.api_observers = {first['admission_id']: [sinks]}
    agent = _callbacks(owner, ref, generation, [])

    async def execute(*args):
        return 'done'

    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    await owner._execute_claimed(ref, live, first)
    # The durable row is still started while the owner prepares settlement. Notifications must
    # already be fenced, but this change must not redefine the durable control check.
    owner.check_approval_generation(ref.session_id, generation)
    _emit(owner, ref, generation, agent)
    assert seen == []

    owner.persistence.admissions.settle(epoch=owner.epoch, admission_id=first['admission_id'],
                         generation=generation, outcome='completed')
    ref, _, successor = _claim(api, 'second')
    owner.api_observers[successor['admission_id']] = [sinks]
    with pytest.raises(AuthorityRefusal, match='stale_generation'):
        owner.check_approval_generation(ref.session_id, generation)
    _emit(owner, ref, generation, agent)
    assert seen == []
