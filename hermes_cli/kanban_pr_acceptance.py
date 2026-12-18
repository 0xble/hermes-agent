"""Exact-head GitHub acceptance for explicitly declared PR tasks.

Network work happens outside SQLite transactions. The lifecycle owner persists
receipts only after rechecking the captured run/status/contract under its lock.

``gh`` runs as the card's assignee profile (``profile_home``), not the ambient
login: :func:`_gh_env` resolves that profile's own credentials/config for the
subprocess — a multi-profile host's default ``gh`` login cannot read another
org's private repos (#122689).

A merged PR whose head is not green may still be accepted on the exact commit
it landed as (two-step CI, where ``qualification`` runs only on the merge-queue
batch commit): see :func:`_landed_proof`. When that commit is a nested merge inside a larger queue
batch and carries no checks itself, the qualified batch tip is used instead (:func:`_batch_proof`).
Open PRs keep exact-head acceptance.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from urllib.parse import quote

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_PR = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")


_PLACEHOLDER_OWNERS = frozenset({
    "owner", "org", "organization", "user", "username", "your-org", "your-owner",
    "your-user", "your-username", "yourorg", "yourowner", "your_org", "your_owner",
    "your_user", "your_username", "example", "xxx", "foo",
})
_PLACEHOLDER_REPOS = frozenset({
    "repo", "repository", "reponame", "repo-name", "repo_name", "your-repo",
    "yourrepo", "your_repo", "your-repository", "example", "xxx", "bar",
})


def _is_placeholder(repo: str) -> bool:
    owner, _, name = repo.partition("/")
    return owner.lower() in _PLACEHOLDER_OWNERS and name.lower() in _PLACEHOLDER_REPOS


def validate_contract(value: str | None) -> str:
    if value is None or value == "local-only":
        return "local-only"
    if not isinstance(value, str):
        raise ValueError("completion_contract must be local-only, an org/repo, or an exact GitHub PR URL")
    pr = _PR.fullmatch(value)
    if not (_REPO.fullmatch(value) or pr):
        raise ValueError("completion_contract must be local-only, an org/repo, or an exact GitHub PR URL")
    if _is_placeholder(pr[1] if pr else value):
        raise ValueError(
            f"completion_contract {value!r} is a template placeholder, not a real repository; "
            "use local-only, the actual org/repo, or an exact GitHub PR URL"
        )
    return value


def correct_contract(conn, task_id: str, value: str) -> bool:
    """Replace a card's completion contract and record a ``contract_changed`` event.

    Validated like creation. Returns False for an unknown id or a ``done`` or
    ``archived`` card, whose contract is settled.
    """
    from hermes_cli.kanban_db import _append_event
    from hermes_cli.kanban_db_connect import write_txn

    contract = validate_contract(value)
    with write_txn(conn):
        row = conn.execute(
            "SELECT status, completion_contract FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None or row["status"] in ("done", "archived", "cancelled"):
            return False
        old_contract = row["completion_contract"] or "local-only"
        if old_contract == contract:
            return True
        # The old contract's acceptance failure no longer applies, and an
        # auth-shaped one would otherwise hold the card in the respawn guard.
        # Other failure stamps are not the contract's and stay latched.
        conn.execute(
            "UPDATE tasks SET completion_contract = ?, last_failure_error = CASE "
            "WHEN last_failure_error LIKE 'PR acceptance %' THEN NULL "
            "ELSE last_failure_error END WHERE id = ?",
            (contract, task_id),
        )
        _append_event(conn, task_id, "contract_changed", {"from": old_contract, "to": contract})
    return True


def _api(endpoint: str, *, query: str | None = None, paginate: bool = False,
         profile_home: str | None = None):
    command = ["gh", "api", endpoint, "--hostname", "github.com"]
    if query is not None:
        command += ["-f", "query=" + query]
    if paginate:
        command += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30,
                                check=True, env=_gh_env(profile_home))
    except subprocess.CalledProcessError as exc:
        # 401/403/404 = the login cannot see this repository (wrong profile identity
        # or missing grant), not a transient API failure. Persist only the status
        # code + endpoint, never gh's stderr (credentials/host details).
        denied = re.search(r"HTTP (40[134])", exc.stderr or "")
        if denied:
            raise _GateAuthError(f"HTTP {denied[1]} on {endpoint.split('?')[0]}") from None
        if exc.returncode == 4:  # gh's authentication-required exit: this profile has no login
            raise _GateAuthError(f"gh has no login for {endpoint.split('?')[0]}") from None
        raise
    value = json.loads(result.stdout)
    if isinstance(value, dict) and value.get("errors"):
        raise ValueError("GitHub returned incomplete GraphQL evidence")
    return value


class _GateAuthError(RuntimeError):
    """gh was refused at HTTP 401/403/404 (or GraphQL returned no repository):
    this profile's login cannot see the repo — an identity problem to fix, not
    an infrastructure blip to retry."""


# Every key gh can read a login from, github.com and GitHub Enterprise alike. All of them are
# dropped from the launcher's env for a routed child; only _GH_GITHUB_LOGIN_KEYS come back.
_GH_LOGIN_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
)
# Every call here targets github.com (`--hostname github.com`, github.com PR URLs), where gh
# ignores the enterprise token vars and GH_HOST. So only these are re-added from the profile, and
# only these prove a login: an enterprise-only profile must still get the fail-closed pin below,
# or gh falls through to the launcher's ~/.config/gh/hosts.yml for github.com.
_GH_GITHUB_LOGIN_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR")
# Not a login, but gh cannot reach github.com without them where the profile's .env sets them
# (a proxy in .env is documented; a routed child loses the launcher's .env copy).
_GH_TRANSPORT_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy",
                      "http_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR")


def _gh_env(profile_home: str | None) -> dict[str, str] | None:
    """Child env for ``gh``: the card's profile identity when one is resolvable.

    The completion boundary runs in the worker (assignee), the CLI, or a
    reviewer/dispatcher turn, so an ambient ``gh`` login is whichever process
    happened to call it (#122689). gh needs only its own login, so the env keeps
    the provider scrub — ``served_profile_child_env(inherit_credentials=False)``,
    its "caller re-adds the few keys the child needs" contract — and re-adds
    exactly gh's github.com login keys (``_GH_GITHUB_LOGIN_KEYS``) from the target profile's own secret scope
    instead of overlaying the whole scope (#134669: the gh child never needs
    the assignee's provider keys or adapter secrets).
    ``None`` keeps the ambient env — unassigned cards behave exactly as before.
    """
    if not profile_home:
        return None
    from agent.secret_scope import build_profile_secret_scope
    from terminal_backends.local import _is_routed_home, hermes_subprocess_env, served_profile_child_env
    base = hermes_subprocess_env(inherit_credentials=False)
    routed = _is_routed_home(profile_home)
    if routed:
        # The launcher's own gh login must not reach the child: GH_TOKEN/GITHUB_TOKEN are
        # already scrubbed by hermes_subprocess_env, but the enterprise trio (GH_HOST,
        # GH_/GITHUB_ENTERPRISE_TOKEN) is on no strip list, and a surviving ambient token
        # would reach the child (#122689, the GHE case). The target's own github.com login keys
        # are re-added from its secret scope below.
        for key in _GH_LOGIN_KEYS:
            base.pop(key, None)
    env = served_profile_child_env(base=base, target_home=profile_home, inherit_credentials=False)
    scope = build_profile_secret_scope(Path(profile_home))
    env.update((key, scope[key]) for key in _GH_GITHUB_LOGIN_KEYS if scope.get(key))
    env.update((key, scope[key]) for key in _GH_TRANSPORT_KEYS if key in scope)  # NO_PROXY= clears
    if routed and not (env.keys() & set(_GH_GITHUB_LOGIN_KEYS)):
        # HOME/XDG_CONFIG_HOME are still the launch process's: without a login of its own the
        # child would fall through to ~/.config/gh/hosts.yml — the ambient login. Pin gh's config
        # to a profile-owned dir so it fails "not logged in" (exit 4 -> auth) instead.
        env["GH_CONFIG_DIR"] = str(Path(profile_home) / "gh")
    return env


def _assignee_profile_home(assignee: str | None) -> str | None:
    """Home whose ``gh`` login must read the contract repo — the assignee's, resolved
    exactly as the dispatcher resolves the worker's home — or None (unassigned) so the
    ambient login is used. An assigned card whose profile cannot be resolved is an
    identity failure (``auth``), never a silent fall-through to the ambient login."""
    if not assignee:
        return None
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    try:
        return resolve_profile_env(normalize_profile_name(assignee))
    except (FileNotFoundError, ValueError):
        raise _GateAuthError(f"assignee profile {assignee!r} cannot be resolved") from None


def collect_acceptance(contract: str, published_pr: str | None,
                       assignee: str | None = None, *, _superseding: bool = False) -> dict:
    receipt = {"ok": False, "classification": "missing", "head_sha": None,
               "pr_url": published_pr, "checks": [],
               "recovery": "Fix required failures, rerun infrastructure checks or wait, then retry completion. "
                           "Use kanban_block if human input is needed; receipts remain on the task event log."}
    try:
        profile_home = _assignee_profile_home(assignee)
        if published_pr is not None and not isinstance(published_pr, str):
            receipt.update(pr_url=None, detail="metadata.published_pr must be the PR URL as a string, "
                                               "matching the persisted completion contract.")
            return receipt
        declared = _PR.fullmatch(contract)
        url = contract if declared else published_pr
        match = _PR.fullmatch(url or "")
        if not match or (not declared and match[1] != contract) or (declared and published_pr and published_pr != contract):
            receipt["detail"] = "Supply metadata.published_pr matching the persisted completion contract."
            return receipt
        repo, number = match[1], int(match[2])
        receipt["pr_url"] = url
        owner, name = repo.split("/")
        query = f'{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)}){{pullRequest(number:{number:d}){{headRefOid baseRefName state closedAt\n            baseRef{{branchProtectionRule{{requiredStatusChecks{{context app{{databaseId}}}}}}}}}}}}}}'
        repository = _api("graphql", query=query, profile_home=profile_home)["data"]["repository"]
        if repository is None:
            # A private repo the login cannot read resolves to null, not an error.
            raise _GateAuthError(f"HTTP 404 on graphql {repo}")
        pr = repository["pullRequest"]
        sha, branch = pr["headRefOid"], pr["baseRefName"]
        receipt["head_sha"] = sha
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or pr["state"] not in {"OPEN", "MERGED", "CLOSED"}:
            raise ValueError("PR is closed or current head is unavailable")
        if pr["state"] == "CLOSED":
            # Closing alone is not delivery: only a merged same-repo PR that references this
            # one, and that itself passes acceptance, proves the work landed (squash/rebase
            # supersession). Never chained: the superseder must be accepted on its own.
            if _superseding:
                receipt.update(classification="stale", detail="A superseding PR cannot itself be a closed PR.")
                return receipt
            return _superseded_proof(receipt, repo, number, branch, pr.get("closedAt"), assignee, profile_home)
        protection = (pr.get("baseRef") or {}).get("branchProtectionRule") or {}
        required = {(r["context"], (r.get("app") or {}).get("databaseId")) for r in protection.get("requiredStatusChecks", [])}
        rules = _api(f"repos/{repo}/rules/branches/{quote(branch, safe='')}?per_page=100",
                     paginate=True, profile_home=profile_home)
        for page in rules:
            for rule in page:
                if rule["type"] == "required_status_checks":
                    required.update((r["context"], r.get("integration_id"))
                                    for r in rule["parameters"]["required_status_checks"])
        receipt["required"] = [{"context": c, "app_id": a} for c, a in sorted(required, key=str)]
        if not required:
            return _accept_merged_without_required_checks(receipt, repo, number, pr, sha, branch, profile_home)
        outcomes = _evaluate_commit(repo, sha, required, profile_home, receipt)
        # Re-read after all pages: old-head successes are never transferable.
        current = _api(f"repos/{repo}/pulls/{number}", profile_home=profile_home)
        if current["head"]["sha"] != sha or current["base"]["ref"] != branch or (current["state"] == "closed" and not current.get("merged")):
            receipt.update(classification="stale", detail="PR head/base changed while collecting evidence; retry.")
            return receipt
        receipt["classification"] = _verdict(outcomes)
        if receipt["classification"] == "success" and pr["state"] == "MERGED" and current.get("merged") is True:
            # GitHub reads this exact head back as merged into its base.
            receipt["proof"] = "merged-head"
        if receipt["classification"] != "success" and pr["state"] == "MERGED" and current.get("merged") is True:
            # Two-step CI: the ordinary PR head is not qualified; the commit the queue landed is.
            landed = _landed_proof(repo, current, number, sha, branch, required, profile_home)
            receipt["landed"] = landed
            if landed["classification"] == "success":
                receipt.update(classification="success",
                               proof="queue-batch" if landed.get("batch_pr") else "landed-commit")
            if receipt["classification"] != "unverifiable_app":
                # An unattributable status keeps its own detail and recovery guidance.
                receipt["detail"] = landed["detail"]
        receipt["ok"] = receipt["classification"] == "success"
        return receipt
    except _GateAuthError as exc:
        login = f"assignee profile {assignee!r}'s gh login" if assignee else "the ambient gh login"
        receipt.update(classification="auth",
                       detail=f"GitHub refused the acceptance read ({exc}) as {login}; "
                              "fix that profile's GitHub credentials/access to the repository, then retry completion.")
        return receipt
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        # Never persist gh stderr (credentials/host details); the failed phase is actionable.
        receipt.update(classification="infra", detail="GitHub acceptance evidence unavailable or incomplete; check gh authentication/API access and retry.")
        return receipt


def _superseded_proof(receipt: dict, repo: str, number: int, branch: str, closed_at: str | None,
                      assignee: str | None, profile_home: str | None) -> dict:
    """Accept a CLOSED PR only when a trusted, explicit landing comment names a merged
    same-repo replacement that passes ordinary acceptance. A mere cross-reference is not proof."""
    receipt.update(classification="missing", superseded_by=None,
                   detail=f"PR is closed without being merged and no trusted landing comment names a replacement in {repo}.")
    if not isinstance(closed_at, str) or not closed_at:
        return receipt
    pages = _api(f"repos/{repo}/issues/{number}/timeline?per_page=100", paginate=True, profile_home=profile_home)
    reference = re.compile(
        rf"\b(?:landed\s+in|superseded\s+by|squashed\s+into|replaced\s+by)\s+"
        rf"(?:https://github\.com/{re.escape(repo)}/pull/(\d+)|#(\d+))(?!\d)",
        re.IGNORECASE,
    )
    negated = re.compile(r"(?:\bnot|\bnever|n't|\bno\s+longer)(?:\s+\w+)?\s*$", re.IGNORECASE)
    candidates = set()
    for page in pages:
        for event in page:
            # A landing decision is made at or after the close; earlier discussion
            # ("will be superseded by #N") is a plan, not proof the work landed.
            # ISO-8601 UTC stamps from one API compare correctly as strings.
            if (event.get("event") != "commented"
                    or event.get("author_association") not in {"OWNER", "MEMBER", "COLLABORATOR"}
                    or not isinstance(event.get("created_at"), str) or event["created_at"] < closed_at):
                continue
            body = event.get("body")
            if not isinstance(body, str):
                continue
            for match in reference.finditer(body):
                if not negated.search(body[:match.start()]):
                    candidates.add(int(match.group(1) or match.group(2)))
    mention = re.compile(rf"(?:#|github\.com/{re.escape(repo)}/pull/){number}(?!\d)", re.IGNORECASE)
    closed_files = None
    for other in sorted(candidates):
        try:
            pull = _api(f"repos/{repo}/pulls/{other}", profile_home=profile_home)
        except _GateAuthError as exc:
            # The repository is already readable here, so a 404 means the number is an issue,
            # not a pull request: skip it rather than mask a later valid landing comment.
            if not str(exc).startswith("HTTP 404"):
                raise
            continue
        merge_sha = pull.get("merge_commit_sha")
        if (pull.get("merged") is not True or not isinstance(merge_sha, str)
                or not re.fullmatch(r"[0-9a-f]{40}", merge_sha)
                or (pull.get("base") or {}).get("ref") != branch):
            continue
        # The replacement must name this PR itself, so a comment cannot borrow an unrelated
        # merged PR, and its merge commit must be on the base branch.
        if not mention.search(f"{pull.get('title') or ''}\n{pull.get('body') or ''}"):
            receipt.update(superseded_by=f"https://github.com/{repo}/pull/{other}",
                           detail=f"PR closed unmerged; #{other} does not reference #{number}, "
                                  "so it is not proof this work landed.")
            continue
        if not _contains(repo, merge_sha, quote(branch, safe=""), profile_home):
            receipt.update(superseded_by=f"https://github.com/{repo}/pull/{other}",
                           detail=f"PR closed unmerged; #{other}'s merge commit {merge_sha} is not on {branch}.")
            continue
        # Tie the replacement to this PR's work: it must change every file the closed PR
        # changed, so an unrelated green merged PR named in a comment proves nothing.
        if closed_files is None:
            closed_files = _pull_files(repo, number, profile_home)
        if not closed_files or not closed_files <= _pull_files(repo, other, profile_home):
            receipt.update(superseded_by=f"https://github.com/{repo}/pull/{other}",
                           detail=f"PR closed unmerged; #{other} does not change every file this PR changed, "
                                  "so it is not proof this work landed.")
            continue
        url = f"https://github.com/{repo}/pull/{other}"
        sup = collect_acceptance(url, None, assignee, _superseding=True)
        if sup.get("ok"):
            return {**receipt, "ok": True, "classification": "success", "proof": "superseded",
                    "superseded_by": url, "superseding_merge_commit": merge_sha, "superseding": sup,
                    "detail": f"PR closed unmerged; superseded by merged {url} (merge commit {merge_sha}), which passed acceptance."}
        receipt.update(classification=sup.get("classification", "missing"), superseded_by=url,
                       detail=f"PR closed unmerged; superseding {url} did not pass acceptance: {sup.get('detail') or sup.get('classification')}")
    return receipt


def _pull_files(repo: str, number: int, profile_home: str | None) -> set[str]:
    pages = _api(f"repos/{repo}/pulls/{number}/files?per_page=100", paginate=True, profile_home=profile_home)
    return {entry["filename"] for page in pages for entry in page}


def _verdict(outcomes: list) -> str:
    return next((x for x in outcomes if x != "success"), "missing" if not outcomes else "success")


def _newest_per_app(runs: list) -> list:
    """Keep each app's newest same-name run.

    ``filter=latest`` dedupes only within a check suite, so a workflow re-triggered on the same
    head (draft -> ready under cancel-in-progress) leaves the superseded suite's failed or
    cancelled run beside its replacement. Newest is the highest id (creation order). Runs from
    different apps all still have to pass.
    """
    newest: dict = {}
    for run in sorted(runs, key=lambda r: r["id"]):
        newest[(run.get("app") or {}).get("id")] = run
    return list(newest.values())


def _accept_merged_without_required_checks(receipt: dict, repo: str, number: int, pr: dict, sha: str,
                                           branch: str, profile_home: str | None) -> dict:
    """A repository that requires no checks has nothing to qualify, but the merge itself is checkable.

    Accepted only when GitHub reads back the exact PR merged into its base, with the same reviewed
    head and a landed commit on that base branch. GitHub's merged readback is the authoritative
    containment proof here. An open PR, or any gap in that evidence, stays refused: with no
    required checks there is no CI proof to fall back on.
    """
    receipt["detail"] = "No repository-required checks are configured and the PR is not merged."
    if pr["state"] != "MERGED":
        return receipt
    current = _api(f"repos/{repo}/pulls/{number}", profile_home=profile_home)
    landed = current.get("merge_commit_sha")
    if (current.get("merged") is not True or current["head"]["sha"] != sha
            or current["base"]["ref"] != branch or not isinstance(landed, str)
            or not re.fullmatch(r"[0-9a-f]{40}", landed)):
        receipt.update(classification="stale", detail="PR merge evidence is incomplete or changed while collecting it; retry.")
        return receipt
    if not _contains(repo, landed, quote(branch, safe=""), profile_home):
        receipt.update(classification="stale",
                       detail=f"Landed commit {landed} is not on {branch}.")
        return receipt
    receipt.update(ok=True, classification="success", proof="merged-no-required-checks",
                   landed={"sha": landed, "checks": [], "classification": "success"},
                   detail=f"PR merged into {branch} as {landed}; the repository requires no checks.")
    return receipt


def _evaluate_commit(repo: str, sha: str, required: set, profile_home: str | None,
                     receipt: dict, run_filter=None, run_confirm=None) -> list:
    """Classify every required context on exactly ``sha``: recording checks in the receipt.

    ``run_filter`` is an identity filter: it keeps only the check runs it accepts, before the
    newest-per-app pick, so a newer failed or unfinished run of the same identity still wins.
    ``run_confirm`` is applied only to a selected check run that already classified as success;
    a run it rejects counts as a failure."""
    pages = _api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest",
                 paginate=True, profile_home=profile_home)
    runs = [run for page in pages for run in page["check_runs"]]
    if len({r["id"] for r in runs}) != pages[0]["total_count"]:
        raise ValueError("Incomplete check-run pagination")
    statuses = [{**s, "sha": sha} for page in _api(f"repos/{repo}/commits/{sha}/statuses?per_page=100",
                                                   paginate=True, profile_home=profile_home) for s in page]
    outcomes = []
    checks = receipt["checks"] = []
    for context, app_id in sorted(required, key=str):
        matching = [r for r in runs if r["name"] == context and
                    (app_id in (None, -1) or r["app"]["id"] == app_id)]
        if run_filter is not None:
            matching = [r for r in matching if run_filter(r)]
        # Status APIs expose an actor, not the originating integration ID.
        observed = [s for s in statuses if s["context"] == context]
        latest = max(observed, key=lambda s: s["id"]) if observed else None
        selected = _newest_per_app(matching) + ([latest] if latest and app_id in (None, -1) else [])
        if not selected:
            if latest and app_id is not None and app_id != -1:
                outcomes.append(_record_unverifiable_status(receipt, latest, sha, app_id))
            else:
                outcomes.append("missing")
                checks.append({"name": context, "classification": "missing", "head_sha": sha})
        for check in selected:
            is_run = "conclusion" in check
            outcome = check.get("conclusion") if is_run else check["state"]
            classification = _classify(check, sha, outcome, is_run)
            if (classification == "success" and is_run and run_confirm is not None
                    and not run_confirm(check)):
                classification = "failure"
            outcomes.append(classification)
            checks.append({"name": context, "id": check["id"],
                "url": check.get("html_url") or check.get("target_url"),
                "head_sha": check.get("head_sha", check.get("sha")),
                "classification": classification, "conclusion": outcome})
    return outcomes


def _contains(repo: str, ancestor: str, descendant: str, profile_home: str | None) -> bool:
    """True only when GitHub reports ``descendant`` at or ahead of ``ancestor`` with nothing behind."""
    compare = _api(f"repos/{repo}/compare/{ancestor}...{descendant}?per_page=1", profile_home=profile_home)
    return compare.get("status") in {"ahead", "identical"} and compare.get("behind_by") == 0


def _landed_proof(repo: str, pull: dict, number: int, head: str, branch: str, required: set,
                  profile_home: str | None) -> dict:
    """Required checks on the exact commit a merged PR landed as (merge or merge-queue batch commit).

    Accepted only when GitHub records the PR merged into the protected base, the landed commit
    contains the reviewed head as an ancestor (a Mergify batch is a 2-parent merge of the base
    and the head), the commit is on the base branch, and every required context is pinned to an
    app and concluded success on exactly that commit. Anything else stays non-green."""
    landed = pull.get("merge_commit_sha")
    proof = {"sha": landed, "checks": [], "classification": "missing"}
    if not isinstance(landed, str) or not re.fullmatch(r"[0-9a-f]{40}", landed):
        return {**proof, "detail": "PR merged but GitHub reports no landed commit; the PR head is not qualified."}
    if any(app_id in (None, -1) for _context, app_id in required):
        return {**proof, "detail": "A required check is not pinned to an app, so the landed commit's "
                                   "evidence cannot be attributed; the PR head is not qualified."}
    if not _contains(repo, head, landed, profile_home):
        return {**proof, "classification": "stale",
                "detail": f"Landed commit {landed} does not contain the reviewed head {head}."}
    if not _contains(repo, landed, quote(branch, safe=""), profile_home):
        return {**proof, "classification": "stale",
                "detail": f"Landed commit {landed} is not on protected branch {branch}."}
    outcomes = _evaluate_commit(repo, landed, required, profile_home, proof)
    proof["classification"] = _verdict(outcomes)
    if outcomes and set(outcomes) == {"missing"}:
        # The queue landed this PR as a nested merge commit that carries no checks of its own
        # (a later PR in the same batch moved main on to the tested tip): look for that batch.
        batch = _batch_proof(repo, number, landed, branch, required, profile_home)
        if batch is not None:
            return {**proof, **batch, "sha": landed, "batch_sha": batch.get("sha")}  # checks are the batch tip's
    if proof["classification"] == "success":
        proof["detail"] = f"PR merged into {branch} as {landed}; required checks passed on that exact commit."
    else:
        proof["detail"] = f"PR merged into {branch} as {landed}, but its required checks are {proof['classification']} there."
    return proof


_BATCH_BRANCH = "mergify/merge-queue/"
_BATCH_NUMBER = re.compile(r"^\s*-\s+number:\s+([1-9][0-9]*)\s*$", re.MULTILINE)
_BATCH_SCAN_PAGES = 50  # safety cap (5000 PRs). Reaching it without passing the PR number is an error, not "no batch".


def _is_queue_batch(pull: dict) -> bool:
    return ((pull.get("user") or {}).get("login") == "mergify[bot]"
            and str((pull.get("head") or {}).get("ref", "")).startswith(_BATCH_BRANCH))


def _listed_batches(repo: str, number: int, landed: str, branch: str, known: set,
                    profile_home: str | None) -> list:
    """Merged queue batches found by listing the base's closed PRs, newest created first.

    ``commits/{sha}/pulls`` is eventually consistent and can omit the batch, so the batch is also
    looked up through the pulls list. A queue batch is always created after the PR it carries, so
    the scan walks down by PR number and stops once it passes ``number``; it never relies on a
    fixed recency window. Running out of pages first raises rather than reporting "no batch".
    A listed PR is a candidate only when the bot opened it from a queue branch, it merged, its
    body records this PR number, and its merge commit descends from ``landed``. Every guard in
    ``_batch_proof`` then applies to it unchanged."""
    found = []
    for page in range(1, _BATCH_SCAN_PAGES + 1):
        pulls = _api(f"repos/{repo}/pulls?state=closed&base={quote(branch, safe='')}"
                     f"&sort=created&direction=desc&per_page=100&page={page}", profile_home=profile_home)
        for pull in pulls:
            tip = pull.get("merge_commit_sha")
            if (pull.get("number") in known or not _is_queue_batch(pull) or not pull.get("merged_at")
                    or number not in {int(n) for n in _BATCH_NUMBER.findall(pull.get("body") or "")}
                    or not (isinstance(tip, str) and re.fullmatch(r"[0-9a-f]{40}", tip))):
                continue
            if _contains(repo, landed, tip, profile_home):
                found.append(pull)
        if len(pulls) < 100 or min(int(p.get("number") or 0) for p in pulls) < number:
            return found
    raise ValueError(f"queue batch scan for PR {number} passed {_BATCH_SCAN_PAGES} pages without reaching it")


def _batch_proof(repo: str, number: int, landed: str, branch: str, required: set,
                 profile_home: str | None) -> dict | None:
    """Required checks on the one qualified merge-queue batch tip that contains ``landed``.

    None when no queue batch is associated with the landed commit (caller keeps its own verdict).
    Candidates come from the commit's pulls plus a listing of the base's closed PRs, because the
    former can omit the batch.
    Otherwise success only when exactly one merged draft PR opened by the queue bot from this
    repository's ``mergify/merge-queue/`` branch holds the landed commit, its recorded tip is the
    commit it merged as, that tip descends from ``landed`` and sits on the protected base, the
    bot's own batch record lists this PR number, and every required context is pinned to an app
    and green on exactly that tip with a run from the batch's own pull_request workflow run."""
    pages = _api(f"repos/{repo}/commits/{landed}/pulls?per_page=100", paginate=True, profile_home=profile_home)
    batches = [p for page in pages for p in page if _is_queue_batch(p)]
    batches += _listed_batches(repo, number, landed, branch, {p.get("number") for p in batches}, profile_home)
    if not batches:
        return None
    fail = {"classification": "stale", "checks": []}
    if len(batches) != 1:
        return {**fail, "detail": f"{len(batches)} queue batches claim landed commit {landed}; not attributable."}
    batch = batches[0]
    tip, ref = (batch.get("head") or {}).get("sha"), batch["head"]["ref"]
    where = f"queue batch #{batch.get('number')}"
    if not (isinstance(tip, str) and re.fullmatch(r"[0-9a-f]{40}", tip) and tip != landed
            and (batch["head"].get("repo") or {}).get("full_name") == repo
            and batch.get("merged_at") and (batch.get("base") or {}).get("ref") == branch
            and batch.get("merge_commit_sha") == tip):
        return {**fail, "detail": f"{where} is not a merged batch whose tip is the commit it landed as."}
    if number not in {int(n) for n in _BATCH_NUMBER.findall(batch.get("body") or "")}:
        return {**fail, "detail": f"{where} does not record PR #{number}."}
    if not _contains(repo, landed, tip, profile_home) or not _contains(repo, tip, quote(branch, safe=""), profile_home):
        return {**fail, "detail": f"{where} tip {tip} does not contain {landed} on protected branch {branch}."}
    # Only the batch's own pull_request run counts. A later scheduled or push run of the same
    # workflow on the tip (the tip becomes main's head) must neither mask nor replace it.
    runs: dict = {}

    def workflow_run(check: dict) -> dict:
        match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/actions/runs/([0-9]+)/job/[0-9]+",
                             check.get("html_url") or "")
        if not match:
            return {}
        if match[1] not in runs:
            runs[match[1]] = _api(f"repos/{repo}/actions/runs/{match[1]}", profile_home=profile_home)
        return runs[match[1]]

    def own_run(check: dict) -> bool:
        run = workflow_run(check)
        return (run.get("head_sha") == tip and run.get("head_branch") == ref
                and run.get("event") == "pull_request")

    result = {"sha": tip, "checks": [], "batch_pr": batch.get("number")}
    outcomes = _evaluate_commit(repo, tip, required, profile_home, result, run_filter=own_run,
                                run_confirm=lambda check: workflow_run(check).get("conclusion") == "success")
    result["classification"] = _verdict(outcomes)
    if result["classification"] != "success":
        return {**result, "detail": f"PR merged as {landed} inside {where} ({tip}), but its required checks are "
                                    f"{result['classification']} there."}
    return {**result, "detail": f"PR merged into {branch} as {landed}, inside {where} whose tip {tip} "
                                "passed the required checks."}


def _record_unverifiable_status(receipt: dict, status: dict, sha: str, app_id: int) -> str:
    """Retain observed status evidence without treating an actor as an App."""
    classification = "unverifiable_app"
    receipt["checks"].append({
        "name": status["context"], "id": status["id"], "url": status.get("target_url"),
        "head_sha": sha, "classification": classification,
        "conclusion": status["state"], "required_app_id": app_id,
    })
    receipt["detail"] = (
        "A required context exists as a commit status, but GitHub's status API does not "
        "expose its originating GitHub App ID; the configured app pin cannot be verified."
    )
    receipt["recovery"] = (
        "Obtain authoritative GitHub App attribution before retrying completion; "
        "do not remove the source pin or force completion. Use kanban_block to retain "
        "the task and workspace while this native capability is unavailable."
    )
    return classification


def _classify(check: dict, sha: str, outcome: str | None, is_run: bool) -> str:
    if check.get("head_sha", check.get("sha")) != sha:
        return "stale"
    if is_run and check.get("status") != "completed":
        return "pending"
    if outcome is None:
        return "infra"
    return {"success": "success", "failure": "failure", "error": "infra", "pending": "pending"}.get(outcome, "infra")
