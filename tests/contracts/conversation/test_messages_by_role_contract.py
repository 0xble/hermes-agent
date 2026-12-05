"""Contract for ``MessageRepository.messages_by_role``: the role audit read the goal judge and session controls page."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from persistence.conversation.messages import NewMessage, RoleRow
from persistence.conversation.sessions import NewSession
from persistence.core.identity import MessageId, SessionId

SESSION = SessionId("by-role-s1")
OTHER = SessionId("by-role-s2")
T0 = datetime(2026, 9, 11, 10, 0, 0, tzinfo=UTC)


def ts(i: int) -> float:
    return (T0 + timedelta(seconds=i)).timestamp()


def _seed(backend, scope) -> tuple[Any, list[MessageId]]:
    store = backend.open(scope)
    store.sessions.create(NewSession(session_id=SESSION, source="telegram"))
    store.sessions.create(NewSession(session_id=OTHER, source="telegram"))
    rows = [("user", "u0", None, False), ("assistant", "a1", None, False), ("user", "u2", "relay", False),
            ("user", "summary", None, True), ("user", [{"type": "text", "text": "u4 parts"}], None, False),
            ("assistant", "a5", "final", False), ("user", "u6 rewound", None, False)]
    ids = [store.messages.append(SESSION, NewMessage(role=role, content=content, timestamp=ts(i),
                                                   display_kind=kind, compressed_summary=summary))
           for i, (role, content, kind, summary) in enumerate(rows)]
    store.messages.append(OTHER, NewMessage(role="user", content="other", timestamp=ts(3)))
    store.messages.deactivate_message(SESSION, ids[6])
    return store.messages, ids


def test_role_rows_newest_first_with_provenance(backend, scope_a):
    """CONTRACT: one role's rows newest first, every row state by default, with decoded content, timestamp,
    display_kind and the summary flag; other sessions never mix in."""
    repo, ids = _seed(backend, scope_a)
    rows = repo.messages_by_role(SESSION, "user")
    assert [r.id for r in rows] == [ids[6], ids[4], ids[3], ids[2], ids[0]]
    assert rows[1] == RoleRow(id=ids[4], content=[{"type": "text", "text": "u4 parts"}], timestamp=ts(4))
    assert (rows[2].compressed_summary, rows[3].display_kind) == (True, "relay")
    assert rows[3].as_dict() == {"id": int(ids[2]), "content": "u2", "timestamp": ts(2), "display_kind": "relay",
                                 "compressed_summary": False}
    assert [r.id for r in repo.messages_by_role(SESSION, "assistant")] == [ids[5], ids[1]]


def test_role_rows_window_paging_and_current_only(backend, scope_a):
    """CONTRACT: since is inclusive, a positive until exclusive; before_id keyset-pages older rows; limit floors at
    one; current_only drops rewound rows; an empty or unknown session reads empty."""
    repo, ids = _seed(backend, scope_a)
    assert [r.id for r in repo.messages_by_role(SESSION, "user", since=ts(2), until=ts(6))] == [ids[4], ids[3], ids[2]]
    assert [r.id for r in repo.messages_by_role(SESSION, "user", before_id=ids[4])] == [ids[3], ids[2], ids[0]]
    assert [r.id for r in repo.messages_by_role(SESSION, "user", limit=0)] == [ids[6]]
    assert [r.id for r in repo.messages_by_role(SESSION, "user", limit=2, before_id=ids[3])] == [ids[2], ids[0]]
    assert ids[6] not in [r.id for r in repo.messages_by_role(SESSION, "user", current_only=True)]
    assert repo.messages_by_role(SessionId(""), "user") == ()
    assert repo.messages_by_role(SessionId("by-role-missing"), "user") == ()


def test_current_only_keeps_compaction_archived_rows(backend, scope_a):
    """CONTRACT: current_only keeps a row compaction archived (summarized away, still history) beside the new live rows."""
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=SESSION, source="telegram"))
    first = store.messages.append(SESSION, NewMessage(role="user", content="before compaction", timestamp=ts(0)))
    store.messages.compact(SESSION, [NewMessage(role="user", content="summary", timestamp=ts(1), compressed_summary=True)])
    rows = store.messages.messages_by_role(SESSION, "user", current_only=True)
    assert [r.content for r in rows] == ["summary", "before compaction"]
    assert rows[-1].id == first


def _evidence_seed(backend, scope):
    store = backend.open(scope)
    store.sessions.create(NewSession(session_id=SESSION, source="telegram"))
    call = {"id": "call-1", "type": "function",
            "function": {"name": "terminal", "arguments": '{"command": "git log --oneline \\"main\\""}'}}
    skip = {"id": "call-2", "type": "function", "function": {"name": "todo", "arguments": '{"command": "git log --oneline"}'}}
    ids = [store.messages.append(SESSION, NewMessage(role=role, content=content, timestamp=ts(i), **kw)) for i, (role, content, kw) in enumerate([
        ("assistant", "", {"tool_calls": (call, skip)}),
        ("tool", "abc1234 fix deploy", {"tool_call_id": "call-1", "tool_name": "terminal"}),
        ("tool", "abc1234 in todo", {"tool_call_id": "call-2", "tool_name": "todo"}),
        ("tool", "abc1234 again", {"tool_call_id": "call-9", "tool_name": "skill_view"}),
        ("user", "notice abc1234", {"display_kind": "relay"}),
    ])]
    return store.messages, ids


def test_find_messages_containing_scans_one_role_with_exclusions(backend, scope_a):
    """CONTRACT: newest-first rows of one role whose content contains the needle exactly; excluded tool names and
    prefixes drop before limit; since bounds the scan; an empty needle reads empty."""
    repo, ids = _evidence_seed(backend, scope_a)
    found = repo.find_messages_containing(SESSION, "abc1234", limit=5)
    assert [m.id for m in found] == [ids[3], ids[2], ids[1]]
    assert (found[-1].tool_call_id, found[-1].tool_name, found[-1].content) == ("call-1", "terminal", "abc1234 fix deploy")
    kept = repo.find_messages_containing(SESSION, "abc1234", limit=1, exclude_tools=("todo",), exclude_prefixes=("skill_",))
    assert [m.id for m in kept] == [ids[1]]
    assert [m.as_dict()["display_kind"] for m in repo.find_messages_containing(SESSION, "abc1234", role="user")] == ["relay"]
    assert repo.find_messages_containing(SESSION, "ABC1234") == ()
    assert repo.find_messages_containing(SESSION, "abc1234", since=ts(4)) == ()
    assert repo.find_messages_containing(SESSION, "") == ()


def test_find_tool_results_for_call_matches_decoded_arguments(backend, scope_a):
    """CONTRACT: a needle in a call's decoded argument values (quotes unescaped) finds that call's results with its raw
    arguments; excluded tools' calls never match; a needle without a 4-character plain run reads empty."""
    repo, ids = _evidence_seed(backend, scope_a)
    found = repo.find_tool_results_for_call(SESSION, 'git log --oneline "main"')
    assert [(m.id, m.tool_call_id) for m in found] == [(ids[1], "call-1")]
    assert found[0].arguments == '{"command": "git log --oneline \\"main\\""}'
    assert [m.tool_call_id for m in repo.find_tool_results_for_call(SESSION, "git log --oneline")] == ["call-2", "call-1"]
    assert [m.tool_call_id for m in repo.find_tool_results_for_call(
        SESSION, "git log --oneline", exclude_tools=("todo",))] == ["call-1"]
    assert repo.find_tool_results_for_call(SESSION, '"a"') == ()


