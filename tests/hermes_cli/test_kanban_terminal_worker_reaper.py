"""Invariant: a worker that outlives its own terminal transition is still
reachable and gets reaped by the dispatcher (issue #111791).

``complete_task`` wipes ``tasks.worker_pid`` and the ``running``-only reclaim
sweeps never look at a ``done`` card again, so a worker that called
``kanban_complete`` and then hung (holding deleted ``state.db`` sidecar fds)
was invisible to every command. The closed ``task_runs`` row now keeps the pid
and its spawn fingerprint, and ``reap_terminal_workers`` ends such a worker on
the next tick — never a recycled PID, never a legacy row without a fingerprint.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as c:
        yield c


def _sleeper():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(0.2)
    return proc


def _completed_card_with_worker(conn, proc, *, ended_ago: int = 600) -> tuple[str, int]:
    tid = kb.create_task(conn, title="finished", assignee="coder")
    kb.claim_task(conn, tid, claimer=kb._claimer_id())
    run_id = kb._current_run_id(conn, tid)
    kbd._set_worker_pid(conn, tid, proc.pid)
    assert kb.complete_task(conn, tid, result="done", expected_run_id=run_id) is True
    # Default: the run closed long enough ago that the reaper's grace window has passed.
    conn.execute("UPDATE task_runs SET ended_at = ended_at - ? WHERE id=?", (ended_ago, run_id))
    return tid, run_id


def test_worker_alive_after_completion_is_reaped_on_dispatch_tick(conn):
    proc = _sleeper()
    try:
        tid, run_id = _completed_card_with_worker(conn, proc)
        # The evidence the running-only sweeps lost lives on the closed run row.
        run = conn.execute("SELECT worker_pid, worker_started_at, ended_at FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["ended_at"] is not None and run["worker_pid"] == proc.pid and run["worker_started_at"] is not None

        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 0, dry_run=True, max_spawn=0)

        assert result.reaped_terminal_workers == [tid]
        assert proc.wait(timeout=10) is not None
        run = conn.execute("SELECT worker_pid, worker_started_at FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["worker_pid"] is None and run["worker_started_at"] is None
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=?", (tid,))]
        assert "terminal_worker_reaped" in kinds
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.parametrize("bound", [True, False])
def test_cancel_needs_positive_exit_evidence_for_live_pid(conn, monkeypatch, bound):
    from gateway import status

    tid = kb.create_task(conn, title="Held", assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id())
    task = kb.get_task(conn, tid)
    assert task is not None and task.current_run_id is not None
    pid = os.getpid()
    start = status.get_process_start_time(pid)
    assert start is not None
    if bound:
        kb._append_event(conn, tid, "worker_bound", {
            "pid": pid, "claim_lock": task.claim_lock, "started_at": kbd._process_fingerprint(pid),
        }, run_id=task.current_run_id)
    else:
        kbd._set_worker_pid(conn, tid, pid)
    assert kb.block_task(conn, tid, reason="stop work")
    for reading in (None, start + 1):
        monkeypatch.setattr(status, "get_process_start_time", lambda pid: reading)
        with pytest.raises(ValueError, match="worker"):
            kb.cancel_task(conn, tid, reason="superseded")
        assert kb._task_status(conn, tid) == "blocked"
    monkeypatch.setattr(status, "get_process_start_time", lambda pid: start + 10000)
    kb.cancel_task(conn, tid, reason="superseded")
    assert kb._task_status(conn, tid) == "cancelled"


def test_nonlocal_binding_and_damaged_result_are_not_exit_proof(conn):
    tid = kb.create_task(conn, title="Held", assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id())
    run = kb._current_run_id(conn, tid)
    assert kb.block_task(conn, tid, reason="stop work")
    binding = {"pid": os.getpid(), "claim_lock": "other-host:8"}
    kb._append_event(conn, tid, "worker_bound", binding, run_id=run)
    kb._append_event(conn, tid, "worker_result", binding, run_id=run)
    conn.execute("UPDATE task_events SET payload='{' WHERE task_id=? AND kind='worker_result'", (tid,))
    with pytest.raises(ValueError, match="other-host"):
        kb.cancel_task(conn, tid, reason="superseded")
    assert kb._task_status(conn, tid) == "blocked"
    kb._append_event(conn, tid, "worker_result", binding, run_id=run)
    kb.cancel_task(conn, tid, reason="superseded")
    assert kb._task_status(conn, tid) == "cancelled"


def test_cancel_waits_for_bound_worker_without_submitter_pid(conn):
    tid = kb.create_task(conn, title="Superseded", assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id())
    task = kb.get_task(conn, tid)
    assert task is not None and task.current_run_id is not None
    run = task.current_run_id
    with _sleeper() as interpreter:
        try:
            binding = {"pid": interpreter.pid, "claim_lock": task.claim_lock,
                       "started_at": kbd._process_fingerprint(interpreter.pid)}
            kb._append_event(conn, tid, "worker_bound", binding, run_id=run)
            assert kb.block_task(conn, tid, reason="hold publication", expected_run_id=run)
            held = kb.get_task(conn, tid)
            assert held is not None and held.worker_pid is None
            with pytest.raises(ValueError, match="worker"):
                kb.cancel_task(conn, tid, reason="superseded")
            assert kb._task_status(conn, tid) == "blocked"
            assert not any(e.kind == "cancelled" for e in kb.list_events(conn, tid))
            assert interpreter.poll() is None
        finally:
            interpreter.terminate()
            interpreter.wait(timeout=10)
    kb.cancel_task(conn, tid, reason="superseded")
    assert kb._task_status(conn, tid) == "cancelled"


def test_cancel_waits_for_closed_runs_live_submitter(conn):
    tid = kb.create_task(conn, title="Held", assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id())
    kbd._set_worker_pid(conn, tid, os.getpid())
    assert kb.block_task(conn, tid, reason="stop work")
    with pytest.raises(ValueError, match="worker"):
        kb.cancel_task(conn, tid, reason="obsolete")
    assert kb._task_status(conn, tid) == "blocked"


def test_reopen_needs_matching_result_for_live_binding(conn):
    tid = kb.create_task(conn, title="Held", assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id())
    task = kb.get_task(conn, tid)
    assert task is not None and task.current_run_id is not None
    assert kb.block_task(conn, tid, reason="hold")
    # A pre-fix cancellation that left a live interpreter behind.
    binding = {"pid": os.getpid(), "claim_lock": task.claim_lock,
               "started_at": kbd._process_fingerprint(os.getpid())}
    kb._append_event(conn, tid, "worker_bound", binding, run_id=task.current_run_id)
    conn.execute("UPDATE tasks SET status='cancelled' WHERE id=?", (tid,))
    kb._append_event(conn, tid, "worker_result", dict(binding, claim_lock="other"), run_id=task.current_run_id)
    with pytest.raises(ValueError, match="worker"):
        kb.reopen_cancelled_task(conn, tid, reason="needed")
    assert kb._task_status(conn, tid) == "cancelled"
    assert not any(e.kind == "reopened" for e in kb.list_events(conn, tid))
    kb._append_event(conn, tid, "worker_result", binding, run_id=task.current_run_id)
    kb.reopen_cancelled_task(conn, tid, reason="needed")
    assert kb._task_status(conn, tid) == "triage"


@pytest.mark.parametrize("closed", [False, True])
def test_missing_submitter_does_not_end_registration_or_finalization(conn, monkeypatch, closed):
    from unittest.mock import Mock
    from gateway import session_kanban

    tid = kb.create_task(conn, title="Finishing", assignee="coder")
    assert kb.claim_task(conn, tid, claimer=kb._claimer_id())
    run = kb._current_run_id(conn, tid)
    if closed:
        assert kb.block_task(conn, tid, reason="finishing")
    row = conn.execute("SELECT worker_pid, ended_at FROM task_runs WHERE id=?", (run,)).fetchone()
    assert row[0] is None and (row[1] is not None) == closed
    # Run a single tick synchronously, without a race against teardown or a real exit.
    done = Mock()
    done.wait.side_effect = [False, True]
    done.is_set.return_value = False
    monkeypatch.setattr(session_kanban, "_TURNS_DONE", done)
    threads = Mock()
    threads.Thread.side_effect = lambda *, target, **kw: Mock(start=target)
    monkeypatch.setattr(session_kanban, "threading", threads)
    monkeypatch.setattr(os, "_exit", lambda code: pytest.fail(f"premature worker exit {code}"))
    if closed:
        monkeypatch.setattr(time, "time", lambda: row[1] + kbd.TERMINAL_WORKER_REAP_GRACE_SECONDS - 1)
    session_kanban._watch_submitter(Path(conn.execute("PRAGMA database_list").fetchone()["file"]), run)
    assert done.wait.call_count == 2


def test_bound_interpreter_notices_already_cleared_submitter(conn):
    # The reaper can clear the PID between any two watcher ticks.
    proc = _sleeper()
    try:
        tid, run = _completed_card_with_worker(conn, proc)
        assert kbd.reap_terminal_workers(conn) == [tid]
        proc.wait(timeout=10)
        db = conn.execute('PRAGMA database_list').fetchone()['file']
        result = subprocess.run([sys.executable, '-c', (
            'import sys, time; from pathlib import Path; '
            'from gateway.session_kanban import _watch_submitter; '
            '_watch_submitter(Path(sys.argv[1]), int(sys.argv[2])); '
            'print("watching", flush=True); time.sleep(3)'
        ), db, str(run)], capture_output=True, text=True, timeout=20, check=False)
        assert 'watching' in result.stdout, result.stderr
        assert result.returncode == 1, result.stderr
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_reaper_retains_live_submitter_when_start_time_unreadable(conn, monkeypatch):
    from gateway import status

    proc = _sleeper()
    try:
        _, run = _completed_card_with_worker(conn, proc)
        monkeypatch.setattr(status, "get_process_start_time", lambda pid: None)
        signals = []
        assert kbd.reap_terminal_workers(conn, signal_fn=lambda *args: signals.append(args)) == []
        assert not signals and proc.poll() is None
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run,)).fetchone()[0] == proc.pid
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_recycled_pid_and_legacy_row_are_never_signalled(conn):
    stranger = _sleeper()
    legacy = _sleeper()
    try:
        _tid, run_id = _completed_card_with_worker(conn, stranger)
        # PID reuse: the recorded fingerprint belongs to a process that no longer exists.
        fingerprint = kbd._process_fingerprint(stranger.pid)
        assert fingerprint is not None
        epoch, tick = fingerprint.split("|")
        conn.execute("UPDATE task_runs SET worker_started_at=? WHERE id=?", (f"{epoch}|{int(tick) + 1000000}", run_id))
        _, legacy_run = _completed_card_with_worker(conn, legacy)
        conn.execute("UPDATE task_runs SET worker_started_at = NULL WHERE id=?", (legacy_run,))

        assert kbd.reap_terminal_workers(conn) == []

        assert stranger.poll() is None and legacy.poll() is None
        # Stale evidence is dropped so the row is not rescanned; the legacy row is left alone.
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()["worker_pid"] is None
        assert conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (legacy_run,)).fetchone()["worker_pid"] == legacy.pid
    finally:
        for p in (stranger, legacy):
            p.kill()
            p.wait()


def test_fresh_terminal_run_is_left_alone_until_grace_passes(conn):
    """A worker is still alive for a moment after its own kanban_complete returns
    (final turn, session persistence): a just-closed run is not signalled."""
    proc = _sleeper()
    signals = []

    def signal_fn(pid, sig):
        signals.append((pid, sig))
        os.kill(pid, sig)

    try:
        tid, run_id = _completed_card_with_worker(conn, proc, ended_ago=0)

        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == []

        assert signals == [] and proc.poll() is None
        run = conn.execute("SELECT worker_pid FROM task_runs WHERE id=?", (run_id,)).fetchone()
        assert run["worker_pid"] == proc.pid  # evidence kept for a later tick
        conn.execute(
            "UPDATE task_runs SET ended_at = ended_at - ? WHERE id=?",
            (kbd.TERMINAL_WORKER_REAP_GRACE_SECONDS, run_id),
        )
        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == [tid]
        assert [pid for pid, _ in signals] == [proc.pid]
    finally:
        proc.kill()
        proc.wait()


def test_one_failing_row_does_not_abort_the_sweep(conn):
    """A signal failure on one run is logged and skipped; the other rows are still reaped."""
    broken, healthy = _sleeper(), _sleeper()
    try:
        _completed_card_with_worker(conn, broken)
        tid, _ = _completed_card_with_worker(conn, healthy)

        def signal_fn(pid, sig):
            if pid == broken.pid:
                raise RuntimeError("boom")
            healthy.kill()

        assert kbd.reap_terminal_workers(conn, signal_fn=signal_fn) == [tid]
    finally:
        for p in (broken, healthy):
            p.kill()
            p.wait()
