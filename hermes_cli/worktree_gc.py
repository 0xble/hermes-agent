"""On-demand worktree + branch reclaim (``hermes worktree`` / ``/worktree prune``).

The startup pruner (``cli._prune_stale_worktrees``) is conservative and silent — clean, fully
merged scratch past an age tier only. This module also reclaims trees whose only "dirt" is
untracked scratch (archived first) and branches whose content is on upstream.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from hermes_cli.fs_utils import rmtree_with_handler


logger = logging.getLogger(__name__)

# Branches never considered for deletion, in any mode.
_PROTECTED_BRANCHES = {"main", "master", "develop", "dev", "trunk"}

# Trees owned by another lifecycle (kanban dispatcher gc) — never touched.
_KANBAN_RE = re.compile(r"^t_[0-9a-f]+$")

# Bounded cherry probe: a branch this far ahead of upstream is a stale-base
# lane, not merged scratch; checking it is expensive and it stays preserved.
_MAX_CHERRY_AHEAD = 50

# Directories a tool regenerates from tracked sources. They are removed with the tree instead of
# archived: copying them out (often over half a tree) moved bytes instead of freeing them. Exact
# names only, matched against directory components, so a file or an unlisted directory is still
# archived.
_REGENERABLE_DIRS = frozenset({
    ".venv", "node_modules", "__pycache__", ".pytest_cache", ".pytest-cache", ".ruff_cache",
    ".mypy_cache", ".direnv",
})
# Generic build-output names, trusted only when an ignore rule matches the directory itself
# (git then reports it as one ``!! dir/`` entry): an untracked ``build/`` could be hand-made, and
# a tracked source folder such as ``scripts/build/`` can hold an ignored ``.env``. ``.ci`` is the
# local CI state and caches.
_IGNORED_BUILD_DIRS = frozenset({".ci", "build", "dist", "target", ".next", ".turbo"})


def _regenerable(path: str, ignored: bool) -> bool:
    """True when porcelain *path* lies inside (or is) a regenerable directory."""
    is_dir = path.endswith("/")
    parts = path.rstrip("/").split("/")
    if any(part in _REGENERABLE_DIRS for part in (parts if is_dir else parts[:-1])):
        return True
    return ignored and is_dir and parts[-1] in _IGNORED_BUILD_DIRS


@dataclass
class TreeRecord:
    name: str
    path: str
    branch: str
    age_days: float
    size_mb: Optional[int]
    verdict: str          # reap | reap-archive | keep
    reason: str
    untracked: list[str] = field(default_factory=list)
    archive_mb: Optional[int] = None  # size of ``untracked`` (copied out, not freed); with sizes only


@dataclass
class BranchRecord:
    name: str
    verdict: str          # delete | keep
    reason: str


def _run(cmd: list, timeout: int, cwd: Optional[str] = None,
         env: Optional[dict[str, str]] = None, binary: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=not binary,
                          encoding=None if binary else "utf-8",
                          errors=None if binary else "replace", timeout=timeout, cwd=cwd, env=env, stdin=subprocess.DEVNULL, check=False)


@dataclass
class ExternalTreeRecord:
    """A linked worktree registered on the repo but living OUTSIDE
    ``.worktrees/`` — created by hand or by another tool. Reported for
    visibility only; the reclaim paths never touch these."""

    path: str
    branch: str           # branch name, or "detached @<sha>" when detached
    locked: bool
    missing: bool         # registered but the directory no longer exists


def _git(args: list, cwd: str, timeout: int = 15, *, binary: bool = False) -> subprocess.CompletedProcess:
    """Run git with host-wide config and excludes disabled; timeouts become returncode 124.

    Worktree cleanup must see files that a user's global ignore rules hide; local
    repository excludes still apply, because they are part of the repository's
    own policy and ``--ignored`` below makes those files visible to the safety
    check as well. Every verdict fails safe toward "keep" on nonzero, so a slow
    ``git cherry`` on a huge repo degrades to keep instead of aborting the audit
    mid-list. Uses :func:`noninteractive_repo_git_env` (which also drops global and
    system config) because ``status`` executes the repo's ``core.fsmonitor`` and clean
    filters (GHSA-7x36-8jrh-v4pw).
    """
    from hermes_cli._subprocess_compat import FILTER_DISCOVERY_FAILED, workspace_git
    argv = ["git", "-c", "core.excludesFile=", *args]
    guarded = workspace_git(cwd)
    if guarded is None:
        return subprocess.CompletedProcess(args=argv, returncode=1, stdout=b"" if binary else "",
                                           stderr=FILTER_DISCOVERY_FAILED)
    try:
        # CI also reclaims space before the application dependencies are installed.
        git, env = guarded
        return _run([git, *argv[1:]], timeout, cwd, env=env, binary=binary)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args=argv, returncode=124,
                                           stdout=b"" if binary else "", stderr=f"timeout after {timeout}s")


def _tree_size_mb(path: Path, timeout: int = 30) -> Optional[int]:
    """Cheap directory size via ``du -sm`` — best-effort, None on failure or timeout. Not
    ``subprocess.run``: its post-kill ``wait()`` never returns for a ``du`` stuck in uninterruptible
    disk I/O, so the caller (a ``hermes -w`` launch, the cron prune thread) would hang with it."""
    from hermes_cli._subprocess_compat import bounded_probe_run

    try:
        result = bounded_probe_run(["du", "-sm", str(path)], timeout=timeout)
        return int(result.stdout.split()[0]) if result and result.returncode == 0 and result.stdout.strip() else None
    except Exception:
        return None


def _raise(error: OSError) -> None:
    raise error


def _paths_size_mb(tree: Path, rels: list[str]) -> Optional[int]:
    """Bytes (MiB, rounded up) the archive would copy for *rels*; None when unreadable."""
    total = 0
    try:
        for rel in rels:
            src = tree / rel
            if src.is_symlink() or not src.is_dir():
                total += src.lstat().st_size
                continue
            for root, _dirs, files in os.walk(src, onerror=_raise):
                total += sum(os.lstat(os.path.join(root, name)).st_size for name in files)
    except OSError:
        return None
    return -(-total // (1024 * 1024))


def _dirty_split(path: str) -> tuple[bool, list[str]]:
    """(has_tracked_modifications, untracked_paths) — tracked = real work, untracked = archivable.

    Ignored-but-present files are included intentionally: cleanup cannot safely
    delete a worktree merely because repository or host policy hides a file
    (local env files, notes, scratch output). Regenerable directories
    (:func:`_regenerable`) are the exception: they are left out and go with the tree.
    """
    try:
        result = _git([
            "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching",
        ], cwd=path, timeout=10, binary=True)
        if result.returncode != 0 or (result.stdout and not result.stdout.endswith(b"\0")):
            return True, []  # fail safe: treat as real work
        fields = iter(result.stdout.split(b"\0")[:-1])
        untracked = []
        tracked = False
        for field in fields:
            if len(field) < 4 or field[2:3] != b" ":
                return True, []
            status = field[:2]
            if status in (b"??", b"!!"):
                rel = os.fsdecode(field[3:])
                if not _regenerable(rel, ignored=status == b"!!"):
                    untracked.append(rel)
            else:
                tracked = True
                # Porcelain v1 -z adds an extra NUL-delimited *source* for renames/copies.
                if b"R" in status or b"C" in status:
                    if next(fields, None) is None:
                        return True, []
        if not tracked:
            from hermes_cli.worktree_retention import hidden_index_edits
            tracked = hidden_index_edits(path)
        return tracked, untracked
    except Exception:
        return True, []


def _archive_untracked(tree: Path, untracked: list[str]) -> Optional[Path]:
    """Copy untracked files out of a doomed tree; None on any failure (caller must then keep)."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    from hermes_constants import get_hermes_home
    dest = get_hermes_home() / "archive" / "worktree-prune" / f"{tree.name}-{stamp}"
    try:
        for rel in untracked:
            src = tree / rel
            # lexists: a dangling link is still a listed path that must be preserved.
            if not os.path.lexists(src):
                logger.warning("Could not archive untracked path %s", src)
                return None
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                os.symlink(os.readlink(src), dest / rel, target_is_directory=src.is_dir())
            elif src.is_dir():
                shutil.copytree(src, dest / rel, symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dest / rel, follow_symlinks=False)
        return dest if dest.exists() else None
    except Exception as exc:
        logger.warning("Could not archive untracked files from %s: %s", tree, exc)
        return None