def test_archived_append_is_history_not_replay(backend, scope_a):
    """CONTRACT: an archived append is stored as compaction-archived history: out of the active transcript, in
    the role audit's current rows."""
    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=SESSION, source="telegram"))
    row = store.messages.append(SESSION, NewMessage(role="user", content="timed-out ask", timestamp=ts(0)), archived=True)
    assert [r.id for r in store.messages.read_transcript(SESSION)] == []
    assert [r.id for r in store.messages.messages_by_role(SESSION, "user", current_only=True)] == [row]


def test_compact_with_held_messages_refuses_an_unheld_summary(backend, scope_a):
    """CONTRACT: a lease-less compact whose held history lacks the active summary another compaction published
    is refused before any row moves."""
    import pytest
    from agent.context_compressor import StaleHeldHistory
    from persistence.conversation.messages import HeldMessage

    store = backend.open(scope_a)
    store.sessions.create(NewSession(session_id=SESSION, source="telegram"))
    store.messages.append(SESSION, NewMessage(role="user", content="old turn", timestamp=ts(0)))
    store.messages.compact(SESSION, [NewMessage(role="user", content="winner summary", timestamp=ts(1), compressed_summary=True)])
    stale = [HeldMessage(role="user", content="old turn")]
    with pytest.raises(StaleHeldHistory):
        store.messages.compact(SESSION, [NewMessage(role="user", content="stale", timestamp=ts(2))], held_messages=stale)
    assert [r.content for r in store.messages.read_transcript(SESSION)] == ["winner summary"]
