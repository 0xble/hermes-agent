"""t_bdc66a06 shape: a PR-URL contract whose PR was CLOSED and squashed into a merged PR."""
import re

import pytest

from hermes_cli import kanban_pr_acceptance as acc

OLD, NEW = 1420, 1499
OLD_HEAD, NEW_HEAD, NEW_MERGE = "5" * 40, "6" * 40, "7" * 40
REPO = "acme/repo"
OLD_URL = f"https://github.com/{REPO}/pull/{OLD}"


def _router(monkeypatch, *, old_state="CLOSED", timeline=None, new_merged=True,
            new_conclusion="success", new_state="MERGED", new_merge=NEW_MERGE, new_base="main"):
    timeline = [[{"event": "cross-referenced", "source": {"issue": {
        "number": NEW, "pull_request": {"url": "u"}, "repository": {"full_name": REPO}}}}]] if timeline is None else timeline
    seen = []

    def api(endpoint, *, query=None, paginate=False, profile_home=None):
        seen.append(endpoint)
        if endpoint == "graphql":
            number = int(re.search(r"pullRequest\(number:(\d+)", query)[1])
            old = number == OLD
            return {"data": {"repository": {"pullRequest": {
                "headRefOid": OLD_HEAD if old else NEW_HEAD, "baseRefName": "main",
                "state": old_state if old else new_state,
                "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                    {"context": "ci", "app": {"databaseId": 1}}]}}}}}}
        if "/timeline" in endpoint:
            assert f"/issues/{OLD}/" in endpoint
            return timeline
        if "/rules/branches/" in endpoint or endpoint.endswith("/statuses?per_page=100"):
            return [[]]
        if "/compare/" in endpoint:
            return {"status": "ahead", "behind_by": 0}
        if "/check-runs" in endpoint:
            return [{"total_count": 1, "check_runs": [{
                "id": 9, "name": "ci", "head_sha": NEW_HEAD, "app": {"id": 1}, "status": "completed",
                "conclusion": new_conclusion, "html_url": "https://github.com/acme/repo/actions/runs/9"}]}]
        if endpoint == f"repos/{REPO}/pulls/{NEW}":
            return {"head": {"sha": NEW_HEAD}, "base": {"ref": new_base}, "state": "closed",
                    "merged": new_merged, "merge_commit_sha": new_merge if new_merged else None}
        raise AssertionError(endpoint)

    monkeypatch.setattr(acc, "_api", api)
    return seen


def test_closed_pr_superseded_by_a_merged_pr_is_accepted(monkeypatch):
    _router(monkeypatch)
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert receipt["ok"], receipt
    assert receipt["proof"] == "superseded"
    assert receipt["superseded_by"] == f"https://github.com/{REPO}/pull/{NEW}"
    assert receipt["superseding_merge_commit"] == NEW_MERGE and NEW_MERGE in receipt["detail"]
    assert receipt["head_sha"] == OLD_HEAD and receipt["superseding"]["head_sha"] == NEW_HEAD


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
])
def test_closed_pr_without_a_verified_superseding_merge_stays_rejected(monkeypatch, fault):
    _router(monkeypatch, **fault)
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert not receipt["ok"] and receipt["classification"] != "success"


def test_superseder_must_not_itself_be_a_closed_pr(monkeypatch):
    _router(monkeypatch, new_state="CLOSED")
    receipt = acc.collect_acceptance(OLD_URL, None)
    assert not receipt["ok"]


def test_orchestrator_repairs_contract_and_frees_a_triage_card(tmp_path, monkeypatch):
    """The card stuck in triage with a stale PR contract: edit the contract (audited), promote, done."""
    import json

    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="stuck", completion_contract=OLD_URL, triage=True)
        with pytest.raises(ValueError):
            kb.edit_task(conn, tid, completion_contract="not a contract")
        assert kb.edit_task(conn, tid, completion_contract="local-only", actor="orchestrator")
        assert kb.get_task(conn, tid).completion_contract == "local-only"
        event = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='contract_changed'", (tid,)).fetchone()[0])
        assert event == {"from": OLD_URL, "to": "local-only", "actor": "orchestrator"}
        assert kb.promote_task(conn, tid, actor="orchestrator", reason="contract repaired") == (True, None)
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.complete_task(conn, tid, summary="done")
        assert not kb.edit_task(conn, tid, completion_contract=OLD_URL)
        assert kb.get_task(conn, tid).completion_contract == "local-only"
