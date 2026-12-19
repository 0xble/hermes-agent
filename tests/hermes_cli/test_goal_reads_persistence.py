"""The goal judge and session controls read the transcript through the storage interface handle."""

from __future__ import annotations

import time

import pytest

from hermes_cli.goals import manager as goals
from hermes_cli import session_controls
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope

SID = "goal-reads"


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(goals, "_get_session_db", lambda: store)
    store.sessions.create(NewSession(session_id=SID, source="telegram"))
    yield store
    store.close()


def _append(db, role, content, at, **kw):
    return db.messages.append(SID, NewMessage(role=role, content=content, timestamp=at, **kw))


def test_judge_sees_typed_user_rows_newest_first_without_runtime_or_rewound_rows(db):
    since = time.time() - 100
    _append(db, "user", "ship the deploy fix today", since + 1)
    _append(db, "user", "[IMPORTANT: Background process done]", since + 2, display_kind="internal_notification")
    rewound = _append(db, "user", "actually never mind", since + 3)
    db.messages.deactivate_message(SID, rewound)
    rows = goals._user_message_rows(SID, since)
    assert [r["content"] for r in rows] == ["ship the deploy fix today"]
    assert "ship the deploy fix today" in goals._render_user_messages_block(SID, since)


def test_last_visible_report_skips_tool_call_commentary(db):
    since = time.time() - 100
    _append(db, "assistant", "Deployed v2 and verified the health check.", since + 1)
    call = {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}
    _append(db, "assistant", "Running the check now", since + 2, tool_calls=(call,))
    assert goals.last_visible_report(SID, since) == "Deployed v2 and verified the health check."


def test_cited_evidence_resolves_through_the_handle(db):
    since = time.time() - 100
    call = {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": '{"command": "git log -1"}'}}
    _append(db, "assistant", "", since + 1, tool_calls=(call,))
    row = _append(db, "tool", "commit abc1234def fix deploy", since + 2, tool_call_id="c1", tool_name="terminal")
    found = goals.resolve_cited_evidence(SID, "Fixed in `abc1234def`.", since)
    assert found["evidence_ids"] == [str(int(row))]
    assert found["unresolved"] == []


@pytest.mark.parametrize("in_transaction", [False, True])
def test_user_quote_binds_to_the_latest_typed_row(db, in_transaction):
    _append(db, "user", "please clear the release goal now", time.time())
    quote = "please clear the release goal now"
    if in_transaction:
        checked = db.state_meta.transaction(
            lambda cursor: session_controls._read_current_user_quote(SID, quote, cursor=cursor))
    else:
        checked = session_controls._read_current_user_quote(SID, quote)
    assert isinstance(checked, tuple), checked


def test_wake_lineage_reads_without_a_cursor(db):
    db.sessions.create(NewSession(session_id="goal-reads-branch", source="telegram", parent_session_id=SID))
    assert session_controls._wake_session_matches(SID, "goal-reads-branch") is False
    assert session_controls.compression_successor(SID) is None
    db.sessions.end(SID, "compression")
    db.sessions.create(NewSession(session_id="goal-reads-child", source="telegram", parent_session_id=SID))
    assert session_controls._wake_session_matches(SID, "goal-reads-child") is True
    assert session_controls.compression_successor(SID) is None  # two children: fails closed
