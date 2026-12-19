"""Retries reuse published delivery instead of treating a comment as admission policy."""
from __future__ import annotations

import subprocess
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_dispatch as kbd
from hermes_cli import kanban_pr_resume as resume


@pytest.fixture
def board(monkeypatch):
    from hermes_cli import profiles

    monkeypatch.setattr(profiles, "profile_exists", lambda _: True)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda: "normal")
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


@pytest.mark.parametrize("retry", ["unblock", "timeout", "reclaim"])
@pytest.mark.parametrize("pr_state", ["open", "merged", "foreign"])
def test_retry_claims_once_and_reconciles_branch(board, tmp_path, monkeypatch, retry, pr_state):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base", "--allow-empty")
    git("remote", "add", "origin", "https://github.com/example/repo.git")
    task_id = kb.create_task(board, title="try again", assignee="dev", workspace_kind="worktree",
                             workspace_path=str(tmp_path), max_runtime_seconds=60)
    branch = f"wt/{task_id}"
    url = "https://github.com/example/repo/pull/12"
    if pr_state == "foreign":
        url = "https://github.com/other/project/pull/12"
    spawns = []

    def spawn(task, workspace, *, board):
        spawns.append((task.current_run_id, workspace))

    first = kbd.dispatch_once(board, spawn_fn=spawn)
    assert len(first.spawned) == 1
    old_run, old_workspace = spawns[0]
    kb.add_comment(board, task_id, author="dev", body=f"See {url}")
    if retry == "unblock":
        assert kb.block_task(board, task_id, reason="awaiting answer", expected_run_id=old_run)
        assert not kbd.dispatch_once(board, spawn_fn=spawn).spawned
        assert kb.unblock_task(board, task_id)
    elif retry == "timeout":
        with kb.write_txn(board):
            board.execute("UPDATE task_runs SET started_at = ? WHERE id = ?", (int(time.time()) - 120, old_run))
            board.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (42424242, task_id))
        monkeypatch.setattr(kb, "_pid_alive", lambda _: False)
        assert kbd.enforce_max_runtime(board, signal_fn=lambda _pid, _sig: None) == [task_id]
    else:
        assert kb.reclaim_task(board, task_id, reason="worker exited")

    def api(endpoint, **_kw):
        assert "head=example%3Awt%2F" in endpoint
        if pr_state == "foreign":
            return [[]]
        return [[{"html_url": url, "head": {"ref": branch, "sha": git("rev-parse", "HEAD"),
                  "repo": {"full_name": "example/repo"}}, "state": "closed" if pr_state == "merged" else "open",
                  "merged_at": "2026-12-01T01:00:00Z" if pr_state == "merged" else None,
                  "merge_commit_sha": "a" * 40}]]

    monkeypatch.setattr(resume, "_api", api)
    monkeypatch.setattr(resume, "_assignee_profile_home", lambda _: None)
    again = kbd.dispatch_once(board, spawn_fn=spawn)
    assert [row[0] for row in again.spawned] == [task_id]
    assert len(spawns) == 2 and spawns[1][0] != old_run and spawns[1][1] == old_workspace
    assert not kbd.dispatch_once(board, spawn_fn=spawn).spawned
    task = kb.get_task(board, task_id)
    assert task is not None and task.branch_name == branch
    edit = resume.reconcile_pr(board, task)
    publish = resume.reconcile_pr(board, task)
    assert edit == publish
    assert publish["action"] == {"open": "reuse_pr", "merged": "verify_closeout", "foreign": "no_existing_pr"}[pr_state]
    assert publish["pr_url"] == (None if pr_state == "foreign" else url)


def test_guard_event_once_per_episode_and_reason(board):
    task = kb.create_task(board, title="cooldown", assignee="dev")

    def ended(outcome):
        with kb.write_txn(board):
            now = int(time.time())
            board.execute("INSERT INTO task_runs (task_id, status, outcome, started_at, ended_at) VALUES (?, ?, ?, ?, ?)",
                          (task, outcome, outcome, now, now))

    def tick(reason, expected_events):
        result = kbd.dispatch_once(board)
        assert result.respawn_guarded == [(task, reason)]
        assert not kbd.dispatch_stalled([result])
        assert kbd.describe_suppression([result]) == f"{reason}=1"
        assert sum(e.kind == "respawn_guarded" for e in kb.list_events(board, task)) == expected_events

    ended("rate_limited")
    tick("rate_limit_cooldown", 1)
    kb.add_comment(board, task, author="dev", body="Still waiting")
    tick("rate_limit_cooldown", 1)
    # Exercise another guard episode without synthesizing a newer blocked run.
    assert kb.block_task(board, task)
    assert kb.unblock_task(board, task)
    tick("rate_limit_cooldown", 2)
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET last_failure_error = 'HTTP 429 quota exhausted' WHERE id = ?", (task,))
        board.execute("UPDATE task_runs SET ended_at = ended_at - 3600 WHERE task_id = ?", (task,))
    ended("timed_out")
    tick("blocker_auth", 3)
    tick("blocker_auth", 3)


def test_assignment_round_trip_does_not_forgive_failures(board):
    task = kb.create_task(board, title="failing", assignee="dev")
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET consecutive_failures=1, last_failure_error='failure' WHERE id=?", (task,))
    for profile in (None, None, "dev"):
        assert kb.assign_task(board, task, profile)
        current = kb.get_task(board, task)
        assert current is not None and current.consecutive_failures == 1
        assert current.last_failure_error == "failure"
    assert kb.assign_task(board, task, None)
    assert kb.assign_task(board, task, "ops")
    current = kb.get_task(board, task)
    assert current is not None and current.consecutive_failures == 0
    assert kb.list_events(board, task)[-1].payload == {
        "assignee": "ops", "from": None, "source": "assign_task", "failure_reset_from": "dev",
    }
