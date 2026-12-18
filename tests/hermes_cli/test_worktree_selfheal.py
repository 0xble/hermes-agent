"""Tests for git self-heal: atomic worktree-add failure cleanup + pack maintenance.

Regression for the Aug 2026 `hermes -w` timeout incident: 39 accumulated packs
slowed object lookups until `git worktree add` blew its 30s timeout, and the
timed-out add left a partially-materialized worktree plus a LOCKED admin entry
(lock pid = the live hermes process), poisoning every retry.

Two behaviors:
1. `_cleanup_failed_worktree_add` — removes the partial dir, the admin entry
   (even when LOCKED), and the orphaned branch, so a failed add is atomic.
2. `_maintain_pack_health` — repacks when *.pack count reaches the sprawl
   threshold; no-op below it.
"""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from tests.waiting import wait_until

import pytest


def _git(cwd, *args, check=True):
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False
    )
    if check:
        assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    (root / "f.txt").write_text("x\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


@contextmanager
def _in_progress_add(repo, env=None, expected_reason: str | None = "initializing", *, existing_branch=False):
    """Pause a real checkout in its smudge filter, while git holds index.lock."""
    marker = repo.parent / "checkout-started"
    slow_filter = repo.parent / "slow_filter.py"
    slow_filter.write_text(
        "import pathlib, sys, threading\n"
        f"pathlib.Path({str(marker)!r}).touch()\n"
        "threading.Event().wait()\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n", encoding="utf-8")
    (repo / ".gitattributes").write_text("f.txt filter=slow\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-qm", "slow checkout")
    wt = repo / ".worktrees" / "hermes-dead00"
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(slow_filter))}"
    if existing_branch:
        _git(repo, "branch", "-f", "hermes/hermes-dead00", "HEAD")
    branch_args = ["hermes/hermes-dead00"] if existing_branch else ["-b", "hermes/hermes-dead00"]
    proc = subprocess.Popen(
        ["git", "-c", f"filter.slow.smudge={command}", "worktree", "add", str(wt),
         *branch_args], cwd=repo, start_new_session=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    admin = repo / ".git" / "worktrees" / wt.name
    try:
        wait_until(marker.exists, timeout=20, what="git checkout smudge filter")
        if expected_reason is not None:
            assert (admin / "locked").read_text().strip() == expected_reason
        assert (admin / "index.lock").exists()
        yield wt, admin, proc
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
        # Reaping git alone does not reap its smudge-filter process group. The
        # holder probe can still see those dying descendants under parallel load.
        from hermes_cli._early_recovery import _held_open
        wait_until(lambda: _held_open(admin / "index.lock", wt, any_git=True) is False,
                   timeout=10, what="killed checkout process group to release its holders")


class TestCleanupFailedWorktreeAdd:
    def _simulate_timed_out_add(self, repo):
        with _in_progress_add(repo) as (wt, _admin, _proc):
            pass  # SIGKILL, not a synthetic Hermes lock or a post-checkout hook.
        return wt

    @pytest.mark.platforms("posix")
    def test_sweeps_dir_admin_entry_and_branch(self, repo):
        from hermes_cli.worktree_ops import _cleanup_failed_worktree_add

        wt = self._simulate_timed_out_add(repo)
        admin = repo / ".git" / "worktrees" / "hermes-dead00"
        assert admin.exists() and (admin / "locked").exists()

        _cleanup_failed_worktree_add(str(repo), wt, "hermes/hermes-dead00")

        assert not wt.exists(), "partial worktree dir must be removed"
        assert not admin.exists(), "LOCKED admin entry must be removed"
        branches = _git(repo, "branch", "--list", "hermes/hermes-dead00").stdout
        assert branches.strip() == "", "orphaned branch must be deleted"

    @pytest.mark.platforms("posix")
    def test_retry_succeeds_after_cleanup(self, repo):
        """The whole point: the same worktree name is creatable again."""
        from hermes_cli.worktree_ops import _cleanup_failed_worktree_add

        wt = self._simulate_timed_out_add(repo)
        _cleanup_failed_worktree_add(str(repo), wt, "hermes/hermes-dead00")

        result = _git(
            repo, "worktree", "add", str(wt), "-b", "hermes/hermes-dead00", check=False
        )
        assert result.returncode == 0, f"retry failed: {result.stderr}"

    @pytest.mark.parametrize("dir_removed", [False, True], ids=["before-delete", "after-delete"])
    @pytest.mark.platforms("posix")
    def test_remove_timeout_still_frees_registration_and_branch(self, repo, monkeypatch, dir_removed):
        """A remove that times out, before or after deleting the directory, must not strand its registration."""
        from hermes_cli import worktree_ops as ops

        wt = self._simulate_timed_out_add(repo)
        branch = "hermes/hermes-dead00"
        git = ops._git
        removes = []

        def first_remove_times_out(args, cwd, **kwargs):
            if args[:2] == ["worktree", "remove"]:
                removes.append(args)
                if len(removes) == 1:
                    if dir_removed:
                        shutil.rmtree(wt)
                    raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return git(args, cwd, **kwargs)

        monkeypatch.setattr(ops, "_git", first_remove_times_out)
        ops._cleanup_failed_worktree_add(str(repo), wt, branch)

        assert not wt.exists()
        assert wt.name not in _git(repo, "worktree", "list", "--porcelain").stdout
        assert not _git(repo, "branch", "--list", branch).stdout.strip()
        retry = _git(repo, "worktree", "add", str(wt), "-b", branch, check=False)
        assert retry.returncode == 0, f"retry failed: {retry.stderr}"

    @pytest.mark.platforms("posix")
    def test_remove_reported_as_timeout_spares_checkout_that_reused_the_path(self, repo, monkeypatch):
        """Git finished the remove but reported a timeout; a new checkout at the path is not ours."""
        from hermes_cli import worktree_ops as ops

        wt = self._simulate_timed_out_add(repo)
        git = ops._git

        def remove_then_path_reused(args, cwd, **kwargs):
            if args[:2] == ["worktree", "remove"]:
                git(args, cwd, **kwargs).check_returncode()
                _git(repo, "worktree", "add", "-b", "rival", str(wt))
                (wt / "work.txt").write_text("uncommitted\n", encoding="utf-8")
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return git(args, cwd, **kwargs)

        monkeypatch.setattr(ops, "_git", remove_then_path_reused)
        ops._cleanup_failed_worktree_add(str(repo), wt, "hermes/hermes-dead00")

        assert (wt / "work.txt").read_text(encoding="utf-8") == "uncommitted\n"
        assert _git(wt, "branch", "--show-current").stdout.strip() == "rival"
        assert not _git(repo, "branch", "--list", "hermes/hermes-dead00").stdout.strip()

    @pytest.mark.platforms("posix")
    def test_abandoned_initializing_add_is_swept_only_when_idle_and_old(self, repo):
        from hermes_cli.worktree_sweep import execute_plan, plan_sweep

        settings = {"archive_dirty": True, "archive_max_file_mb": 50,
                    "archive_retention_days": 30, "max_total_gb": 0}

        def age(wt, admin):
            stamp = time.time() - 100 * 3600
            for item in [*wt.rglob("*"), *admin.rglob("*"), wt]:
                os.utime(item, (stamp, stamp))

        with _in_progress_add(repo) as (wt, admin, _proc):
            age(wt, admin)
            execute_plan(str(repo), plan_sweep(str(repo), settings=settings), settings)
            assert wt.exists(), "even an aged initializing tree with live git must survive"
            assert (admin / "locked").read_text().strip() == "initializing"

        # The process is dead, but the ordinary young-tree gate still applies.
        wt.touch()
        execute_plan(str(repo), plan_sweep(str(repo), settings=settings), settings)
        assert wt.exists(), "a fresh initializing tree must survive"

        age(wt, admin)
        (admin / "locked").touch()
        execute_plan(str(repo), plan_sweep(str(repo), settings=settings), settings)
        assert wt.exists(), "a freshly restarted add in an old directory must survive"

        age(wt, admin)
        present = {str(p.relative_to(wt)): p.read_text() for p in wt.rglob("*")
                   if p.is_file() and p.name != ".git"}
        execute_plan(str(repo), plan_sweep(str(repo), settings=settings), settings)
        assert not wt.exists(), "an aged abandoned git initializing tree must be reclaimed"
        assert not admin.exists()
        assert not _git(repo, "branch", "--list", "hermes/hermes-dead00").stdout.strip()
        ref = "refs/hermes/archive/hermes-dead00"
        for name, contents in present.items():
            assert _git(repo, "show", f"{ref}:{name}").stdout == contents
        assert not _git(repo, "ls-tree", f"{ref}^2").stdout, "missing index must archive as empty"

    @pytest.mark.platforms("posix")
    def test_add_timeout_reaps_checkout_before_cleanup_and_named_retry(self, repo, monkeypatch):
        import json
        import psutil
        from hermes_cli import worktree_ops as ops

        marker = repo.parent / "timed-out-checkout.json"
        slow_filter = repo.parent / "timeout_filter.py"
        slow_filter.write_text(
            "import json, pathlib, psutil, threading\n"
            "process = psutil.Process()\n"
            "family = []\n"
            f"while process is not None and process.pid != {os.getpid()}:\n"
            "    family.append((process.pid, process.create_time()))\n"
            "    process = process.parent()\n"
            f"pathlib.Path({str(marker)!r}).write_text(json.dumps(family))\n"
            "threading.Event().wait()\n", encoding="utf-8")
        (repo / ".gitattributes").write_text("f.txt filter=slow\n", encoding="utf-8")
        _git(repo, "add", ".gitattributes")
        _git(repo, "commit", "-qm", "slow checkout")
        command = f"{shlex.quote(sys.executable)} {shlex.quote(str(slow_filter))}"
        git = ops._git
        wt = repo / ".worktrees" / "timeout-retry"
        branch = "hermes/timeout-retry"
        admin = repo / ".git" / "worktrees" / wt.name

        def timed_add(args, cwd, **kwargs):
            if "worktree" in args and "add" in args:
                args = ["-c", f"filter.slow.smudge={command}", *args]
                kwargs["timeout"] = 2
            return git(args, cwd, **kwargs)

        def survivors():
            live = []
            for pid, created in json.loads(marker.read_text(encoding="utf-8")):
                try:
                    process = psutil.Process(pid)
                    if process.create_time() == created and process.status() != psutil.STATUS_ZOMBIE:
                        live.append(process)
                except psutil.NoSuchProcess:
                    pass
            return live

        try:
            monkeypatch.setattr(ops, "_git", timed_add)
            assert ops._worktree_add(str(repo), wt, branch, "HEAD", "HEAD") is None
            assert marker.exists(), "timeout must interrupt the live smudge-filter checkout"
            assert not wt.exists(), "timeout must clean the partial checkout without a second sweep"
            assert not admin.exists(), "timeout must release the initializing lock and admin entry"
            assert not _git(repo, "branch", "--list", branch).stdout.strip()
            wait_until(lambda: not survivors(), timeout=10, what="timed-out add's whole process tree")
            monkeypatch.setattr(ops, "_git", git)
            assert ops._worktree_add(str(repo), wt, branch, "HEAD", "HEAD")
            assert _git(wt, "status", "--porcelain").stdout == ""
        finally:
            # RED must not leak the very checkout descendants this regression detects.
            if marker.exists():
                for process in survivors():
                    try:
                        process.kill()
                    except psutil.NoSuchProcess:
                        pass
                wait_until(lambda: not survivors(), timeout=10, what="test checkout descendants to exit")

    def test_worktree_git_uses_c_locale(self, repo, monkeypatch):
        from hermes_cli import worktree_ops as ops

        for key in ("LANG", "LC_ALL", "LANGUAGE"):
            monkeypatch.setenv(key, "de_DE.UTF-8")
        popen = subprocess.Popen
        seen = []

        def observe(argv, **kwargs):
            if "worktree" in argv and any(op in argv for op in ("add", "lock", "unlock")):
                env = kwargs.get("env") or os.environ
                assert env.get("LC_ALL") == "C"
                assert env.get("LANGUAGE", "C") == "C"
                seen.append(argv[argv.index("worktree") + 1])
            return popen(argv, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", observe)
        wt = repo / ".worktrees" / "hermes-locale"
        assert ops._worktree_add(str(repo), wt, "hermes/locale", "HEAD", "HEAD")
        assert ops._git(["worktree", "lock", "--reason", f"hermes pid={os.getpid()}",
                         str(wt)], str(repo)).returncode == 0
        assert ops._retain_worktree_for_session(str(repo), str(wt), "session", repo / "state.db")
        from hermes_cli import web_git
        web_wt = repo / ".worktrees" / "web-locale"
        code, _, error = web_git._git(str(repo), ["worktree", "add", "-b", "web/locale", str(web_wt)])
        assert code == 0, error
        assert seen == ["add", "lock", "unlock", "lock", "add"]
        assert os.environ["LC_ALL"] == "de_DE.UTF-8", "do not mutate the caller's locale"

    @pytest.mark.parametrize("action", ["cleanup", "retry", "sweep"])
    @pytest.mark.platforms("posix")
    def test_translated_locale_killed_add_is_reclaimed(self, repo, monkeypatch, action):
        from hermes_cli._subprocess_compat import noninteractive_repo_git_env
        from hermes_cli import worktree_ops as ops
        from hermes_cli.worktree_sweep import execute_plan, plan_sweep

        # Availability means git actually translates, not merely that locale -a lists it.
        baseline = {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}
        english = subprocess.run(["git", "worktree", "-h"], cwd=repo, env=baseline,
                                 capture_output=True, text=True, check=False).stdout
        for candidate in ("de_DE.UTF-8", "fr_FR.UTF-8", "es_ES.UTF-8", "zh_CN.UTF-8"):
            env = {**os.environ, "LC_ALL": candidate, "LANG": candidate,
                   "LANGUAGE": candidate.split("_")[0]}
            translated = subprocess.run(["git", "worktree", "-h"], cwd=repo, env=env,
                                        capture_output=True, text=True, check=False).stdout
            if translated and translated != english:
                break
        else:
            pytest.skip("git has no available translated locale")
        for key in ("LANG", "LC_ALL", "LANGUAGE"):
            monkeypatch.setenv(key, env[key])
        wt = repo / ".worktrees" / "hermes-dead00"
        branch = "hermes/hermes-dead00"
        reasons = []

        def killed_add(add_env):
            with _in_progress_add(repo, add_env, expected_reason=None, existing_branch=action == "retry") as (_, admin, _):
                reasons.append((admin / "locked").read_text().strip())
            return admin

        if action == "retry":
            git = ops._git
            attempts = []
            bases = []

            def interrupt_first(args, cwd, **kwargs):
                if "branch" in args and "-D" not in args:
                    bases.append(args[-1])
                if "add" in args and "worktree" in args:
                    attempts.append(args[-1])
                    if len(attempts) == 1:
                        killed_add(kwargs["env"])
                        return subprocess.CompletedProcess(args, -9, "", "killed checkout")
                return git(args, cwd, **kwargs)

            monkeypatch.setattr(ops, "_git", interrupt_first)
            assert ops._worktree_add(str(repo), wt, branch, "main", "main")
            assert attempts == [branch, branch]
            assert bases == ["main", "HEAD"]
            assert _git(wt, "status", "--porcelain").returncode == 0
        else:
            admin = killed_add(noninteractive_repo_git_env(repo))
            if action == "cleanup":
                ops._cleanup_failed_worktree_add(str(repo), wt, branch)
            else:
                stamp = time.time() - 100 * 3600
                for item in [*wt.rglob("*"), *admin.rglob("*"), wt]:
                    os.utime(item, (stamp, stamp))
                settings = {"archive_dirty": True, "archive_max_file_mb": 50,
                            "archive_retention_days": 30, "max_total_gb": 0}
                execute_plan(str(repo), plan_sweep(str(repo), settings=settings), settings)
            assert not wt.exists(), "killed add must not leave a locale-dependent lock"
            assert not admin.exists()
            assert not _git(repo, "branch", "--list", branch).stdout.strip()
        assert reasons == ["initializing"]

    @pytest.mark.platforms("posix")
    def test_failed_add_keeps_another_launchers_initializing_checkout(self, repo):
        from hermes_cli import worktree_ops as ops

        with _in_progress_add(repo) as (wt, admin, _proc):
            ops._cleanup_failed_worktree_add(str(repo), wt, "hermes/hermes-dead00")
            assert wt.exists(), "the losing launch must not remove the winner's checkout"
            assert (admin / "locked").read_text().strip() == "initializing"
            assert (admin / "index.lock").exists()

    @pytest.mark.parametrize("locked", [False, True])
    def test_failed_add_keeps_another_launchers_completed_checkout(self, repo, locked):
        from hermes_cli import worktree_ops as ops

        wt = repo / ".worktrees" / "shared-name"
        branch = "hermes/shared-name"
        _git(repo, "worktree", "add", str(wt), "-b", branch)
        note = wt / "winner.txt"
        note.write_text("winner's work\n", encoding="utf-8")
        reason = f"hermes pid={os.getppid()}"
        if locked:
            _git(repo, "worktree", "lock", "--reason", reason, str(wt))
            # Direct error cleanup must respect the holder as well as admission.
            ops._cleanup_failed_worktree_add(str(repo), wt, branch)
        assert ops._worktree_add(str(repo), wt, branch, "main", "main") is None
        assert note.read_text(encoding="utf-8") == "winner's work\n"
        assert _git(repo, "branch", "--list", branch).stdout.strip()
        if locked:
            assert (repo / ".git" / "worktrees" / wt.name / "locked").read_text().strip() == reason

    @pytest.mark.parametrize("base", ["HEAD", "main"])
    def test_named_add_preserves_preexisting_branch_commits(self, repo, monkeypatch, base):
        from hermes_cli import worktree_ops as ops

        branch = "hermes/existing-name"
        _git(repo, "checkout", "-qb", branch)
        (repo / "unique.txt").write_text("user's only copy\n", encoding="utf-8")
        _git(repo, "add", "unique.txt")
        _git(repo, "commit", "-qm", "unique user commit")
        original = _git(repo, "rev-parse", branch).stdout.strip()
        _git(repo, "checkout", "main")
        wt = repo / ".worktrees" / "existing-name"
        messages = []
        monkeypatch.setattr(ops, "_cprint", messages.append)

        result = ops._worktree_add(str(repo), wt, branch, base, base)

        assert _git(repo, "rev-parse", "--verify", branch, check=False).stdout.strip() == original, (
            "a failed named add must never delete or replace a pre-existing branch")
        assert result is None, "existing branch names are refused rather than silently reused"
        assert not wt.exists()
        assert any("branch already exists" in text.lower() for text in messages)
        assert _git(repo, "show", f"{branch}:unique.txt").stdout == "user's only copy\n"

    def _unreadable_remote_base(self, repo):
        good = _git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / "missing.txt").write_text("remote-only blob\n", encoding="utf-8")
        _git(repo, "add", "missing.txt")
        _git(repo, "commit", "-qm", "remote commit")
        bad = _git(repo, "rev-parse", "HEAD").stdout.strip()
        blob = _git(repo, "rev-parse", "HEAD:missing.txt").stdout.strip()
        _git(repo, "reset", "--hard", good)
        _git(repo, "update-ref", "refs/remotes/origin/main", bad)
        (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
        return good, bad

    @pytest.mark.platforms("windows")
    def test_initializing_checkout_fails_closed_on_windows(self, repo, monkeypatch):
        from hermes_cli import _early_recovery
        from hermes_cli import worktree_ops as ops

        wt = repo / ".worktrees" / "windows-initializing"
        branch = "hermes/windows-initializing"
        _git(repo, "worktree", "add", str(wt), "-b", branch)
        _git(repo, "worktree", "lock", "--reason", "initializing", str(wt))

        def unsupported_probe(*args, **kwargs):
            pytest.fail("Windows must not use the POSIX holder probe")

        monkeypatch.setattr(_early_recovery, "_held_open", unsupported_probe)
        assert ops._initializing_worktree_is_dead(str(wt)) is False
        ops._cleanup_failed_worktree_add(str(repo), wt, branch)
        assert wt.exists()
        assert (repo / ".git" / "worktrees" / wt.name / "locked").read_text().strip() == "initializing"
        assert _git(repo, "branch", "--list", branch).stdout.strip()

    @pytest.mark.parametrize("completed", [False, True])
    def test_named_add_preserves_concurrent_same_base_branch(self, repo, monkeypatch, completed):
        from hermes_cli import worktree_ops as ops

        wt = repo / ".worktrees" / "loser"
        winner = repo / ".worktrees" / "winner"
        branch = "hermes/shared-branch"
        git = ops._git
        raced = False

        def create_competing_branch(args, cwd, **kwargs):
            nonlocal raced
            creates_branch = "-b" in args or "branch" in args
            if not raced and creates_branch:
                raced = True
                if completed:
                    _git(repo, "worktree", "add", str(winner), "-b", branch, "HEAD")
                else:
                    _git(repo, "branch", branch, "HEAD")
            return git(args, cwd, **kwargs)

        monkeypatch.setattr(ops, "_git", create_competing_branch)
        assert ops._worktree_add(str(repo), wt, branch, "HEAD", "HEAD") is None
        assert raced
        assert _git(repo, "rev-parse", branch).stdout == _git(repo, "rev-parse", "HEAD").stdout
        assert not wt.exists()
        if completed:
            assert _git(winner, "status", "--porcelain").stdout == ""

    @pytest.mark.parametrize("error", [KeyboardInterrupt, subprocess.TimeoutExpired])
    def test_add_reap_timeout_preserves_original_exception(self, monkeypatch, error):
        from hermes_cli import worktree_ops as ops

        original = error() if error is KeyboardInterrupt else error("git", 120)

        class UnreapedProcess:
            pid = 424242

            def communicate(self, timeout):
                raise original

            def wait(self, timeout):
                raise subprocess.TimeoutExpired("reap", timeout)

        from hermes_cli import process_identity

        # The tree-timeout path spawns through the owned-child seam and releases its group after.
        monkeypatch.setattr(process_identity, "spawn_owned", lambda *args, **kwargs: UnreapedProcess())
        monkeypatch.setattr(process_identity, "release_process_group_once_empty", lambda *args, **kwargs: None)
        monkeypatch.setattr(ops, "kill_and_drain", lambda *args: None)

        with pytest.raises(error) as raised:
            ops._git(["worktree", "add"], None, tree_timeout=True)
        assert raised.value is original

    def test_unreadable_remote_base_falls_back_without_orphan_branch(self, repo, monkeypatch):
        from hermes_cli import worktree_ops as ops

        good, _ = self._unreadable_remote_base(repo)
        wt = repo / ".worktrees" / "blob-fallback"
        branch = "hermes/blob-fallback"
        git = ops._git
        failures = []

        def observe(args, cwd, **kwargs):
            result = git(args, cwd, **kwargs)
            if "worktree" in args and "add" in args and result.returncode:
                failures.append(result.stderr)
                assert not wt.exists(), "Git must have rolled back its own failed checkout"
                assert not (repo / ".git" / "worktrees" / wt.name).exists()
            return result

        monkeypatch.setattr(ops, "_git", observe)
        result = ops._worktree_add(str(repo), wt, branch, "origin/main", "origin/main")

        assert failures, "exercise a real non-zero Git checkout, not a timeout"
        assert result == ("HEAD", "HEAD (fallback — remote base failed)")
        assert _git(wt, "rev-parse", "HEAD").stdout.strip() == good
        assert _git(wt, "status", "--porcelain").stdout == ""
        assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/hermes/").stdout.splitlines() == [
            f"refs/heads/{branch}"]
        assert _git(repo, "reflog", "show", "--format=%gs", branch).stdout.splitlines() == [
            "branch: Created from HEAD"]

    def test_same_name_retry_after_ordinary_checkout_failure(self, repo):
        from hermes_cli import worktree_ops as ops

        good, bad = self._unreadable_remote_base(repo)
        _git(repo, "update-ref", "refs/heads/main", bad)
        wt = repo / ".worktrees" / "blob-retry"
        branch = "hermes/blob-retry"

        assert ops._worktree_add(str(repo), wt, branch, "HEAD", "HEAD") is None
        assert not wt.exists()
        assert not (repo / ".git" / "worktrees" / wt.name).exists()
        assert not _git(repo, "branch", "--list", branch).stdout.strip()
        _git(repo, "update-ref", "refs/heads/main", good)

        assert ops._worktree_add(str(repo), wt, branch, "HEAD", "HEAD") == ("HEAD", "HEAD")
        assert _git(wt, "status", "--porcelain").stdout == ""

    def test_failed_add_preserves_temporarily_moved_worktree(self, repo):
        from hermes_cli import worktree_ops as ops

        _, bad = self._unreadable_remote_base(repo)
        original = repo / ".worktrees" / "held"
        _git(repo, "worktree", "add", "-b", "held", str(original))
        held = original.rename(repo.parent / "hold")
        wt = repo / ".worktrees" / "failed"
        _git(repo, "update-ref", "refs/heads/main", bad)
        assert ops._worktree_add(str(repo), wt, "hermes/failed", "HEAD", "HEAD") is None
        assert not wt.exists()
        held.rename(original)
        assert _git(original, "branch", "--show-current").stdout.strip() == "held"

    def test_failed_add_preserves_worktree_moved_from_the_same_path(self, repo):
        from hermes_cli import worktree_ops as ops

        wt = repo / ".worktrees" / "failed"
        _git(repo, "worktree", "add", "-b", "held", str(wt))
        held = wt.rename(repo.parent / "hold")
        assert ops._worktree_add(str(repo), wt, "hermes/failed", "HEAD", "HEAD") is None
        assert not wt.exists()
        assert not _git(repo, "branch", "--list", "hermes/failed").stdout.strip()
        held.rename(wt)
        assert _git(wt, "branch", "--show-current").stdout.strip() == "held"

    @pytest.mark.platforms("macos")
    def test_failed_add_preserves_worktree_moved_from_a_differently_cased_path(self, repo):
        """macOS's default filesystem treats both spellings as one path, and so does Git."""
        from hermes_cli import worktree_ops as ops

        original = repo / ".worktrees" / "Failed"
        _git(repo, "worktree", "add", "-b", "held", str(original))
        held = original.rename(repo.parent / "hold")
        wt = repo / ".worktrees" / "failed"
        assert ops._worktree_add(str(repo), wt, "hermes/failed", "HEAD", "HEAD") is None
        assert not wt.exists()
        held.rename(original)
        assert _git(original, "branch", "--show-current").stdout.strip() == "held"

    def test_branch_timeout_preserves_concurrent_same_base_branch(self, repo, monkeypatch):
        from hermes_cli import worktree_ops as ops

        wt = repo / ".worktrees" / "loser"
        branch = "hermes/winner"
        real_git = ops._git

        def competing_branch_then_timeout(args, cwd, **kwargs):
            if "branch" in args and "-D" not in args:
                _git(repo, "branch", branch, "HEAD")
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return real_git(args, cwd, **kwargs)

        monkeypatch.setattr(ops, "_git", competing_branch_then_timeout)
        assert ops._worktree_add(str(repo), wt, branch, "HEAD", "HEAD") is None
        assert not wt.exists()
        assert _git(repo, "rev-parse", "--verify", branch).stdout == _git(repo, "rev-parse", "HEAD").stdout

    def test_branch_created_before_timeout_is_removed(self, repo, monkeypatch):
        from hermes_cli import worktree_ops as ops

        wt = repo / ".worktrees" / "branch-timeout"
        branch = "hermes/branch-timeout"
        real_git = ops._git
        timed_out = False

        def branch_then_timeout(args, cwd, **kwargs):
            nonlocal timed_out
            if not timed_out and "branch" in args and branch in args:
                timed_out = True
                result = real_git(args, cwd, **kwargs)
                assert result.returncode == 0
                raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 120))
            return real_git(args, cwd, **kwargs)

        monkeypatch.setattr(ops, "_git", branch_then_timeout)
        assert ops._worktree_add(str(repo), wt, branch, "HEAD", "HEAD") is None
        assert not wt.exists()
        assert not _git(repo, "branch", "--list", branch).stdout.strip()

    def test_noop_when_nothing_exists(self, repo):
        """Fail-soft on an error path where git never created anything."""
        from hermes_cli.worktree_ops import _cleanup_failed_worktree_add

        _cleanup_failed_worktree_add(
            str(repo), repo / ".worktrees" / "never-existed", "hermes/never-existed"
        )  # must not raise


