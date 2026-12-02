"""Merged-PR acceptance: repos with no required checks, superseded same-name runs, malformed evidence."""
import json
import os
import sys
import threading
from typing import Any
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect
from hermes_cli.kanban_pr_acceptance import collect_acceptance

HEAD, LANDED = "1" * 40, "3" * 40
PR = "https://github.com/acme/repo/pull/7"


@pytest.fixture
def github(tmp_path, monkeypatch):
    state = {"required": [], "merged": True, "landed": LANDED, "runs": [],
             "compare": {(HEAD, LANDED): ("ahead", 0), (LANDED, "main"): ("ahead", 0)}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/graphql":
                value = {"data": {"repository": {"pullRequest": {
                    "headRefOid": HEAD, "baseRefName": "main",
                    "state": "MERGED" if state["merged"] else "OPEN",
                    "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                        {"context": c, "app": {"databaseId": 1}} for c in state["required"]]}}}}}}
            elif "/rules/branches/" in path or path.endswith("/statuses"):
                value = [[]]
            elif path.endswith("/check-runs"):
                value = [{"total_count": len(state["runs"]), "check_runs": state["runs"]}]
            elif "/compare/" in path:
                pair = tuple(path.split("/compare/")[1].split("..."))
                status, behind = state["compare"].get(pair, ("diverged", 1))
                value = {"status": status, "behind_by": behind}
            elif "/pulls/" in path:
                value = {"head": {"sha": HEAD}, "base": {"ref": "main"},
                         "state": "closed" if state["merged"] else "open",
                         "merged": state["merged"], "merge_commit_sha": state["landed"]}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport sys,urllib.request\n"
                  f"u='http://127.0.0.1:{server.server_port}/'+sys.argv[2]\n"
                  "print(urllib.request.urlopen(u).read().decode())\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _run(run_id, conclusion, status="completed"):
    return {"id": run_id, "name": "qualification", "head_sha": HEAD, "app": {"id": 1},
            "status": status, "conclusion": conclusion}


@pytest.mark.platforms("posix")
def test_merged_pr_in_repo_without_required_checks_is_accepted(github):
    with connect() as conn:
        tid = kb.create_task(conn, title="docs", completion_contract="acme/repo")
        assert kb.complete_task(conn, tid, result="done", metadata={"published_pr": PR})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["ok"] and receipt["proof"] == "merged-no-required-checks"
    assert receipt["head_sha"] == HEAD and receipt["landed"]["sha"] == LANDED


NO_CHECKS_FAIL_CLOSED = {
    "open PR": {"merged": False},
    "no landed commit": {"landed": None},
    "landed commit not on the base branch": {"compare": {(LANDED, "main"): ("diverged", 1)}},
}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("fault", list(NO_CHECKS_FAIL_CLOSED))
def test_no_required_checks_still_fails_closed_without_merge_evidence(github, fault):
    github.update(NO_CHECKS_FAIL_CLOSED[fault])
    receipt = collect_acceptance(PR, None)
    assert not receipt["ok"] and receipt["classification"] != "success"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("older, newer, accepted", [
    ("failure", "success", True),
    ("cancelled", "success", True),
    ("success", "failure", False),
    ("success", None, False),
])
def test_newest_same_name_run_decides_regardless_of_page_order(github, older, newer, accepted):
    """A draft-era run superseded by a later run on the same SHA (t_cc1c5e0f / PR #66 shape)."""
    github["required"] = ["qualification"]
    new_run = _run(11, newer, status="completed" if newer else "queued")
    for runs in ([_run(10, older), new_run], [new_run, _run(10, older)]):
        github["runs"] = runs
        receipt = collect_acceptance(PR, None)
        assert receipt["ok"] is accepted
        assert [c["id"] for c in receipt["checks"]] == [11]


@pytest.mark.platforms("posix")
def test_runs_from_different_apps_must_all_pass(github):
    github["required"] = ["qualification"]
    github["runs"] = [_run(10, "failure"), {**_run(11, "success"), "app": {"id": 2}}]
    # The check is pinned to app 1, so only app 1's newest run counts and it failed.
    assert not collect_acceptance(PR, None)["ok"]


@pytest.mark.platforms("posix")
def test_structured_published_pr_is_refused_with_an_actionable_reason(github):
    """t_7616b129 passed a dict as published_pr and got a generic infra refusal."""
    receipt = collect_acceptance("acme/repo", {"url": PR, "number": 7})  # type: ignore[arg-type]
    assert not receipt["ok"] and receipt["classification"] == "missing"
    assert "string" in receipt["detail"]
