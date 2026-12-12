"""Tests for worktree workspace teardown at task completion/archive.

Covers the ownership gap where kanban ``worktree`` workspaces were never
reaped by anything: ``_cleanup_workspace`` preserved them by design, the CLI
startup pruner explicitly skips ``t_*`` worktrees ("dispatcher-driven
lifecycle"), and ``kanban gc`` only swept scratch. A completed or archived
task's linked worktree is now removed when — and only when — it provably
holds no work: clean working tree and every commit reachable from a
remote-tracking ref. Any doubt preserves the worktree.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_db_connect as kbc


def _git(*args: str, cwd: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A project repo with a remote whose history is fully pushed."""
    origin = tmp_path / "origin.git"
    _git("init", "--bare", "--initial-branch=main", str(origin))
    project = tmp_path / "project"
    _git("clone", str(origin), str(project))
    _git("-C", str(project), "checkout", "-q", "-B", "main")
    _git("-C", str(project), "config", "user.email", "t@example.com")
    _git("-C", str(project), "config", "user.name", "t")
    (project / "README.md").write_text("hello\n", encoding="utf-8")
    _git("-C", str(project), "add", "README.md")
    _git("-C", str(project), "commit", "-m", "init")
    _git("-C", str(project), "push", "origin", "HEAD")
    return project


def _make_worktree(repo: Path, task_id: str, branch: str | None = None) -> Path:
    target = repo / ".worktrees" / task_id
    kbw._ensure_git_worktree(repo, target, branch or f"wt/{task_id}")
    return target


def _branch_exists(repo: Path, branch: str) -> bool:
    out = _git("-C", str(repo), "branch", "--list", branch)
    return bool(out.strip())


# ---------------------------------------------------------------------------
# _cleanup_worktree_workspace unit behavior
# ---------------------------------------------------------------------------


def test_clean_pushed_worktree_removed(repo: Path) -> None:
    wt = _make_worktree(repo, "t_aaaa1111")
    kbw._cleanup_worktree_workspace("t_aaaa1111", str(wt))
    assert not wt.exists()
    # auto-generated task branch goes with it
    assert not _branch_exists(repo, "wt/t_aaaa1111")
    # main checkout untouched
    assert (repo / "README.md").exists()