class TestMaintainPackHealth:
    def _pack_count(self, repo):
        return len(list((repo / ".git" / "objects" / "pack").glob("*.pack")))

    def _make_packs(self, repo, n):
        """Create exactly n distinct packs via git pack-objects (deterministic
        across git versions — incremental `git repack` consolidates small
        packs on newer CI git builds, which made the count nondeterministic)."""
        pack_dir = repo / ".git" / "objects" / "pack"
        pack_dir.mkdir(parents=True, exist_ok=True)
        for i in range(n):
            (repo / f"p{i}.txt").write_text(f"{i}\n")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", f"c{i}")
            sha = _git(repo, "rev-parse", "HEAD^{commit}").stdout.strip()
            # One pack per commit object: pipe the sha into pack-objects.
            subprocess.run(
                ["git", "pack-objects", "-q", str(pack_dir / f"tpack{i}")],
                input=f"{sha}\n", cwd=str(repo), capture_output=True, text=True, check=True,
            )
        return self._pack_count(repo)

    def test_repacks_at_threshold(self, repo, monkeypatch):
        import cli
        from hermes_cli import worktree_ops

        made = self._make_packs(repo, 12)
        # Behavior contract, not a snapshot: the geometric repack leaves a size progression
        # (plus a cruft pack on newer git), so the exact count varies by git build. What must
        # hold: sprawl went DOWN and lookups now go through one multi-pack-index.
        threshold = 2
        monkeypatch.setattr(worktree_ops, "_PACK_SPRAWL_THRESHOLD", threshold)
        assert made > threshold, f"fixture failed to produce sprawl (made={made})"

        cli._maintain_pack_health(str(repo))

        after = self._pack_count(repo)
        assert after < made, f"pack count must strictly decrease (made={made}, after={after})"
        assert (repo / ".git" / "objects" / "pack" / "multi-pack-index").exists()

    def test_noop_below_threshold(self, repo, monkeypatch):
        import cli
        from hermes_cli import worktree_ops

        made = self._make_packs(repo, 2)
        monkeypatch.setattr(worktree_ops, "_PACK_SPRAWL_THRESHOLD", 50)

        cli._maintain_pack_health(str(repo))

        assert self._pack_count(repo) == made, "below threshold must be a no-op"

    def test_fail_soft_on_missing_pack_dir(self, tmp_path):
        from cli import _maintain_pack_health

        _maintain_pack_health(str(tmp_path / "not-a-repo"))  # must not raise

    def test_pass_refreshes_a_stale_graph_in_a_treeless_clone_without_fetching(self, tmp_path):
        """A graph that stopped covering HEAD makes every ``git tag --merged HEAD`` walk the gap. In a
        partial clone over a Bloom graph, a write that recomputes changed paths lazy-fetches the tree
        of every new commit (#127711): the refresh must write the graph and download nothing. Run from
        a linked worktree, whose ``.git`` is a file: the object store is the clone's."""
        import os
        import time

        from hermes_cli import worktree_ops

        src = tmp_path / "src"
        src.mkdir()
        _git(src, "init", "-q")
        _git(src, "config", "uploadpack.allowFilter", "true")

        def commits(start, n):
            for i in range(start, start + n):
                (src / f"d{i % 3}").mkdir(exist_ok=True)
                (src / f"d{i % 3}" / f"f{i}").write_text(f"{i}\n")
                _git(src, "add", "-A")
                _git(src, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "maintenance.auto=false",
                     "-c", "gc.auto=0", "commit", "-qm", f"c{i}")

        commits(0, 8)
        clone = tmp_path / "clone"
        _git(tmp_path, "clone", "-q", "--filter=tree:0", "--no-checkout", src.as_uri(), str(clone))
        _git(clone, "commit-graph", "write", "--reachable", "--split", "--changed-paths", "--no-progress")
        commits(8, 8)
        _git(clone, "-c", "fetch.writeCommitGraph=false", "-c", "maintenance.auto=false", "-c", "gc.auto=0",
             "fetch", "-q", "origin")
        _git(clone, "update-ref", "HEAD", "FETCH_HEAD")
        info = clone / ".git" / "objects" / "info"
        old = time.time() - 3 * 86400
        for graph in (info / "commit-graphs").iterdir():
            os.utime(graph, (old, old))
        linked = tmp_path / "linked"
        _git(clone, "worktree", "add", "-q", "--no-checkout", "--detach", str(linked), "HEAD")
        packs = sorted((clone / ".git" / "objects" / "pack").glob("*.pack"))

        worktree_ops._maintain_pack_health(str(linked))

        assert (info / "commit-graphs" / "commit-graph-chain").stat().st_mtime > time.time() - 300
        assert (clone / ".git" / "hermes-commit-graph.fresh").is_file()
        assert sorted((clone / ".git" / "objects" / "pack").glob("*.pack")) == packs, "the write lazy-fetched"
        _git(clone, "commit-graph", "verify")


