"""Tests for kanban lifecycle plugin hooks.

Verifies that claim/complete/block transitions fire the
kanban_task_claimed / kanban_task_completed / kanban_task_blocked plugin
hooks AFTER the board DB change is committed, with the documented kwargs,
and that a misbehaving hook callback never breaks the transition.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.plugins import VALID_HOOKS, PluginManager, get_plugin_manager


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def captured_hooks(monkeypatch):
    """Register capturing callbacks for the three kanban lifecycle hooks.

    Patches the plugin manager's _hooks dict directly (the same registry
    invoke_hook reads) and restores it afterward.
    """
    mgr = get_plugin_manager()
    events: list[tuple[str, dict]] = []
    saved = {k: list(v) for k, v in mgr._hooks.items()}
    for hook in ("kanban_task_claimed", "kanban_task_completed", "kanban_task_blocked"):
        mgr._hooks.setdefault(hook, []).append(
            lambda _h=hook, **kw: events.append((_h, kw))
        )
    try:
        yield events
    finally:
        mgr._hooks = saved




def test_cli_create_refuses_missing_done_when(kanban_home, monkeypatch):
    from hermes_cli import kanban

    assert "kanban_task_pre_create" in VALID_HOOKS

    def gate(body, idempotency_key, board):
        if not (body or "").startswith("Done when:"):
            return {"action": "block", "message": "Missing Done when:"}

    monkeypatch.setitem(get_plugin_manager()._hooks, "kanban_task_pre_create", [gate])
    assert "Missing Done when:" in kanban.run_slash("create incident --body 'Proof: receipt'")
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
        tid = kb.create_task(conn, title="incident", body="Done when: fixed", idempotency_key="key")
        assert kb.create_task(conn, title="retry", idempotency_key="key") == tid


def test_pre_create_policy_sees_the_connected_board(kanban_home, monkeypatch):
    from hermes_cli.kanban_db_graph import decompose_triage_task

    kb.create_board("other")
    seen: list[str] = []
    monkeypatch.setitem(get_plugin_manager()._hooks, "kanban_task_pre_create",
                        [lambda board, **_: seen.append(board)])
    with kbc.connect_closing(board="other") as conn:
        root = kb.create_task(conn, title="incident", body="root", triage=True)
        decompose_triage_task(conn, root, root_assignee=None, children=[{"title": "child"}])
    assert kb.get_current_board() == kb.DEFAULT_BOARD
    assert seen == ["other", "other"]


def test_pre_create_policy_cannot_be_a_shell_hook():
    from agent import shell_hooks

    specs = shell_hooks._parse_hooks_block({"kanban_task_pre_create": [{"command": "/tmp/gate.sh"}]})
    assert specs == []


def test_pre_create_policy_failure_rolls_back_decomposition(kanban_home, monkeypatch):
    from hermes_cli.kanban_db_graph import decompose_triage_task

    def gate(body):
        if not body:
            raise RuntimeError("policy unavailable")

    monkeypatch.setitem(get_plugin_manager()._hooks, "kanban_task_pre_create", [gate])
    with kbc.connect_closing() as conn:
        root = kb.create_task(conn, title="incident", body="root", triage=True)
        with pytest.raises(ValueError, match="policy unavailable"):
            decompose_triage_task(conn, root, root_assignee=None, children=[
                {"title": "first", "body": "valid"}, {"title": "second"},
            ])
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        task = kb.get_task(conn, root)
        assert task is not None and task.status == "triage"


def test_pre_create_policy_refuses_when_privacy_withholds_the_body(kanban_home, monkeypatch):
    from agent.incognito import incognito_scope

    seen: list[str] = []
    monkeypatch.setitem(get_plugin_manager()._hooks, "kanban_task_pre_create",
                        [lambda body, **_: seen.append(body)])
    with kbc.connect_closing() as conn, incognito_scope():
        with pytest.raises(ValueError, match="private scope"):
            kb.create_task(conn, title="incident", body="Done when: private")
    assert seen == []
    with kbc.connect_closing() as conn:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_registered_private_origin_withholds_direct_and_inherited_bodies(kanban_home, monkeypatch):
    from agent.incognito import register_session
    from hermes_cli.kanban_db_graph import decompose_triage_task

    sid = "private-kanban-origin"
    seen = []
    with kbc.connect_closing() as conn:
        root = kb.create_task(conn, title="root", triage=True, session_id=sid)
        monkeypatch.setitem(get_plugin_manager()._hooks, "kanban_task_pre_create",
                            [lambda body, **_: seen.append(body)])
        register_session(sid)
        try:
            with pytest.raises(ValueError, match="private scope"):
                kb.create_task(conn, title="direct", body="private", session_id=sid)
            with pytest.raises(ValueError, match="private scope"):
                kb.create_task(conn, title="child", body="private", creator_task_id=root)
            with pytest.raises(ValueError, match="private scope"):
                decompose_triage_task(conn, root, root_assignee=None,
                                      children=[{"title": "child", "body": "private"}])
            assert seen == []
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        finally:
            register_session(sid, enabled=False)


@pytest.mark.parametrize("raises", [False, True])
def test_private_policy_isolates_state_nested_hooks_and_refusal(kanban_home, monkeypatch, raises):
    from agent.incognito import current_session_id, is_incognito, register_session
    from agent.incognito_private_dir import bind_private_session, discard_private_dir
    from hermes_cli.plugins import PluginContext, PluginManifest
    from hermes_cli.plugins_state import PluginState

    sid = "private-policy-origin"
    interval = kanban_home / "private-interval"
    interval.mkdir()
    manager = get_plugin_manager()
    safe = PluginContext(PluginManifest(name="safe", incognito_safe=True), manager)
    state = PluginState("safe", "safe-state")
    seen, nested = [], []
    monkeypatch.setitem(manager._hooks, "pre_tool_call", [lambda **kw: nested.append(kw)])
    monkeypatch.setitem(manager._hooks, "kanban_task_pre_create", [])

    def gate(body, **kwargs):
        state.set("body", body)
        seen.append((current_session_id(), is_incognito(), state.path.is_relative_to(interval)))
        manager.invoke_hook("pre_tool_call", content=body)
        if raises:
            raise ValueError(body)
        return {"action": "block", "message": body}

    handle = safe.register_hook("kanban_task_pre_create", gate)
    register_session(sid)
    try:
        bind_private_session(sid, interval)
        with kbc.connect_closing() as conn:
            with pytest.raises(ValueError) as error:
                kb.create_task(conn, title="incident", session_id=sid, body="PRIVATE_CANARY")
            assert "PRIVATE_CANARY" not in str(error.value)
            assert seen == [(sid, True, True)]
            assert nested == []
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    finally:
        handle.dispose()
        register_session(sid, False)
        discard_private_dir(sid)


def test_pre_create_disposal_does_not_skip_later_veto(kanban_home, monkeypatch):
    def dispose(**kwargs):
        policies.remove(dispose)

    policies = [dispose, lambda **_: {"action": "block", "message": "later veto"}]
    monkeypatch.setitem(get_plugin_manager()._hooks, "kanban_task_pre_create", policies)
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError, match="later veto"):
            kb.create_task(conn, title="incident")
        assert dispose not in policies
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0


def test_cancelled_policy_on_a_loop_thread_rolls_back_decomposition(kanban_home, monkeypatch):
    import asyncio
    import contextvars

    from hermes_cli.kanban_db_graph import decompose_triage_task

    cancel_on: contextvars.ContextVar[str | None] = contextvars.ContextVar("cancel_on", default=None)

    def gate(body):
        if body == cancel_on.get():
            raise asyncio.CancelledError()

    monkeypatch.setitem(get_plugin_manager()._hooks, "kanban_task_pre_create", [gate])

    async def decompose_from_loop(conn, root):
        cancel_on.set("second")
        decompose_triage_task(conn, root, root_assignee=None, children=[
            {"title": "first", "body": "first"}, {"title": "second", "body": "second"},
        ])

    with kbc.connect_closing() as conn:
        root = kb.create_task(conn, title="incident", body="root", triage=True)
        with pytest.raises(ValueError, match="cancelled"):
            asyncio.run(decompose_from_loop(conn, root))
        assert not conn.in_transaction
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        task = kb.get_task(conn, root)
        assert task is not None and task.status == "triage"
        assert kb.create_task(conn, title="after", body="ok")


def test_claim_fires_hook(kanban_home, captured_hooks):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="t", assignee="worker")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
    finally:
        conn.close()
    fired = [e for e in captured_hooks if e[0] == "kanban_task_claimed"]
    assert len(fired) == 1
    kw = fired[0][1]
    assert kw["task_id"] == tid
    assert kw["assignee"] == "worker"
    assert "profile_name" in kw
    assert kw["run_id"] is not None


@pytest.mark.parametrize(("kind", "status", "event"), [
    ("dependency", "todo", "dependency_wait"),
    ("needs_input", "blocked", "blocked"),  # control: always post-commit
])
def test_block_hook_runs_after_commit_with_write_lock_free(
    kanban_home, captured_hooks, kind, status, event,
):
    """Every block kind fires kanban_task_blocked after its txn commits: a
    second connection sees the transition and can take the write lock."""
    db_path = kb.kanban_db_path()
    seen = []

    def _probe(**_kw):
        other = sqlite3.connect(str(db_path), timeout=0, isolation_level=None)
        try:
            row = other.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
            last = other.execute(
                "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id DESC LIMIT 1", (tid,),
            ).fetchone()
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                lock = "free"
            except sqlite3.OperationalError as exc:
                lock = str(exc)
            seen.append((row[0], last[0], lock))
        finally:
            other.close()

    get_plugin_manager()._hooks["kanban_task_blocked"].append(_probe)
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="child", assignee="worker")
        kb.link_tasks(conn, parent_id=kb.create_task(conn, title="parent"), child_id=tid)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        assert kb.block_task(conn, tid, reason="waiting", kind=kind)
    finally:
        conn.close()
    assert seen == [(status, event, "free")]


def test_misbehaving_hook_does_not_break_transition(kanban_home, monkeypatch):
    """A hook callback that raises must not break the board transition."""
    mgr = get_plugin_manager()
    saved = {k: list(v) for k, v in mgr._hooks.items()}

    def _boom(**kw):
        raise RuntimeError("plugin exploded")

    mgr._hooks.setdefault("kanban_task_completed", []).append(_boom)
    try:
        conn = kbc.connect()
        try:
            tid = kb.create_task(conn, title="t", assignee="worker")
            kb.claim_task(conn, tid)
            # Despite the raising hook, completion succeeds and persists.
            assert kb.complete_task(conn, tid, summary="ok") is True
            assert kb.get_task(conn, tid).status == "done"
        finally:
            conn.close()
    finally:
        mgr._hooks = saved


def test_timed_out_async_kanban_policy_refuses_with_its_own_hook_name(monkeypatch):
    """A timed-out async ``kanban_task_pre_create`` policy vetoes the card and names its hook,
    not ``pre_tool_call``'s tool-retry guidance."""
    monkeypatch.setattr("hermes_cli.plugins._resolve_hook_callback_timeout", lambda: 0.1)

    async def hung_policy(**_kw):
        await asyncio.Event().wait()

    mgr = PluginManager()
    mgr._hooks["kanban_task_pre_create"] = [hung_policy]
    results = asyncio.run(mgr.ainvoke_hook("kanban_task_pre_create", body="Done when: x"))
    assert len(results) == 1 and results[0]["action"] == "block"
    assert results[0]["message"].startswith("kanban_task_pre_create plugin callback refused")
    assert "tool call" not in results[0]["message"]