def _tree_ownership_keep_reason(_ops, repo_root: str, entry: Path) -> Optional[str]:
    """Both reclaim paths must leave other lifecycles and live sessions alone."""
    if _KANBAN_RE.match(entry.name):
        return "kanban task tree (owned by kanban gc)"
    if _ops._worktree_lock_is_live(repo_root, str(entry), timeout=5) == "live":
        return "in use by a running hermes session"
    return None


def _classify_tree(_ops, repo_root: str, entry: Path, merge_cache, remote_heads) -> tuple[str, str, list[str]]:
    """Return (verdict, reason, untracked) for one tree under ``.worktrees/``."""
    path = str(entry)
    ownership_reason = _tree_ownership_keep_reason(_ops, repo_root, entry)
    if ownership_reason:
        return "keep", ownership_reason, []
    tracked_dirty, untracked = _dirty_split(path)
    if tracked_dirty:
        return "keep", "uncommitted tracked changes (real work)", []
    archive_note = f"{len(untracked)} untracked file(s) will be archived"
    if _ops._worktree_has_unpushed_commits(path, timeout=5) and not _ops._worktree_commits_all_merged_upstream(
        path, timeout=30, cache=merge_cache, max_ahead=_MAX_CHERRY_AHEAD):
        # Pushed-branch tier: single-branch fetch refspecs (managed-install default) leave pushed
        # PR branches with no refs/remotes/* entry, so `git log HEAD --not --remotes` reads them
        # as unpushed forever. A head EXACTLY matching the remote branch has nothing origin lacks.
        if not _ops._worktree_branch_pushed_exact(path, remote_heads, timeout=10):
            return "keep", "unpushed commits not found upstream", []
        blocked = _ops.removal_blocked(path)
        if blocked:
            return "keep", blocked[1], []
        if untracked:
            return "reap-keep-branch", f"pushed to origin (open-PR lane); branch kept; {archive_note}", untracked
        return "reap-keep-branch", "pushed to origin (open-PR lane); branch kept", []
    blocked = _ops.removal_blocked(path)
    if blocked:
        return "keep", blocked[1], []
    if untracked:
        return "reap-archive", f"merged/pushed; {archive_note}", untracked
    return "reap", "clean and fully merged/pushed", []


