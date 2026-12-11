"""t_bdc66a06 shape: a PR-URL contract whose PR was CLOSED and squashed into a merged PR."""
import re

import pytest

from hermes_cli import kanban_pr_acceptance as acc

OLD, NEW = 1420, 1499
OLD_HEAD, NEW_HEAD, NEW_MERGE = "5" * 40, "6" * 40, "7" * 40
REPO = "acme/repo"
OLD_URL = f"https://github.com/{REPO}/pull/{OLD}"
ISSUE = 1450
CLOSED_AT = "2026-12-02T09:30:05Z"


def _router(monkeypatch, *, old_state="CLOSED", timeline=None, new_merged=True,
            new_conclusion="success", new_state="MERGED", new_merge=NEW_MERGE, new_base="main",
            new_files=("hermes_cli/kanban.py", "tests/test_kanban.py"),
            new_body=f"Squashes #{OLD} and others.", merge_on_base=True, closed_at=CLOSED_AT):
    cross_reference = {"event": "cross-referenced", "source": {"issue": {
        "number": NEW, "pull_request": {"url": "u"}, "repository": {"full_name": REPO}}}}
    landed_comment = {"event": "commented", "author_association": "OWNER",
                      "body": f"Landed in https://github.com/{REPO}/pull/{NEW} "
                              f"(merge {NEW_MERGE}), which squashed this PR at its reviewed head."}
    timeline = [[cross_reference, landed_comment]] if timeline is None else timeline
    for page in timeline:
        for event in page:
            if event.get("event") == "commented":
                event.setdefault("created_at", CLOSED_AT)
    seen = []

    def api(endpoint, *, query=None, paginate=False, profile_home=None):
        seen.append(endpoint)
        if endpoint == "graphql":
            number = int(re.search(r"pullRequest\(number:(\d+)", query)[1])
            old = number == OLD
            return {"data": {"repository": {"pullRequest": {
                "headRefOid": OLD_HEAD if old else NEW_HEAD, "baseRefName": "main",
                "state": old_state if old else new_state, "closedAt": closed_at if old else None,
                "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                    {"context": "ci", "app": {"databaseId": 1}}]}}}}}}
        if "/timeline" in endpoint:
            assert f"/issues/{OLD}/" in endpoint
            return timeline
        if "/rules/branches/" in endpoint or endpoint.endswith("/statuses?per_page=100"):
            return [[]]
        if "/compare/" in endpoint:
            if endpoint.startswith(f"repos/{REPO}/compare/{NEW_MERGE}...") and not merge_on_base:
                return {"status": "diverged", "behind_by": 1}
            return {"status": "ahead", "behind_by": 0}
        if "/check-runs" in endpoint:
            return [{"total_count": 1, "check_runs": [{
                "id": 9, "name": "ci", "head_sha": NEW_HEAD, "app": {"id": 1}, "status": "completed",
                "conclusion": new_conclusion, "html_url": "https://github.com/acme/repo/actions/runs/9"}]}]
        if endpoint.startswith(f"repos/{REPO}/pulls/{OLD}/files"):
            return [[{"filename": "hermes_cli/kanban.py"}]]
        if endpoint.startswith(f"repos/{REPO}/pulls/{NEW}/files"):
            return [[{"filename": name} for name in new_files]]
        if endpoint == f"repos/{REPO}/pulls/{ISSUE}":
            raise acc._GateAuthError(f"HTTP 404 on {endpoint}")
        if endpoint == f"repos/{REPO}/pulls/{NEW}":
            return {"head": {"sha": NEW_HEAD}, "base": {"ref": new_base}, "state": "closed",
                    "title": "batch", "body": new_body,
                    "merged": new_merged, "merge_commit_sha": new_merge if new_merged else None}
        raise AssertionError(endpoint)

    monkeypatch.setattr(acc, "_api", api)
    return seen


def _contract(conn, task_id):
    from hermes_cli import kanban_db as kb

    task = kb.get_task(conn, task_id)
    assert task is not None
    return task.completion_contract


def test_closed_pr_superseded_by_a_merged_pr_is_accepted(monkeypatch):
    _router(monkeypatch)
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert receipt["ok"], receipt
    assert receipt["proof"] == "superseded"
    assert receipt["superseded_by"] == f"https://github.com/{REPO}/pull/{NEW}"
    assert receipt["superseding_merge_commit"] == NEW_MERGE and NEW_MERGE in receipt["detail"]
    assert receipt["head_sha"] == OLD_HEAD and receipt["superseding"]["head_sha"] == NEW_HEAD


def test_trusted_landing_comment_alone_is_sufficient(monkeypatch):
    _router(monkeypatch, timeline=[[{
        "event": "commented", "author_association": "MEMBER",
        "body": f"Superseded by #{NEW}",
    }]])
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert receipt["ok"] and receipt["superseding_merge_commit"] == NEW_MERGE


@pytest.mark.parametrize("fault", [
    {"timeline": [[]]},
    {"timeline": [[{"event": "cross-referenced", "source": {"issue": {
        "number": NEW, "pull_request": {"url": "u"}, "repository": {"full_name": "other/repo"}}}}]]},
    {"timeline": [[{"event": "cross-referenced", "source": {"issue": {"number": NEW}}}]]},
    {"new_merged": False},
    {"new_merge": None},
    {"new_merge": "not-a-sha"},
    {"new_base": "develop"},
    {"new_conclusion": "failure"},
    {"new_files": ("docs/unrelated.md",)},
    {"new_body": "Unrelated work."},
    {"new_body": f"Follows up #{OLD}0."},
    {"merge_on_base": False},
    {"closed_at": None},
    {"timeline": [[{"event": "commented", "author_association": "OWNER",
                    "body": f"Landed in #{NEW}", "created_at": "2026-12-01T00:00:00Z"}]]},
    {"timeline": [[{"event": "commented", "author_association": "OWNER",
                    "body": f"This was not superseded by #{NEW}; it was abandoned."}]]},
    {"timeline": [[{"event": "commented", "author_association": "OWNER",
                    "body": f"It isn't replaced by #{NEW}."}]]},
], ids=["no-timeline", "other-repo-xref", "issue-xref", "unmerged", "no-merge-sha", "bad-merge-sha",
        "other-base", "failing", "unrelated-files", "no-reference", "prefix-number", "merge-off-base",
        "no-closed-at", "comment-before-close", "negated", "negated-contraction"])
def test_closed_pr_without_a_verified_superseding_merge_stays_rejected(monkeypatch, fault):
    _router(monkeypatch, **fault)
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert not receipt["ok"] and receipt["classification"] != "success"


def test_a_comment_naming_an_issue_does_not_mask_a_valid_landing_comment(monkeypatch):
    _router(monkeypatch, timeline=[[
        {"event": "commented", "author_association": "OWNER", "body": f"Superseded by #{ISSUE}"},
        {"event": "commented", "author_association": "OWNER", "body": f"Landed in #{NEW}"},
    ]])
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert receipt["ok"], receipt
    assert receipt["superseded_by"] == f"https://github.com/{REPO}/pull/{NEW}"


def test_cross_reference_without_an_explicit_landing_comment_stays_rejected(monkeypatch):
    _router(monkeypatch, timeline=[[{"event": "cross-referenced", "source": {"issue": {
        "number": NEW, "pull_request": {"url": "u"}, "repository": {"full_name": REPO}}}}]])
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert not receipt["ok"] and receipt["classification"] != "success"


def test_landing_comment_from_an_untrusted_author_stays_rejected(monkeypatch):
    _router(monkeypatch, timeline=[[{
        "event": "commented", "author_association": "NONE",
        "body": f"Landed in https://github.com/{REPO}/pull/{NEW}",
    }]])
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert not receipt["ok"] and receipt["classification"] != "success"


def test_superseder_must_not_itself_be_a_closed_pr(monkeypatch):
    _router(monkeypatch, new_state="CLOSED")
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert not receipt["ok"]


def test_orchestrator_repairs_contract_and_frees_a_triage_card(tmp_path, monkeypatch):
    """The card stuck in triage with a stale PR contract: correct the contract, promote, done."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="stuck", completion_contract=OLD_URL, triage=True)
        assert acc.correct_contract(conn, tid, "local-only")
        assert kb.promote_task(conn, tid, actor="orchestrator", reason="contract repaired") == (True, None)
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.complete_task(conn, tid, summary="done")


def test_orchestrator_cli_can_change_a_contract(tmp_path, monkeypatch):
    from hermes_cli import kanban as kc
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="orchestrator card", completion_contract=OLD_URL)

    output = kc.run_slash(f"edit {tid} --completion-contract local-only")

    assert f"Edited {tid}" in output
    with connect() as conn:
        assert _contract(conn, tid) == "local-only"


@pytest.mark.parametrize("dispatcher_owned", [True, False], ids=["worker", "delegated-child-or-cron"])
def test_worker_cli_cannot_change_its_own_contract(tmp_path, monkeypatch, dispatcher_owned):
    from hermes_cli import kanban as kc
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="worker card", completion_contract=OLD_URL)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setattr("agent.delegation_context.is_dispatcher_owned_worker_context",
                        lambda: dispatcher_owned)

    output = kc.run_slash(f"edit {tid} --completion-contract local-only")

    assert "orchestrator-only" in output
    with connect() as conn:
        assert _contract(conn, tid) == OLD_URL
