"""Contract suite for ``SessionRuntimeRepository.enter_privacy``: the incognito boundary's busy refusal and its saved prefix."""

from __future__ import annotations

import pytest

from persistence import AuthorityRefusal, ExecutionGeneration, SessionId
from persistence.conversation.messages import ConversationRequest, NewMessage
from persistence.conversation.sessions import END_REASON_COMPRESSION, NewSession
from tests.contracts.workers._support import EXECUTION, SECRET, begin_epoch, ident, register, require_workers

ROOT = SessionId("privacy-root")
TIP = SessionId("privacy-tip")


def _lineage(backend, scope):
    """A compression-ended root and its open continuation holding a short conversation, plus a live epoch."""
    require_workers(backend)
    store = backend.open(scope)
    store.sessions.create(NewSession(session_id=ROOT, source="contract"))
    store.messages.append(ROOT, NewMessage(role="user", content="before compression", timestamp=1.0))
    store.sessions.end(ROOT, END_REASON_COMPRESSION)
    store.sessions.create(NewSession(session_id=TIP, source="contract", parent_session_id=ROOT))
    store.messages.append(TIP, NewMessage(role="user", content="saved question", timestamp=2.0))
    store.messages.append(TIP, NewMessage(role="assistant", content="saved answer", timestamp=3.0))
    return store, begin_epoch(backend, scope)


def _never(_prefix):
    raise AssertionError("publish ran inside a refused boundary")


def test_an_idle_lineage_publishes_the_saved_conversation_once_and_returns_its_result(backend, scope_a):
    # CONTRACT: publish runs once with the tip's conversation as the live replay read loads it; its result is returned.
    store, _epoch = _lineage(backend, scope_a)
    seen = []
    assert store.runtime.enter_privacy(ROOT, lambda prefix: seen.append(prefix) or "published") == "published"
    expected = store.messages.read_conversation(TIP, ConversationRequest(repair_alternation=True))
    assert seen == [expected]
    assert [(m.role, m.content) for m in seen[0]] == [("user", "saved question"), ("assistant", "saved answer")]


@pytest.mark.parametrize("worker_session", [ROOT, TIP])
def test_a_live_worker_anywhere_on_the_lineage_refuses_before_publish(backend, scope_a, worker_session):
    store, epoch = _lineage(backend, scope_a)
    register(backend, scope_a, epoch, session_id=worker_session)
    for target in (ROOT, TIP):
        with pytest.raises(AuthorityRefusal, match="^session_busy$"):
            store.runtime.enter_privacy(target, _never)


def test_a_finished_worker_no_longer_holds_the_lineage(backend, scope_a):
    store, epoch = _lineage(backend, scope_a)
    register(backend, scope_a, epoch, session_id=TIP)
    store.worker_executions.finish(**ident(epoch, session_id=TIP))
    assert store.worker_executions.verify_claim(execution_id=EXECUTION, session_id=TIP, generation=ExecutionGeneration(0),
                                                adoption_secret=SECRET).status == "terminal"
    assert store.runtime.enter_privacy(TIP, lambda prefix: len(prefix)) == 2


def test_a_queued_admission_on_the_lineage_refuses_before_publish(backend, scope_a):
    store, epoch = _lineage(backend, scope_a)
    store.admissions.admit(epoch=epoch, principal_id="principal-a", session_id=TIP, request_id="req-1",
                           payload={"input": "queued"})
    with pytest.raises(AuthorityRefusal, match="^session_busy$"):
        store.runtime.enter_privacy(ROOT, _never)


def test_a_raise_from_publish_propagates_and_writes_nothing(backend, scope_a):
    store, _epoch = _lineage(backend, scope_a)
    before = store.messages.read_conversation(TIP)

    def fail(_prefix):
        raise ValueError("publication failed")

    with pytest.raises(ValueError, match="^publication failed$"):
        store.runtime.enter_privacy(TIP, fail)
    assert store.messages.read_conversation(TIP) == before
    assert store.runtime.enter_privacy(TIP, lambda prefix: "again") == "again"


def test_the_resident_read_is_the_live_replay_read_of_the_session_alone(backend, scope_a):
    # CONTRACT: a store this handle already opened answers the observer's resident read exactly as read_conversation.
    store, _epoch = _lineage(backend, scope_a)
    for session_id in (ROOT, TIP):
        assert store.messages.read_resident_conversation(session_id) == store.messages.read_conversation(
            session_id, ConversationRequest(repair_alternation=True))