def _worktree_porcelain(repo_root: str) -> Optional[list[list[str]]]:
    """Read worktree records without quoting or splitting paths containing newlines."""
    result = _git(["worktree", "list", "--porcelain", "-z"], cwd=repo_root, timeout=10, binary=True)
    if result.returncode != 0 or not result.stdout.endswith(b"\0\0"):
        return None
    return [[os.fsdecode(field) for field in block.split(b"\0")]
            for block in result.stdout[:-2].split(b"\0\0")]


def audit_external_trees(repo_root: str) -> list[ExternalTreeRecord]:
    """List linked worktrees registered OUTSIDE ``.worktrees/``.

    ``hermes -w`` scratch trees all live under ``<repo>/.worktrees/``, but
    ``git worktree list --porcelain`` also knows about trees the user (or
    another tool) registered elsewhere. Those are someone else's state, so
    the reclaim paths never touch them — but hiding them entirely makes the
    audit lie about what the repo is carrying. Report them read-only, and
    flag registrations whose directory has vanished (safe to
    ``git worktree prune``).
    """
    worktrees = _worktree_porcelain(repo_root)
    if worktrees is None:
        return []

    managed_root = os.path.realpath(str(Path(repo_root) / ".worktrees"))
    main_root = os.path.realpath(repo_root)

    records: list[ExternalTreeRecord] = []
    current: dict = {}

    def _flush():
        path = current.get("path")
        if not path:
            return
        real = os.path.realpath(path)
        if real == main_root:
            return  # the main checkout itself
        if real == managed_root or real.startswith(managed_root + os.sep):
            return  # hermes-managed scratch tree — covered by audit_worktrees
        branch = current.get("branch", "")
        if not branch and current.get("head"):
            branch = f"detached @{current['head'][:10]}"
        records.append(ExternalTreeRecord(
            path=path,
            branch=branch,
            locked=bool(current.get("locked")),
            missing=not os.path.exists(path),
        ))

    for fields in worktrees:
        current = {}
        for line in fields:
            if line.startswith("worktree "):
                current["path"] = line[len("worktree "):]
            elif line.startswith("branch refs/heads/"):
                current["branch"] = line[len("branch refs/heads/"):]
            elif line.startswith("HEAD "):
                current["head"] = line[len("HEAD "):]
            elif line == "locked" or line.startswith("locked "):
                current["locked"] = True
        _flush()
    return records