def test_cleanup_leaves_a_worktree_cwd_before_removal(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows cannot remove a worktree that is the process's current directory."""
    wt = _make_worktree(repo, "t_cwd112425")
    real_git = kbw._git

    def windows_git(repo_root: Path, *args: str, timeout: int) -> subprocess.CompletedProcess:
        if args[:2] == ("worktree", "remove") and Path.cwd().is_relative_to(wt):
            return subprocess.CompletedProcess(
                ["git", *args], 1, stderr="Permission denied: current directory"
            )
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(kbw, "_git", windows_git)
    monkeypatch.chdir(wt)
    kbw._cleanup_worktree_workspace("t_cwd112425", str(wt))

    assert Path.cwd() == repo
    assert not wt.exists()


def test_cleanup_proceeds_when_cwd_was_deleted(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferred parent cleanup (#33774) runs after the child's scratch cwd was
    rmtree'd; a dead cwd must not preserve a clean, pushed worktree."""
    wt = _make_worktree(repo, "t_deadcwd113073")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    scratch.rmdir()

    kbw._cleanup_worktree_workspace("t_deadcwd113073", str(wt))

    assert not wt.exists()
    assert not _branch_exists(repo, "wt/t_deadcwd113073")


def test_cleanup_retries_worktree_removal_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brief Windows directory-handle delay gets one safe retry."""
    wt = _make_worktree(repo, "t_retry112425")
    real_git = kbw._git
    attempts = 0

    def delayed_remove(repo_root: Path, *args: str, timeout: int) -> subprocess.CompletedProcess:
        nonlocal attempts
        if args[:2] == ("worktree", "remove"):
            attempts += 1
            if attempts == 1:
                return subprocess.CompletedProcess(
                    ["git", *args], 1, stderr="Permission denied: handle pending"
                )
        return real_git(repo_root, *args, timeout=timeout)

    monkeypatch.setattr(kbw, "_git", delayed_remove)
    monkeypatch.setattr(kbw.time, "sleep", lambda _delay: None)
    kbw._cleanup_worktree_workspace("t_retry112425", str(wt))

    assert attempts == 2
    assert not wt.exists()


def test_dirty_worktree_preserved(repo: Path) -> None:
    wt = _make_worktree(repo, "t_bbbb2222")
    (wt / "wip.txt").write_text("uncommitted\n", encoding="utf-8")
    kbw._cleanup_worktree_workspace("t_bbbb2222", str(wt))
    assert wt.is_dir()
    assert (wt / "wip.txt").exists()


def test_unpushed_commits_preserved(repo: Path) -> None:
    wt = _make_worktree(repo, "t_cccc3333")
    (wt / "work.txt").write_text("committed but not pushed\n", encoding="utf-8")
    _git("-C", str(wt), "add", "work.txt")
    _git("-C", str(wt), "commit", "-m", "local work")
    kbw._cleanup_worktree_workspace("t_cccc3333", str(wt))
    assert wt.is_dir()


def test_custom_branch_survives_worktree_removal(repo: Path) -> None:
    wt = _make_worktree(repo, "t_dddd4444", branch="feature/custom")
    kbw._cleanup_worktree_workspace("t_dddd4444", str(wt), "feature/custom")
    assert not wt.exists()
    # only auto-generated wt/* branches are deleted
    assert _branch_exists(repo, "feature/custom")


def test_main_checkout_never_removed(repo: Path) -> None:
    kbw._cleanup_worktree_workspace("t_eeee5555", str(repo))
    assert repo.is_dir()
    assert (repo / "README.md").exists()


def test_non_git_dir_preserved(tmp_path: Path) -> None:
    plain = tmp_path / "not-a-worktree"
    plain.mkdir()
    kbw._cleanup_worktree_workspace("t_ffff6666", str(plain))
    assert plain.is_dir()


def test_tree_dirtied_between_check_and_removal_preserved(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU: a tree that becomes dirty after the pre-check is NOT removed.

    Simulates the race by making the pre-check see a clean tree while the
    tree is actually dirty when ``git worktree remove`` runs. Without
    ``--force``, git's own dirty guard re-verifies at removal time and the
    removal fails safe.
    """
    import cli

    wt = _make_worktree(repo, "t_gggg7777")
    (wt / "late-wip.txt").write_text("dirtied after the check\n", encoding="utf-8")
    # Pre-check lies (as if the file appeared just after it ran) — real git
    # must still refuse the removal.
    from hermes_cli import worktree_ops

    monkeypatch.setattr(worktree_ops, "_worktree_is_dirty", lambda _p, *_a, **_k: False)
    kbw._cleanup_worktree_workspace("t_gggg7777", str(wt))
    assert wt.is_dir()
    assert (wt / "late-wip.txt").exists()


# ---------------------------------------------------------------------------
# Lifecycle integration: complete / archive / deferred parents
# ---------------------------------------------------------------------------


def _worktree_task(conn, repo: Path, title: str = "wt-task") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title, assignee="worker")
    wt = _make_worktree(repo, tid)
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET workspace_kind='worktree', workspace_path=?, "
            "branch_name=? WHERE id=?",
            (str(wt), f"wt/{tid}", tid),
        )
    return tid, wt


def test_complete_task_reaps_clean_worktree(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.complete_task(conn, tid, summary="done")
    assert not wt.exists()
    assert not _branch_exists(repo, f"wt/{tid}")


def test_complete_task_preserves_dirty_worktree(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        (wt / "wip.txt").write_text("unsaved\n", encoding="utf-8")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.complete_task(conn, tid, summary="done")
    assert wt.is_dir()
    assert (wt / "wip.txt").exists()


def test_archive_task_reaps_clean_worktree(kanban_home: Path, repo: Path) -> None:
    with kbc.connect_closing() as conn:
        tid, wt = _worktree_task(conn, repo)
        assert kb.archive_task(conn, tid)
    assert not wt.exists()


def test_parent_worktree_deferred_until_children_done(
    kanban_home: Path, repo: Path
) -> None:
    with kbc.connect_closing() as conn:
        parent, parent_wt = _worktree_task(conn, repo, title="parent")
        child = kb.create_task(conn, title="child", assignee="worker")
        kb.link_tasks(conn, parent, child)

        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.claim_task(conn, parent, claimer="worker") is not None
        assert kb.complete_task(conn, parent, summary="parent done")
        # child still active -> parent worktree must survive for handoff
        assert parent_wt.is_dir()

        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (child,))
        assert kb.claim_task(conn, child, claimer="worker") is not None
        assert kb.complete_task(conn, child, summary="child done")
    # last child terminal -> deferred parent worktree reaped
    assert not parent_wt.exists()


def _running_scratch_parent(conn, title: str = "parent") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title)
    assert kb.claim_task(conn, tid) is not None  # -> running
    ws = Path(kbw.resolve_workspace(kb.get_task(conn, tid)))
    kbw.set_workspace_path(conn, tid, ws)
    return tid, ws


@pytest.mark.parametrize("live_status", ["running", "blocked", "review"])
def test_live_parent_scratch_survives_last_child_archived(
    kanban_home: Path, live_status: str
) -> None:
    """#133501: the deferred sweep must not reap a still-live parent's scratch.

    ``_try_cleanup_parent_workspaces`` (#33774) exists for a parent that is
    already terminal while children still need its handoff files. A parent
    still running/blocked/review owns its workspace until its own terminal
    transition, so archiving its last active child must not delete it.
    """
    with kbc.connect_closing() as conn:
        parent, ws = _running_scratch_parent(conn)
        (ws / "work.txt").write_text("in progress", encoding="utf-8")
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        if live_status == "blocked":
            assert kb.block_task(conn, parent, reason="waiting")
        elif live_status == "review":
            assert kb.request_review(conn, parent, summary="please review", force=True)
        assert kb.archive_task(conn, child)
        assert kb.get_task(conn, parent).status == live_status
    assert (ws / "work.txt").is_file()


def test_live_parent_worktree_survives_last_child_archived(
    kanban_home: Path, repo: Path
) -> None:
    """#133501, worktree flavour: a running parent's clean linked worktree —
    its worker's cwd — must not be removed because a child got archived."""
    with kbc.connect_closing() as conn:
        parent, parent_wt = _worktree_task(conn, repo, title="live parent")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.claim_task(conn, parent, claimer="worker") is not None
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        assert kb.archive_task(conn, child)
        assert kb.get_task(conn, parent).status == "running"
    assert parent_wt.is_dir()


def test_terminal_scratch_parent_still_swept_after_last_child(
    kanban_home: Path,
) -> None:
    """#33774 unchanged by the #133501 guard: a parent that finished while a
    child was still active still gets its scratch reaped by the last child's
    completion."""
    with kbc.connect_closing() as conn:
        parent, ws = _running_scratch_parent(conn)
        (ws / "handoff.txt").write_text("x", encoding="utf-8")
        child = kb.create_task(conn, title="probe")
        kb.link_tasks(conn, parent, child)
        assert kb.complete_task(conn, parent, summary="parent done")
        assert ws.is_dir()  # live child still needs the handoff files
        assert kb.archive_task(conn, child)
    assert not ws.exists()


# ---------------------------------------------------------------------------
# Merged-but-unpushed-branch work (squash/rebase merge, branch never pushed or deleted)
# ---------------------------------------------------------------------------


def _commit_in(wt: Path, name: str) -> str:
    (wt / name).write_text(name, encoding="utf-8")
    _git("-C", str(wt), "add", name)
    _git("-C", str(wt), "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-m", name)
    return _git("-C", str(wt), "rev-parse", "HEAD").strip()


def _land_as_squash(repo: Path, wt: Path, name: str) -> None:
    """Land the worktree's change on origin/main with a different SHA (squash-style)."""
    _git("-C", str(repo), "checkout", "-q", "--detach")
    if _branch_exists(repo, "main"):
        _git("-C", str(repo), "checkout", "-q", "main")
    (repo / name).write_text(name, encoding="utf-8")
    _git("-C", str(repo), "add", name)
    _git("-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-m", f"squash {name}")
    _git("-C", str(repo), "push", "origin", "HEAD")
    _git("-C", str(repo), "fetch", "origin")


def test_unpushed_but_patch_merged_worktree_removed(repo: Path) -> None:
    wt = _make_worktree(repo, "t_squash0001")
    _commit_in(wt, "feature.txt")
    assert kbw._worktree_work_is_integrated(wt) is False
    _land_as_squash(repo, wt, "feature.txt")
    assert kbw._worktree_work_is_integrated(wt) is True
    kbw._cleanup_worktree_workspace("t_squash0001", str(wt))
    assert not wt.exists()
    assert not _branch_exists(repo, "wt/t_squash0001")


def test_unpushed_unmerged_worktree_preserved(repo: Path) -> None:
    wt = _make_worktree(repo, "t_unmerged01")
    _commit_in(wt, "only-here.txt")
    kbw._cleanup_worktree_workspace("t_unmerged01", str(wt))
    assert wt.exists()
    assert _branch_exists(repo, "wt/t_unmerged01")


def test_merged_head_proof_removes_clean_worktree(repo: Path) -> None:
    wt = _make_worktree(repo, "t_prproof001")
    head = _commit_in(wt, "work.txt")
    kbw._cleanup_worktree_workspace("t_prproof001", str(wt), None, "0" * 40)
    assert wt.exists()  # receipt for a different head proves nothing
    kbw._cleanup_worktree_workspace("t_prproof001", str(wt), None, head)
    assert not wt.exists()


def test_dirty_worktree_preserved_even_when_merged(repo: Path) -> None:
    wt = _make_worktree(repo, "t_dirtymerged")
    head = _commit_in(wt, "work.txt")
    (wt / "scratch.txt").write_text("wip", encoding="utf-8")
    kbw._cleanup_worktree_workspace("t_dirtymerged", str(wt), None, head)
    assert wt.exists()


def test_accepted_merged_head_reads_latest_receipt(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="default")
        kb._append_event(conn, tid, "pr_acceptance", {"ok": True, "proof": "landed-commit", "head_sha": "a" * 40})
        assert kbw._accepted_merged_head(conn, tid) == "a" * 40
        kb._append_event(conn, tid, "pr_acceptance", {"ok": False, "head_sha": None})
        assert kbw._accepted_merged_head(conn, tid) is None
        kb._append_event(conn, tid, "pr_acceptance", {"ok": True, "proof": None, "head_sha": "b" * 40})
        assert kbw._accepted_merged_head(conn, tid) is None  # open-PR success is not a merge proof


def test_unpushed_merge_commit_only_range_is_preserved(repo: Path) -> None:
    """``git cherry`` prints nothing for a range of only merge commits, which
    must not read as integrated: the merge may carry conflict resolutions."""
    wt = _make_worktree(repo, "t_mergeonly01")
    _land_as_squash(repo, wt, "landed.txt")
    _git("-C", str(wt), "-c", "user.email=t@example.com", "-c", "user.name=t",
         "merge", "--no-ff", "-m", "local merge", "origin/main")
    assert _git("-C", str(wt), "cherry", "origin/main", "HEAD").strip() == ""
    assert kbw._worktree_work_is_integrated(wt) is False
    kbw._cleanup_worktree_workspace("t_mergeonly01", str(wt))
    assert wt.exists()
    assert _branch_exists(repo, "wt/t_mergeonly01")


def test_landed_patch_plus_local_merge_with_unique_work_is_preserved(repo: Path) -> None:
    """A squash-landed commit (``-`` in cherry) beside a local merge commit that
    carries extra work must not read as integrated: cherry skips the merge."""
    wt = _make_worktree(repo, "t_mixedmerge1")
    _commit_in(wt, "feature.txt")
    _land_as_squash(repo, wt, "other.txt")
    ident = ("-c", "user.email=t@example.com", "-c", "user.name=t")
    _git("-C", str(wt), *ident, "merge", "--no-ff", "--no-commit", "origin/main")
    (wt / "unique.txt").write_text("only in the merge", encoding="utf-8")
    _git("-C", str(wt), "add", "unique.txt")
    _git("-C", str(wt), *ident, "commit", "-m", "merge with extra work")
    _land_as_squash(repo, wt, "feature.txt")
    assert _git("-C", str(wt), "cherry", "origin/main", "HEAD").strip().startswith("-")
    assert kbw._worktree_work_is_integrated(wt) is False
    kbw._cleanup_worktree_workspace("t_mixedmerge1", str(wt))
    assert wt.exists()
    assert _branch_exists(repo, "wt/t_mixedmerge1")


def test_accepted_merged_head_accepts_green_merged_pr_proof(kanban_home: Path) -> None:
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="default")
        kb._append_event(conn, tid, "pr_acceptance", {"ok": True, "proof": "merged-head", "head_sha": "c" * 40})
        assert kbw._accepted_merged_head(conn, tid) == "c" * 40