class TestRepackStampede:
    """Regression for the Sep 2026 shared-clone incident: every ``hermes -w`` launch started its
    own full repack, and a timed-out repack left ``pack-objects`` running for days."""

    def test_one_repack_per_clone_per_interval(self, repo, monkeypatch):
        from hermes_cli import worktree_ops

        monkeypatch.setattr(worktree_ops, "_PACK_SPRAWL_THRESHOLD", 0)
        runs: list = []
        monkeypatch.setattr(worktree_ops, "_run_bounded_repack", lambda root: runs.append(root))

        for _ in range(3):  # three concurrent-ish launches sharing the clone
            worktree_ops._maintain_pack_health(str(repo))
        assert runs == [str(repo)], "N launches inside the interval must produce exactly one repack"

        # A stale stamp (older than the interval) hands the slot to the next launch.
        monkeypatch.setattr(worktree_ops, "_REPACK_MIN_INTERVAL", 0)
        worktree_ops._maintain_pack_health(str(repo))
        assert len(runs) == 2

    @pytest.mark.platforms("linux")
    def test_timeout_kills_the_whole_repack_tree(self, tmp_path, monkeypatch):
        import os
        import time

        from hermes_cli import worktree_ops

        # A stand-in ``git`` that forks a long-lived grandchild, the way repack forks pack-objects.
        shim_dir = tmp_path / "bin"
        shim_dir.mkdir()
        pidfile = tmp_path / "grandchild.pid"
        shim = shim_dir / "git"
        shim.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n")
        shim.chmod(0o755)
        monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setattr(worktree_ops, "_REPACK_TIMEOUT", 1)

        worktree_ops._run_bounded_repack(str(tmp_path))

        grandchild = int(pidfile.read_text().strip())
        deadline = time.time() + 5
        while time.time() < deadline:
            if not Path(f"/proc/{grandchild}").exists():
                return
            time.sleep(0.05)
        subprocess.run(["kill", "-9", str(grandchild)], check=False)
        pytest.fail("pack-objects stand-in survived the repack timeout")
