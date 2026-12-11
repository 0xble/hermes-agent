"""Tests for typed block reasons + the unblock-loop breaker.

Covers the built-in fix for the kanban "blocked loop" — a worker blocks a
task, a cron unblocks it, the worker re-blocks for the same reason, repeat
forever. The fix gives ``block_task`` a typed ``kind`` and a persistent
``block_recurrences`` counter:

* ``dependency`` blocks route to ``todo`` (parent-gated, auto-resumed) and
  never enter the human ``blocked`` bucket a cron would keep unblocking.
  With no parent open the wait is a timed park (``scheduled``, 30 min doubling
  to a 2 h cap) that wakes by itself, and after 24 h goes to ``triage``.
* ``needs_input`` / ``capability`` / un-typed blocks land in ``blocked``;
  each same-cause re-block after an unblock increments ``block_recurrences``,
  and at ``BLOCK_RECURRENCE_LIMIT`` the task routes to ``triage`` for a human.
* ``unblock_task`` deliberately does NOT reset ``block_recurrences`` (the
  amnesia that let the loop run unbounded).
* A successful ``complete_task`` resets the loop memory.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _running_task(conn, title="t", parents=()):
    """Create a task (linked under ``parents`` first) and drive it to ``running`` so block_task can act."""
    tid = kb.create_task(conn, title=title, assignee="worker")
    for parent in parents:
        kb.link_tasks(conn, parent_id=parent, child_id=tid)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    claimed = kb.claim_task(conn, tid, claimer="worker")
    assert claimed is not None
    return tid


def _make_running_again(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None


# ---------------------------------------------------------------------------
# Loop breaker
# ---------------------------------------------------------------------------










def test_block_loop_detected_event_emitted(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        kb.block_task(conn, tid, reason="x", kind="capability")
        kb.unblock_task(conn, tid)
        _make_running_again(conn, tid)
        kb.block_task(conn, tid, reason="x", kind="capability")
        events = [e for e in kb.list_events(conn, tid)
                  if e.kind == "block_loop_detected"]
        assert events, "expected a block_loop_detected event"
        payload = events[-1].payload or {}
        assert payload.get("recurrences") == 2
        assert payload.get("kind") == "capability"


# ---------------------------------------------------------------------------
# Dependency routing
# ---------------------------------------------------------------------------


def test_dependency_then_parent_done_promotes(kanban_home: Path) -> None:
    """A dependency-parked child becomes ready once its parent completes."""
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        child = _running_task(conn, title="child")
        kb.link_tasks(
            conn,
            parent_id=parent,
            child_id=child,
            expected_child_run_id=kb.get_task(conn, child).current_run_id,
        )
        kb.block_task(conn, child, reason="wait", kind="dependency")
        assert kb.get_task(conn, child).status == "todo"
        # Finish the parent, then let recompute_ready run.
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        kb.claim_task(conn, parent, claimer="worker")
        kb.complete_task(conn, parent, result="done")
        kb.recompute_ready(conn)
        assert kb.get_task(conn, child).status == "ready"


def _wait_event(conn, tid):
    return [e for e in kb.list_events(conn, tid) if e.kind == "scheduled"][-1].payload


def _rewind_wait(conn, tid, **changes):
    """Rewrite the newest wait event's chain fields and put the card back to ``ready``."""
    payload = {**_wait_event(conn, tid), **changes}
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'scheduled'",
            (json.dumps(payload), tid),
        )
        conn.execute("UPDATE tasks SET status='ready', scheduled_until=NULL WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None


def test_parentless_dependency_block_parks_scheduled_with_timed_wake(
    kanban_home: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A ``dependency`` block with no open parent (a worker waiting on its own PR, CI or
    merge queue) parks ``scheduled`` for 30 min: not ``needs_input``, no loop count, no
    early wake, and the dispatcher's recompute pass wakes it at the deadline."""
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="already-done-parent", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
        # The edge exists before the run: link_tasks refuses to gate a running child retroactively.
        child = _running_task(conn, title="child-of-done", parents=(parent,))
        before = int(time.time())

        # `hermes kanban block <child> --kind dependency waiting on CI`
        args = argparse.Namespace(task_id=child, ids=None, reason=["waiting", "on", "CI"], kind="dependency")
        assert kanban_cli._cmd_block(args) == 0
        assert "timed wait" in capsys.readouterr().out
        parked = kb.get_task(conn, child)
        assert (parked.status, parked.block_kind, parked.block_recurrences) == ("scheduled", None, 0)
        assert before + 30 * 60 <= parked.scheduled_until <= int(time.time()) + 30 * 60
        payload = _wait_event(conn, child)
        assert (payload["wait"], payload["wait_streak"], payload["requested_kind"]) == (
            "no_open_parent", 1, "dependency")
        assert not [e for e in kb.list_events(conn, child) if e.kind in ("blocked", "block_loop_detected")]

        deadline = parked.scheduled_until
        with kb.write_txn(conn):
            assert kb.wake_due_scheduled(conn, deadline - 1) == 0
        assert kb.get_task(conn, child).status == "scheduled"
        assert kb.recompute_ready(conn) == 0
        with kb.write_txn(conn):
            assert kb.wake_due_scheduled(conn, deadline) == 1
        assert kb.get_task(conn, child).status == "ready"


def test_parentless_dependency_wait_survives_restart_and_backs_off(kanban_home: Path) -> None:
    """The deadline lives in the DB, so a fresh connection (a restart) still wakes it on time.
    Each re-block of the same chain doubles the wait (30 min, 1 h, 2 h) and caps at 2 h."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        waits = []
        for _ in range(5):
            assert kb.block_task(conn, tid, reason="queue", kind="dependency")
            task = kb.get_task(conn, tid)
            assert task.status == "scheduled"
            waits.append(task.scheduled_until - int(time.time()))
            with kb.write_txn(conn):
                assert kb.wake_due_scheduled(conn, task.scheduled_until) == 1
            _make_running_again(conn, tid)
        assert [round(w / 60) for w in waits] == [30, 60, 120, 120, 120]
        assert kb.block_task(conn, tid, reason="queue", kind="dependency")
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, tid)
        assert task.status == "scheduled" and task.scheduled_until is not None
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, tid).status == "scheduled"
        with kb.write_txn(conn):
            assert kb.wake_due_scheduled(conn, task.scheduled_until) == 1
        assert kb.get_task(conn, tid).status == "ready"


def test_parentless_dependency_wait_goes_to_triage_after_24h(kanban_home: Path) -> None:
    """24 h of continuous waiting stops the park: the card goes to triage as ``needs_input``."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        assert kb.block_task(conn, tid, reason="queue", kind="dependency")
        # Chain started 24 h + 1 min ago and the last wait elapsed just now: still continuous.
        _rewind_wait(
            conn, tid, wait_started_at=int(time.time()) - 24 * 60 * 60 - 60,
            scheduled_until=int(time.time()),
        )
        assert kb.block_task(conn, tid, reason="queue", kind="dependency")
        task = kb.get_task(conn, tid)
        assert (task.status, task.block_kind) == ("triage", "needs_input")
        loop = [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"][-1].payload
        assert loop["rekind_reason"] == "no_open_parent_wait_exceeded"


def test_parentless_dependency_wait_chain_resets_after_real_work(kanban_home: Path) -> None:
    """A re-block long after the last wake is new work, not a continuation of the old chain."""
    with kbc.connect_closing() as conn:
        tid = _running_task(conn)
        assert kb.block_task(conn, tid, reason="queue", kind="dependency")
        old = int(time.time()) - 10 * 60 * 60
        _rewind_wait(conn, tid, wait_streak=3, wait_started_at=old - 3600, scheduled_until=old)
        assert kb.block_task(conn, tid, reason="queue", kind="dependency")
        assert _wait_event(conn, tid)["wait_streak"] == 1
        assert kb.get_task(conn, tid).status == "scheduled"


def test_dependency_block_with_open_parent_stays_parked_across_dispatch_tick(
    kanban_home: Path, all_assignees_spawnable,
) -> None:
    """Control: a genuine wait on an incomplete parent parks in ``todo``
    without counting a recurrence, survives a dispatch tick unspawned, and
    resumes once the parent finishes."""
    spawns: list[str] = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 4242

    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="open-parent", assignee="alice")
        # Linked while todo (a running child cannot be gated retroactively); the parent then stays
        # open while the child runs — the reopened-parent shape, forced the same way the loop below does.
        child = kb.create_task(conn, title="waiter", assignee="worker")
        kb.link_tasks(conn, parent_id=parent, child_id=child)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='running' WHERE id=?", (child,))
        for _ in range(kb.BLOCK_RECURRENCE_LIMIT + 1):
            assert kb.block_task(conn, child, reason="wait", kind="dependency")
            parked = kb.get_task(conn, child)
            assert (parked.status, parked.block_kind, parked.block_recurrences) == ("todo", "dependency", 0)
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status='running' WHERE id=?", (child,))
        assert kb.block_task(conn, child, reason="wait", kind="dependency")
        kbd.dispatch_once(conn, spawn_fn=fake_spawn)
        assert kb.get_task(conn, child).status == "todo"
        assert child not in spawns
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        kb.claim_task(conn, parent, claimer="alice")
        kb.complete_task(conn, parent, result="done")
        res2 = kbd.dispatch_once(conn, spawn_fn=fake_spawn)
        assert child in [row[0] for row in res2.spawned]


# ---------------------------------------------------------------------------
# Completion resets loop memory
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Validation + back-compat
# ---------------------------------------------------------------------------


