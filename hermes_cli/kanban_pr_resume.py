"""Read-only delivery reconciliation at the worker's edit/publish boundary."""
from __future__ import annotations

import re
import sqlite3
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from hermes_cli.kanban_db_workspace import _git
from hermes_cli.kanban_pr_acceptance import _PR, _REPO, _api, _assignee_profile_home

if TYPE_CHECKING:
    from hermes_cli.kanban_db import Task

_GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?"
)


def _git_text(root: Path, *args: str) -> str:
    result = _git(root, *args, timeout=10)
    result.check_returncode()
    return result.stdout.strip()


def _publish_repo(root: Path, branch: str) -> str | None:
    for key in (f"branch.{branch}.pushRemote", "remote.pushDefault", f"branch.{branch}.remote"):
        result = _git(root, "config", "--get", key, timeout=10)
        if result.returncode == 0 and result.stdout.strip():
            remote = result.stdout.strip()
            break
        if result.returncode != 1:
            result.check_returncode()
    else:
        remote = "origin"
    result = _git(root, "remote", "get-url", "--push", "--all", "--", remote, timeout=10)
    if result.returncode:
        if not _git_text(root, "remote"):
            return None
        raise ValueError("Cannot resolve the publishing remote")
    urls = result.stdout.strip().splitlines()
    if len(urls) != 1:
        raise ValueError("Publishing remote has multiple destinations")
    match = _GITHUB_REMOTE.fullmatch(urls[0])
    return match[1] if match else None


def _other_checkout(root: Path, branch: str) -> bool:
    # -z preserves arbitrary paths (in particular quotes and newlines).
    for entry in _git_text(root, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = entry.split("\0")
        if fields[0].startswith("worktree ") and f"branch refs/heads/{branch}" in fields:
            if Path(fields[0][9:]).resolve() != root:
                return True
    return False


def _pr_evidence(repo: str, push_repo: str, branch: str, profile_home: str | None) -> list:
    query = urlencode({"state": "all", "head": f"{push_repo.split('/')[0]}:{branch}", "per_page": 100})
    pages = _api(f"repos/{repo}/pulls?{query}", paginate=True, profile_home=profile_home)
    return [pr for page in pages for pr in page
            if pr["head"]["ref"] == branch
            and (pr["head"]["repo"] or {}).get("full_name", "").lower() == push_repo.lower()]


def _recorded_pr(conn: sqlite3.Connection, task: Task) -> str | None:
    # Structured handoffs are durable even after the worker-context tail rolls
    # over. Never treat a bare URL in a comment as the task's publication.
    from hermes_cli import kanban_db as kb

    for attempt in reversed(kb.list_runs(conn, task.id)):
        url = (attempt.metadata or {}).get("published_pr")
        if isinstance(url, str) and _PR.fullmatch(url):
            return url
    return None


def _active_peer(conn: sqlite3.Connection, task: Task, url: str | None) -> str | None:
    row = conn.execute(
        "SELECT id FROM tasks WHERE id != ? AND status = 'running' "
        "AND (workspace_path = ? OR completion_contract = ? COLLATE NOCASE) LIMIT 1",
        (task.id, task.workspace_path, url),
    ).fetchone()
    return row[0] if row else None


def _classify_pr(conn: sqlite3.Connection, task: Task, result: dict, prs: list,
                 base_repo: str | None, push_repo: str | None) -> dict:
    if not prs:
        return {**result, "action": "no_existing_pr", "base_repo": base_repo, "head_repo": push_repo}
    if len(prs) != 1:
        return {**result, "action": "resolve_ownership", "detail": "Multiple PRs match the ticket branch"}
    pr = prs[0]
    url = pr["html_url"]
    match = _PR.fullmatch(url)
    exact = result["pr_url"]
    if not match or (exact and url.lower() != exact.lower()):
        raise ValueError("GitHub returned a different PR from the recorded proof")
    if base_repo and match[1].lower() != base_repo.lower():
        raise ValueError("Recorded PR does not match the completion contract")
    result.update(pr_url=url, head_sha=pr["head"]["sha"])
    if active_peer := _active_peer(conn, task, url):
        return {**result, "action": "resolve_ownership", "active_ticket": active_peer}
    if pr.get("merged_at"):
        return {**result, "action": "verify_closeout", "merge_commit_sha": pr["merge_commit_sha"]}
    if pr["state"] != "open" or pr["head"]["ref"] != result["branch"] or (
        (pr["head"]["repo"] or {}).get("full_name", "").lower() != (push_repo or "").lower()
    ):
        return {**result, "action": "resolve_ownership", "detail": "Recorded PR is closed or uses a different branch"}
    return {**result, "action": "reuse_pr"}


def reconcile_pr(conn: sqlite3.Connection, task: Task) -> dict:
    """Return evidence, not publication authority. Never mutate Git, GitHub or the card."""
    contract = task.completion_contract or "local-only"
    exact = contract if _PR.fullmatch(contract) else _recorded_pr(conn, task)
    active_peer = _active_peer(conn, task, exact)
    result = {"branch": task.branch_name, "contract": contract, "pr_url": exact}
    if active_peer:
        return {**result, "action": "resolve_ownership", "active_ticket": active_peer}
    try:
        if not task.workspace_path:
            raise ValueError("Ticket workspace is unresolved")
        root = Path(task.workspace_path).resolve()
        if _git_text(root, "rev-parse", "--is-inside-work-tree") != "true":
            raise ValueError("Not a Git checkout")
        root = Path(_git_text(root, "rev-parse", "--show-toplevel")).resolve()
        branch = _git_text(root, "branch", "--show-current")
        if not branch or (task.branch_name and task.branch_name != branch):
            raise ValueError("Checkout is not on the ticket branch")
        result["branch"] = branch
        if _other_checkout(root, branch):
            return {**result, "action": "resolve_ownership", "detail": "Branch is checked out in another worktree"}
        push_repo = _publish_repo(root, branch)
        base_repo = contract if _REPO.fullmatch(contract) else None if exact else push_repo
        profile_home = _assignee_profile_home(task.assignee) if exact or base_repo else None
        if match := _PR.fullmatch(exact or ""):
            prs = [_api(f"repos/{match[1]}/pulls/{match[2]}", profile_home=profile_home)]
        elif not base_repo:
            return {**result, "action": "not_github"}
        elif not push_repo:
            raise ValueError("Cannot verify the PR's push repository")
        else:
            prs = _pr_evidence(base_repo, push_repo, branch, profile_home)
        return _classify_pr(conn, task, result, prs, base_repo, push_repo)
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, KeyError, RuntimeError):
        # In particular, a lookup failing is never proof that no PR exists. Do
        # not print subprocess output or remote URLs (possibly credentialed).
        return {**result, "action": "unverified", "detail": "Could not verify the ticket branch and GitHub PR"}
