"""Holder-scoped packs and conservative repository-scoped Linux lock cleanup."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from hermes_cli import _git_process_scope as scopeprobe
from hermes_cli import gitlock


def _repo(root: Path) -> Path:
    (root / ".git" / "objects" / "pack").mkdir(parents=True)
    (root / ".git" / "refs").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    return root


def _process(proc_root: Path, pid: int, cwd: Path, *, name: str = "git",
             argv: tuple[str, ...] = ("git", "fetch", "origin"), env: tuple[str, ...] = ()) -> Path:
    proc = proc_root / str(pid)
    proc.mkdir(parents=True)
    (proc / "comm").write_text(name + "\n")
    (proc / "cwd").symlink_to(cwd, target_is_directory=True)
    (proc / "cmdline").write_bytes(b"\0".join(os.fsencode(x) for x in argv) + b"\0")
    (proc / "environ").write_bytes(b"\0".join(os.fsencode(x) for x in env) + b"\0")
    (proc / "fd").mkdir()
    (proc / "maps").write_text("")
    return proc


@pytest.fixture
def scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(scopeprobe, "_PROC_ROOT", proc_root)
    monkeypatch.setattr(scopeprobe, "_linux_process_scope", True)
    # Static fake /proc never changes between scans; retrying a persistent veto only adds time.
    monkeypatch.setattr(scopeprobe, "INSPECTION_RETRY_SECONDS", 0.0)
    return proc_root, _repo(tmp_path / "ours"), _repo(tmp_path / "other")


def _aged(path: Path) -> Path:
    path.write_bytes(b"abandoned")
    stamp = time.time() - 3600
    os.utime(path, (stamp, stamp))
    return path


def test_unrelated_git_does_not_veto_tmp_pack_cleanup(scope):
    table, ours, other = scope
    _process(table, 123, other)
    pack = _aged(ours / ".git" / "objects" / "pack" / "tmp_pack_dead")

    assert gitlock.clear_stale_tmp_packs(ours) == [str(pack)]
    assert not pack.exists()


def test_target_git_still_protects_tmp_pack(scope):
    table, ours, _ = scope
    _process(table, 123, ours)
    pack = _aged(ours / ".git" / "objects" / "pack" / "tmp_pack_live")

    assert gitlock.clear_stale_tmp_packs(ours) == []
    assert pack.exists()


def _isolated_env(extra: tuple[tuple[str, str], ...] = ()) -> tuple[str, ...]:
    """The environment every Hermes-internal git child carries (noninteractive_git_env)."""
    from hermes_cli._subprocess_compat import noninteractive_git_env

    env = noninteractive_git_env({"HOME": "/nonexistent"})
    count = int(env["GIT_CONFIG_COUNT"])
    for offset, (key, value) in enumerate(extra):
        env[f"GIT_CONFIG_KEY_{count + offset}"], env[f"GIT_CONFIG_VALUE_{count + offset}"] = key, value
    env["GIT_CONFIG_COUNT"] = str(count + len(extra))
    return tuple(f"{k}={v}" for k, v in env.items())


def test_unrelated_hermes_git_with_isolated_config_does_not_veto_tmp_pack_cleanup(scope):
    """Nightly 46817942119: a concurrent test's updater git (isolated config env, another repo)
    read as unknown ownership for the whole retry budget and stranded 8 dead tmp packs."""
    table, ours, other = scope
    _process(table, 123, other, env=_isolated_env())
    pack = _aged(ours / ".git" / "objects" / "pack" / "tmp_pack_dead")

    assert gitlock.clear_stale_tmp_packs(ours) == [str(pack)]


@pytest.mark.parametrize("cwd_is_target,extra,swept", [
    (True, (), False),                                   # our own isolated git still protects its pack
    (False, (("core.worktree", "/elsewhere"),), False),  # a config key that may move ownership stays unknown
])
def test_isolated_config_env_keeps_vetoes_that_matter(scope, cwd_is_target, extra, swept):
    table, ours, other = scope
    _process(table, 123, ours if cwd_is_target else other, env=_isolated_env(extra))
    pack = _aged(ours / ".git" / "objects" / "pack" / "tmp_pack_live")

    assert gitlock.clear_stale_tmp_packs(ours) == []
    assert pack.exists()


@pytest.mark.parametrize("marker,value", [
    ("GIT_CONFIG_GLOBAL", "/elsewhere/gitconfig"),  # neutral pairs, but an external config is read
    ("GIT_CONFIG_SYSTEM", "/elsewhere/gitconfig"),
    ("GIT_CONFIG_NOSYSTEM", None),                  # isolation marker absent
])
def test_neutral_config_pairs_without_the_isolation_block_keep_the_veto(scope, marker, value):
    table, ours, other = scope
    env = [item for item in _isolated_env() if not item.startswith(f"{marker}=")]
    if value is not None:
        env.append(f"{marker}={value}")
    _process(table, 123, other, env=tuple(env))
    pack = _aged(ours / ".git" / "objects" / "pack" / "tmp_pack_live")

    assert gitlock.clear_stale_tmp_packs(ours) == []
    assert pack.exists()


@pytest.mark.parametrize("state,threads,swept", [
    ("Z (zombie)", "1", True),     # exited Git awaiting reap: no cwd/environ/fd, holds nothing
    ("R (running)", "1", False),   # live but uninspectable: unknown ownership keeps the veto
    ("Z (zombie)", "3", False),    # zombie leader with live threads is still running
])
def test_exited_git_zombie_does_not_veto_but_live_uninspectable_does(scope, monkeypatch, state, threads, swept):
    """Linux nightly 38689220608: concurrent workers' Git children exit between our comm read and
    the cwd/environ read; each such zombie used to veto one candidate and leave it behind."""
    table, ours, _ = scope
    proc = _process(table, 321, ours)
    (proc / "cwd").unlink()          # the kernel drops cwd/environ/fd once a process exits
    (proc / "environ").unlink()
    (proc / "status").write_text(f"Name:\tgit\nState:\t{state}\nThreads:\t{threads}\n")
    pack = _aged(ours / ".git" / "objects" / "pack" / "tmp_pack_dead")

    assert gitlock.clear_stale_tmp_packs(ours) == ([str(pack)] if swept else [])
    assert pack.exists() is not swept


def test_transient_proc_inspection_is_retried_before_veto(scope, monkeypatch):
    _, ours, _ = scope
    pack = _aged(ours / ".git" / "objects" / "pack" / "tmp_pack_dead")
    sequence = iter((scopeprobe._INSPECTION_FAILED, False))
    monkeypatch.setattr(scopeprobe, "_scan_pack_owners", lambda repo, path: next(sequence))
    clock = iter((0.0, 0.1))
    monkeypatch.setattr(scopeprobe.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(scopeprobe.time, "sleep", lambda _: None)

    assert scopeprobe.tmp_pack_in_use(ours, pack, lambda: True, retry_until=1.0) is False

def test_stale_locks_keep_the_global_process_guard(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(scopeprobe, "_linux_process_scope", False)
    repo = _repo(tmp_path / "repo")
    lock = _aged(repo / ".git" / "index.lock")
    monkeypatch.setattr(gitlock, "_git_proc_running", lambda: True)

    assert gitlock.clear_stale_git_locks(repo) == []
    assert lock.exists()


@pytest.mark.parametrize("owner", ["foreign", "target", "linked", "unknown", "redirected", "unplaced"])
def test_index_lock_scope_preserves_possible_owners(scope, owner):
    table, ours, other = scope
    cwd = other if owner in ("foreign", "redirected", "unplaced") else ours
    if owner == "linked":
        cwd = ours.parent / "linked"
        cwd.mkdir()
        metadata = ours / ".git" / "worktrees" / "linked"
        metadata.mkdir(parents=True)
        (metadata / "commondir").write_text("../..")
        (cwd / ".git").write_text(f"gitdir: {metadata}\n")
    env = (f"GIT_INDEX_FILE={ours / '.git' / 'index'}",) if owner == "redirected" else ()
    argv = ("git", "-C", str(other), "fetch") if owner == "unplaced" else ("git", "fetch")
    proc = _process(table, 123, cwd, argv=argv, env=env)
    if owner == "unknown":
        (proc / "environ").unlink()
    lock = _aged(ours / ".git" / "index.lock")

    removed = gitlock.clear_stale_git_locks(ours)
    assert removed == ([str(lock)] if owner == "foreign" else [])
    assert lock.exists() is (owner != "foreign")


def test_fresh_index_lock_is_never_swept(scope):
    table, ours, other = scope
    _process(table, 123, other)
    lock = ours / ".git" / "index.lock"
    lock.write_bytes(b"active")

    assert gitlock.clear_stale_git_locks(ours) == []
    assert lock.read_bytes() == b"active"