def prune_missing_registrations(repo_root: str, *, dry_run: bool = False) -> list[str]:
    """Drop registrations whose directory no longer exists (any location).

    The equivalent of a targeted ``git worktree prune``: purely
    metadata-level, never removes files, so it is safe even for external
    trees — a missing directory means there is nothing left to protect.
    """
    stale = [r for r in audit_external_trees(repo_root) if r.missing and not r.locked]
    if not stale:
        return []
    if dry_run:
        return [f"would prune stale registration {r.path}" for r in stale]
    result = _git(["worktree", "prune"], cwd=repo_root, timeout=15)
    if result.returncode != 0:
        return [f"failed to prune stale registrations: {result.stderr.strip()}"]
    return [f"pruned stale registration {r.path}" for r in stale]


def reclaim_dependencies(repo_root: str, *, dry_run: bool = False) -> list[str]:
    """Delete the reinstallable, git-ignored dependency directories of every tree under
    ``.worktrees/`` that nothing is using. Unlike the sweep, age does not matter (none of it is
    work) and no free space is needed, which is why an emergency reclaim starts here."""
    from hermes_cli import worktree_ops as ops
    from hermes_cli.worktree_archive import ArchiveError
    from hermes_cli.worktree_retention import disposable_dirs
    from hermes_cli.worktree_sweep import live_process_pids, pinned_now
    actions: list[str] = []
    for tree in sorted((Path(os.path.realpath(repo_root)) / ".worktrees").glob("*/")):
        path = str(tree)
        # A symlink or a Windows junction resolves elsewhere: another checkout's files, not this repo's.
        if (os.path.realpath(path) != path or _KANBAN_RE.match(tree.name) or pinned_now(path)
                or ops._worktree_lock_is_live(repo_root, path) == "live" or live_process_pids([path]).get(path)):
            continue
        try:
            dirs = disposable_dirs(tree)
        except ArchiveError:  # git could not list its ignored files: leave the tree alone
            continue
        for rel, keep in dirs:
            if keep:
                actions.append(f"kept {tree.name}/{rel} ({keep})")
                continue
            if dry_run:
                actions.append(f"would delete {tree.name}/{rel} ({_tree_size_mb(tree / rel) or 0} MB)")
                continue
            parent = (tree / rel).parent
            stamp = parent.stat()
            shutil.rmtree(tree / rel, ignore_errors=True)
            # The prune that follows ages trees by mtime. Setting it needs ownership, which deleting
            # does not: on a tree we may empty but not own, that tree just reads as young.
            with contextlib.suppress(OSError):
                os.utime(parent, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            actions.append(f"{'could not delete' if (tree / rel).exists() else 'deleted'} {tree.name}/{rel}")
    return actions


def audit_worktrees(repo_root: str, *, with_sizes: bool = True,
                    older_than_days: Optional[float] = None) -> list[TreeRecord]:
    """Classify every tree under ``.worktrees/`` without mutating anything.

    ``older_than_days`` only ever RESTRICTS: a reapable tree younger than the threshold is kept
    ("too recent"). It never widens eligibility — age alone can't doom a tree carrying unmerged work.
    """
    from hermes_cli import worktree_ops as _ops
    worktrees_dir = Path(repo_root) / ".worktrees"
    if not worktrees_dir.exists():
        return []

    if _ops._repo_is_shallow(repo_root):
        _ops._deepen_shallow_repo(repo_root)

    merge_cache = _ops._load_worktree_merge_cache()
    cache_size_before = len(merge_cache)
    # One ls-remote for the whole sweep; None (offline) degrades pushed-tier verdicts to keep.
    remote_heads = _ops._fetch_remote_branch_heads(repo_root)

    now = time.time()
    records: list[TreeRecord] = []
    for entry in sorted(worktrees_dir.iterdir()):
        if not entry.is_dir():
            continue
        try:
            age_days = (now - entry.stat().st_mtime) / 86400.0
        except Exception:
            continue
        try:
            branch = _git(["branch", "--show-current"], cwd=str(entry), timeout=5).stdout.strip()
        except Exception:
            branch = ""
        verdict, reason, untracked = _classify_tree(_ops, repo_root, entry, merge_cache, remote_heads)
        if older_than_days is not None and verdict in _REAP_VERDICTS and age_days < older_than_days:
            verdict, reason, untracked = "keep", (
                f"reapable but only {age_days:.1f}d old (--older-than {older_than_days:g})"), []
        records.append(TreeRecord(
            name=entry.name, path=str(entry), branch=branch,
            age_days=age_days, size_mb=_tree_size_mb(entry) if with_sizes else None,
            verdict=verdict, reason=reason, untracked=untracked,
            archive_mb=_paths_size_mb(entry, untracked) if with_sizes else None))

    if len(merge_cache) != cache_size_before:
        _ops._save_worktree_merge_cache(merge_cache)
    return records


_REAP_VERDICTS = {"reap", "reap-archive", "reap-keep-branch"}


def _size_note(record: TreeRecord) -> str:
    if record.archive_mb is None:
        return ""
    if record.size_mb is None:
        return f": archives ~{record.archive_mb}M"
    return f": frees ~{max(record.size_mb - record.archive_mb, 0)}M, archives ~{record.archive_mb}M"


# Generated directories the free-space floor may delete from a finished worktree.
# Source, branches, and anything outside this set stay. ``.ci`` covers the
# checkout-local Cargo target portable CI writes at ``.ci/cargo-target``.
_GENERATED_RECLAIM_RELATIVE = (
    ".ci",
    ".venv",
    "node_modules",
    "website/node_modules",
    "target",
)
_GENERATED_RECLAIM_NAMES = frozenset({".ci", ".venv", "node_modules", "target"})
_IGNORED_GENERATED_REASON = "ignored work remains"


def _generated_reclaim_path(path: str) -> bool:
    """True when *path* is inside a directory this floor plan deletes."""
    return any(part in _GENERATED_RECLAIM_NAMES for part in path.rstrip("/").split("/"))


def _disposable_ignored(path: str) -> bool:
    """Ignored output the floor may delete, including files under ``.ci``."""
    directory = path if path.endswith("/") else path + "/"
    return _generated_reclaim_path(path) or _regenerable(path, ignored=True) or _regenerable(directory, ignored=True)


def _report_allows_generated_reclaim(report: dict) -> bool:
    """True when worktree-safety's only preserve reason is disposable output.

    The safety helper is the classifier. A missing field fails closed. Ignored
    generated directories do not block this plan; any other preserve reason does.
    """
    if any(report.get(key) is not False for key in ("active_cwd", "locked")):
        return False
    if report.get("linked_worktree") is not True or report.get("integrated_or_patch_equivalent") is not True:
        return False
    dirty = report.get("dirty_entries")
    inbound = report.get("inbound_live_symlinks")
    if not isinstance(dirty, list) or not isinstance(inbound, list) or dirty or inbound:
        return False
    nested = report.get("nested_repos")
    ignored = report.get("ignored_entries")
    reasons = report.get("reasons")
    if not isinstance(nested, list) or not isinstance(ignored, list) or not isinstance(reasons, list):
        return False
    if any(not isinstance(item, dict) or item.get("unresolved") for item in nested):
        return False
    if any(not isinstance(entry, str) or not _disposable_ignored(entry) for entry in ignored):
        return False
    return all(reason == _IGNORED_GENERATED_REASON for reason in reasons)


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _ignore_missing_generated(_function, _path, error) -> None:
    """A concurrent setup may have reclaimed this output first, but other errors matter."""
    if isinstance(error, tuple):  # ``onerror`` passes exc_info, ``onexc`` the exception.
        error = error[1]
    if not isinstance(error, FileNotFoundError):
        raise error


def _unlink_generated(path: Path, root: Path) -> bool:
    """Remove one generated path. A symlink is unlinked, never followed."""
    if not _path_present(path):
        return False
    if path.is_symlink():
        path.unlink(missing_ok=True)
        return True
    if not path.is_dir():
        return False
    resolved = path.resolve()
    if resolved != root.resolve() and root.resolve() not in resolved.parents:
        return False
    rmtree_with_handler(path, _ignore_missing_generated)
    return True


def reclaim_finished_generated(
    repo_root: str,
    *,
    safety_script: str,
    integration_ref: str = "origin/main",
    exclude: Optional[list[str]] = None,
    timeout: int = 20,
) -> list[str]:
    """Delete generated dirs from finished worktrees. Does not delete source.

    Calls ``safety_script`` (the worktree-safety helper) for each linked tree
    under ``repo_root/.worktrees`` that still has generated directories. A tree
    is finished only when that helper reports it integrated, clean, idle, and
    unlocked, or preserved solely because ignored generated output remains.
    Returns removed paths. Returns nothing when the helper is missing: the
    caller must refuse rather than guess.
    """
    from hermes_cli import worktree_ops as _ops

    script = Path(safety_script)
    if not script.is_file():
        return []
    managed = Path(repo_root) / ".worktrees"
    if not managed.is_dir():
        return []
    excluded = {os.path.realpath(path) for path in (exclude or [])}
    removed: list[str] = []
    for entry in sorted(managed.iterdir()):
        if not entry.is_dir() or entry.is_symlink():
            continue
        real = os.path.realpath(entry)
        if real in excluded:
            continue
        if not any(_path_present(entry / relative) for relative in _GENERATED_RECLAIM_RELATIVE):
            continue
        if _tree_ownership_keep_reason(_ops, repo_root, entry):
            continue
        try:
            result = _run(
                [sys.executable, str(script), "inspect", "--worktree", str(entry),
                 "--integration-ref", integration_ref, "--json"],
                timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode not in (0, 10) or not result.stdout.strip():
            continue
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError:
            continue
        if not isinstance(report, dict) or not _report_allows_generated_reclaim(report):
            continue
        for relative in _GENERATED_RECLAIM_RELATIVE:
            target = entry / relative
            if _unlink_generated(target, entry):
                removed.append(str(target))
    return removed


def reclaim_worktrees(
    repo_root: str, *, dry_run: bool = False, records: Optional[list[TreeRecord]] = None
) -> list[str]:
    """Remove every reap-verdict tree from a frozen audit list — never re-globs inside the
    destructive loop, so trees created by concurrent sessions after the audit are out of scope."""
    from hermes_cli import worktree_ops as _ops
    if records is None:
        records = audit_worktrees(repo_root, with_sizes=False)
    actions: list[str] = []
    for record in records:
        if record.verdict not in _REAP_VERDICTS:
            continue
        if dry_run:
            actions.append(f"would remove {record.name} ({record.reason}){_size_note(record)}")
            continue

        entry = Path(record.path)
        if record.untracked:
            archive = _archive_untracked(entry, record.untracked)
            if archive is None:
                actions.append(f"kept {record.name} (archive of untracked files failed)")
                continue
            actions.append(f"archived {len(record.untracked)} untracked file(s) → {archive}")

        # A frozen audit is not authority to release a newly installed lock.
        if not _ops._unlock_owned_worktree(repo_root, record.path, dead_only=True):
            actions.append(f"kept {record.name} (lock held or unverifiable)")
            continue
        try:
            remove_result = _git(["worktree", "remove", record.path, "--force"], cwd=repo_root,
                                 timeout=_ops.WORKTREE_REMOVE_TIMEOUT)
            if remove_result.returncode != 0:
                actions.append(f"failed to remove {record.name}: {remove_result.stderr.strip()}")
                continue
            if record.verdict == "reap-keep-branch":
                actions.append(f"removed {record.name} (branch {record.branch} kept — pushed open-PR lane)")
                continue
            if record.branch and record.branch not in _PROTECTED_BRANCHES:
                _git(["branch", "-D", record.branch], cwd=repo_root, timeout=10)
            actions.append(f"removed {record.name}")
        except Exception as exc:
            actions.append(f"failed to remove {record.name}: {exc}")

    if not dry_run:
        with contextlib.suppress(Exception):
            _git(["worktree", "prune"], cwd=repo_root, timeout=15)
    return actions


def audit_branches(repo_root: str) -> list[BranchRecord]:
    """Classify EVERY local branch: deletable when fully merged OR every commit is patch-equivalent
    upstream (``git cherry``) and not checked out. The gate is content reachability, not name."""
    from hermes_cli import worktree_ops as _ops
    if _ops._repo_is_shallow(repo_root):
        _ops._deepen_shallow_repo(repo_root)

    def _lines(result) -> list[str]:
        return [b.strip() for b in result.stdout.splitlines() if b.strip()]

    # No remote at all -> the local trunk; no trunk either -> nothing can be judged, report nothing.
    try:
        upstream = _ops._worktree_merge_base_ref(repo_root)
    except Exception:
        upstream = None
    if upstream is None:
        return []

    result = _git(["branch", "--format=%(refname:short)"], cwd=repo_root, timeout=10)
    if result.returncode != 0:
        return []
    branches = _lines(result)

    wt = _worktree_porcelain(repo_root)
    if wt is None:
        return []  # unknown checkout state: do not offer branch deletion
    active = {
        line.removeprefix("branch refs/heads/")
        for fields in wt for line in fields if line.startswith("branch refs/heads/")}
    merged = set(_lines(_git(["branch", "--merged", upstream, "--format=%(refname:short)"], cwd=repo_root, timeout=15)))

    def _classify_branch(branch: str) -> BranchRecord:
        if branch in _PROTECTED_BRANCHES or branch in active:
            return BranchRecord(branch, "keep", "protected or checked out")
        if branch in merged:
            return BranchRecord(branch, "delete", "fully merged into " + upstream)
        # Rebase merges rewrite SHAs, so --merged misses them; cherry patch-equivalence catches
        # the dominant leak. Bounded: a branch far ahead is a stale-base lane, keep it.
        ahead = _git(["rev-list", "--count", f"{upstream}..{branch}"], cwd=repo_root, timeout=10)
        try:
            ahead_count = int(ahead.stdout.strip() or "0")
        except ValueError:
            ahead_count = _MAX_CHERRY_AHEAD + 1
        if ahead_count == 0:
            return BranchRecord(branch, "delete", "no commits beyond " + upstream)
        if ahead_count > _MAX_CHERRY_AHEAD:
            return BranchRecord(branch, "keep", f"{ahead_count} commits ahead (stale-base lane)")
        cherry = _git(["cherry", upstream, branch], cwd=repo_root, timeout=30)
        if cherry.returncode != 0:
            return BranchRecord(branch, "keep", "could not verify (git cherry failed)")
        lines = _lines(cherry)
        if lines and all(ln.startswith("-") for ln in lines):
            return BranchRecord(branch, "delete", "all commits patch-equivalent upstream")
        unique = sum(1 for ln in lines if ln.startswith("+"))
        return BranchRecord(branch, "keep", f"{unique} unique commit(s) not upstream")

    # Read-only, so parallel: hundreds of local branches × ~0.2-1s cherry probes would be minutes.
    import concurrent.futures
    workers = max(1, min(8, (os.cpu_count() or 4), len(branches)))
    if workers > 1:
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hermes-branch-gc") as pool:
                return list(pool.map(_classify_branch, branches))
        except Exception:
            pass
    return [_classify_branch(b) for b in branches]


def reclaim_branches(
    repo_root: str, *, dry_run: bool = False, records: Optional[list[BranchRecord]] = None
) -> list[str]:
    """Delete every delete-verdict branch from a frozen audit list."""
    if records is None:
        records = audit_branches(repo_root)
    actions: list[str] = []
    for record in records:
        if record.verdict != "delete":
            continue
        if dry_run:
            actions.append(f"would delete branch {record.name} ({record.reason})")
            continue
        result = _git(["branch", "-D", record.name], cwd=repo_root, timeout=10)
        actions.append(
            f"deleted branch {record.name}" if result.returncode == 0
            else f"failed to delete {record.name}: {result.stderr.strip()}")
    return actions


def worktrees_summary(repo_root: str, *, size_below_count: Optional[int] = None) -> tuple[int, Optional[int]]:
    """(tree_count, total_size_mb) for the escalation notice; size is best-effort with a timeout,
    and skipped (None) once the count reaches *size_below_count*: sizing walks every file of every
    tree, node_modules included."""
    worktrees_dir = Path(repo_root) / ".worktrees"
    if not worktrees_dir.exists():
        return 0, None
    try:
        count = sum(1 for e in worktrees_dir.iterdir() if e.is_dir())
    except Exception:
        return 0, None
    if size_below_count is not None and count >= size_below_count:
        return count, None
    return count, _tree_size_mb(worktrees_dir, timeout=20)
