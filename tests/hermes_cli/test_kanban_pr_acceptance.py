"""Two lifecycle invariants, using real SQLite and a local GitHub HTTP contract."""
import json
import os
import sys
import threading
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect


@pytest.fixture
def github(tmp_path, monkeypatch):
    state = {"conclusion": "success", "head": "a" * 40, "reads": 0, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            sha = state["head"]
            if self.path == "/graphql":
                value = {"data": {"repository": {"pullRequest": {
                    "headRefOid": sha, "baseRefName": "main", "state": "OPEN",
                    "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                        {"context": "required", "app": {"databaseId": 1}}]}}}}}}
            elif "/rules/branches/" in self.path:
                value = [[]]
            elif "/check-runs" in self.path:
                run = {"id": 42, "name": "required", "head_sha": sha,
                       "app": {"id": 1}, "status": "in_progress" if state["conclusion"] == "pending" else "completed", "conclusion": state["conclusion"],
                       "html_url": "https://github.com/acme/repo/actions/runs/42"}
                if state.get("stale"):
                    run["head_sha"] = "b" * 40
                runs = [] if state.get("missing") else [run]
                value = [{"total_count": 100 + len(runs), "check_runs": [
                    {**run, "id": 1000 + i, "name": "optional", "conclusion": "skipped"}
                    for i in range(100)]}, {"total_count": 100 + len(runs), "check_runs": runs}]
                if state.get("race"):
                    state["race"]()
                if state.get("head_change"):
                    state["head"] = "b" * 40
            elif "/statuses" in self.path:
                value = [[]]
            elif "/pulls/" in self.path:
                value = {"head": {"sha": sha}, "base": {"ref": "main"}, "state": "open"}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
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


@pytest.mark.platforms("linux")
def test_pr_completion_requires_current_required_evidence(github):
    with connect() as conn:
        for conclusion in ("failure", "pending", "cancelled", "timed_out", "action_required", "neutral", "skipped", None, "success"):
            github.update(conclusion=conclusion, head="a" * 40)
            tid = kb.create_task(conn, title="Publish", completion_contract="acme/repo")
            ok = kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert ok is (conclusion == "success")
            task = kb.get_task(conn, tid)
            assert (task.status == "done") is ok
            receipts = [json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
            assert receipts and receipts[-1]["head_sha"] == "a" * 40
            if not ok:
                assert task.status in {"running", "ready", "blocked", "review"}
                assert "retry" in receipts[-1]["recovery"]
                assert receipts[-1]["checks"][0]["id"] == 42
        for fault in ("missing", "stale", "head_change"):
            github.update(conclusion="success", head="a" * 40)
            github[fault] = True
            tid = kb.create_task(conn, title=fault, completion_contract="acme/repo")
            assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).status != "done"
            github.pop(fault)
        # Omission and a sibling repository cannot downgrade the stored declaration.
        tid = kb.create_task(conn, title="publish", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, summary="local green")
        assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/other/repo/pull/7"})
        before = len(github["requests"])
        local = kb.create_task(conn, title="local", completion_contract="local-only")
        assert kb.complete_task(conn, local, summary="https://github.com/acme/repo/pull/7 is background context")
        assert len(github["requests"]) == before


@pytest.mark.platforms("linux")
def test_acceptance_receipts_and_terminal_write_share_run_ownership(github):
    with connect() as conn:
        for conclusion in ("success", "failure"):
            tid = kb.create_task(conn, title="race", completion_contract="acme/repo")
            owner = kb.claim_task(conn, tid)
            run_id = owner.current_run_id
            def reclaim():
                with connect() as rival:
                    assert kb.block_task(rival, tid, reason="Reassigned during acceptance")
                    assert kb.unblock_task(rival, tid)
                    github["replacement"] = kb.claim_task(rival, tid).current_run_id
            github.update(conclusion=conclusion, race=reclaim)
            assert not kb.complete_task(conn, tid, result="done", expected_run_id=run_id,
                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).current_run_id == github["replacement"]
            assert github["replacement"] != run_id
            assert kb.get_task(conn, tid).status != "done"
            assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0] == 0
            github.pop("race")


# --- #122689: acceptance must read the repo as the ASSIGNEE profile's gh login ---

@pytest.mark.platforms("posix")
def test_acceptance_runs_gh_as_the_assignee_profile(tmp_path, monkeypatch):
    """The gh child env carries the assignee's own GH credentials (its .env),
    never the ambient/launch residue, and an invisible repo is classified
    `auth` naming the repository — not a retryable `infra` failure."""
    from pathlib import Path

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=b-token\nBWS_ACCESS_TOKEN=b-vault\n"
                                        "OP_SERVICE_ACCOUNT_TOKEN=b-op\n", encoding="utf-8")
    # Ambient residue that must NOT decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport json, os\n"
                  f"json.dump(dict(os.environ), open({str(env_dump)!r}, 'w'))\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status != "done"
        receipts = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
        assert receipts[-1]["classification"] == "auth"
        assert "acme/repo" in receipts[-1]["detail"]
    captured = json.loads(env_dump.read_text())
    assert captured["GH_TOKEN"] == "b-token"
    # gh never needs the profile's vault bootstrap token, even though its .env holds one.
    assert "BWS_ACCESS_TOKEN" not in captured and "OP_SERVICE_ACCOUNT_TOKEN" not in captured
    assert captured.get("GH_CONFIG_DIR") != "/nonexistent/launch/gh"
    assert "credentials" in (kb.get_task(conn, tid).last_failure_error or "")


@pytest.mark.platforms("posix")
def test_assignee_without_own_gh_login_never_falls_through_to_ambient_login(tmp_path, monkeypatch):
    """An assignee profile with no GH_TOKEN/GH_CONFIG_DIR of its own must not inherit the
    launch user's ~/.config/gh (HOME/XDG_CONFIG_HOME stay the launch process's): gh is pinned
    to a profile-owned config dir, its 'not logged in' exit is classified `auth` naming the profile."""
    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "launch-xdg"))

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Real gh: GH_CONFIG_DIR wins; a config dir without hosts.yml means "not logged in" (exit 4).
    gh.write_text(f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                  f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
                  "if 'GH_CONFIG_DIR' in os.environ and not os.path.exists(os.environ['GH_CONFIG_DIR']):\n"
                  "    sys.exit(4)\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'b'" in receipt["detail"] and "no login" in receipt["detail"]
    captured = json.loads(env_dump.read_text(encoding="utf-8-sig"))
    assert captured["GH_CONFIG_DIR"] == str(assignee_home / "gh")
    assert "GH_TOKEN" not in captured and "GITHUB_TOKEN" not in captured


@pytest.mark.platforms("posix")
def test_gh_env_carries_only_gh_credentials_not_the_whole_profile_scope(tmp_path, monkeypatch):
    """#134669: gh needs only its own login, so the child env must not overlay the assignee
    profile's entire secret scope — provider keys and adapter secrets stay out — while the
    #122689 identity guarantees still hold (the assignee's own GH_TOKEN wins over ambient)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(
        "GH_TOKEN=b-token\nWEIXIN_ADAPTER_SECRET=wx-secret-xyz\nPROVIDER_API_KEY=sk-zzz-999\n",
        encoding="utf-8")
    # Ambient residue that must not decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env["GH_TOKEN"] == "b-token"  # assignee identity preserved over ambient
    assert "WEIXIN_ADAPTER_SECRET" not in env  # non-gh profile secret stays out
    assert "PROVIDER_API_KEY" not in env  # the assignee's provider key stays out too
    # Ambient GH_CONFIG_DIR is dropped and no fail-closed pin fires (a GH_TOKEN exists),
    # so gh's config dir is simply absent from the child env.
    assert "GH_CONFIG_DIR" not in env


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("token_key", ["GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"])
def test_enterprise_only_profile_still_gets_the_fail_closed_pin(tmp_path, monkeypatch, token_key):
    """Every acceptance call targets github.com, where gh ignores the enterprise token vars and
    GH_HOST. A profile holding only an enterprise login therefore has no github.com login: it
    must get the pin, not fall through to the launcher's ~/.config/gh/hosts.yml (#134669)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(f"GH_HOST=ghe.corp\n{token_key}=ghe-token\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env.get("GH_TOKEN") != "launch-token"
    assert token_key not in env and "GH_HOST" not in env
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_drops_ambient_enterprise_login_on_loginless_profile(tmp_path, monkeypatch):
    """#134669 follow-up: the enterprise login keys are on no strip list, so an ambient
    GHE token (the launcher's) surviving into a routed profile with no gh login of its
    own would satisfy the fail-closed check and run gh as the launcher — the #122689
    identity leak for GitHub Enterprise. The trio must be dropped, and the pin must fire."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("OPENAI_API_KEY=sk-aaa\n", encoding="utf-8")
    # Ambient enterprise login the launcher happens to carry.
    monkeypatch.setenv("GH_HOST", "ghe.corp")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "launch-ghe")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "launch-ghe-2")

    env = _gh_env(str(assignee_home)) or {}
    assert "GH_HOST" not in env and "GH_ENTERPRISE_TOKEN" not in env
    assert "GITHUB_ENTERPRISE_TOKEN" not in env
    # No login of its own survived, so the fail-closed pin fires instead of a fall-through.
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_keeps_the_assignee_profiles_own_proxy(tmp_path, monkeypatch):
    """A routed child loses the launcher's .env, so a proxy in the assignee's own .env must still
    reach gh or it cannot reach github.com; a proxy is not a login, so the pin still fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("HTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=localhost\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == "localhost"
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_empty_transport_var_in_assignee_env_clears_the_inherited_one(tmp_path, monkeypatch):
    """``NO_PROXY=`` in the assignee's .env clears a shell-wide ``NO_PROXY=*`` (else gh would bypass
    the assignee's proxy); an empty login key still is no login, so the pin fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.setenv("NO_PROXY", "*")
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=\nHTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == ""
    assert "GH_TOKEN" not in env and env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


def test_assigned_card_with_unresolvable_profile_is_auth_not_ambient(tmp_path, monkeypatch):
    """A card assigned to a profile that no longer exists must not run gh as the completing
    process's ambient login: classification `auth` naming the profile, gh never invoked."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))  # any gh spawn would fail as infra
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-ghost", completion_contract="acme/repo", assignee="ghost")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'ghost'" in receipt["detail"] and "cannot be resolved" in receipt["detail"]


# --- Two-step CI: a merged PR is accepted on the exact commit it landed as ---

HEAD, BASE, LANDED = "1" * 40, "2" * 40, "3" * 40
QUEUE_APP = 15368


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """GitHub as a Mergify-queued merge left it: the PR head's ordinary-event `qualification`
    is red, the 2-parent batch commit (parents BASE, HEAD) that landed on main is green."""
    state = {"merged": True, "landed": LANDED, "app": QUEUE_APP, "requests": [], "urls": {},
             "commit_pulls": [], "run_meta": {},
             "listed_pulls": [],
             "runs": {HEAD: [("qualification", "failure", QUEUE_APP), ("pr-checks", "success", QUEUE_APP)],
                      LANDED: [("qualification", "success", QUEUE_APP), ("qualification", "success", QUEUE_APP)]},
             # GitHub compare: status of the second ref relative to the first.
             "compare": {(HEAD, LANDED): ("ahead", 0), (LANDED, "main"): ("ahead", 0)}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            state["requests"].append(path)
            if path == "/graphql":
                value = {"data": {"repository": {"pullRequest": {
                    "headRefOid": HEAD, "baseRefName": "main",
                    "state": "MERGED" if state["merged"] else "OPEN",
                    "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                        {"context": "qualification", "app": {"databaseId": state["app"]}}]}}}}}}
            elif "/commits/" in path and path.endswith("/pulls"):
                value = [state["commit_pulls"]]
            elif path.endswith("/pulls"):
                # created-desc pages of 100, like GitHub's pulls list
                page = int(parse_qs(urlsplit(self.path).query).get("page", ["1"])[0])
                value = state["listed_pulls"][(page - 1) * 100: page * 100]
            elif "/actions/runs/" in path:
                value = state["run_meta"].get(path.split("/")[-1], {})
            elif "/rules/branches/" in path or path.endswith("/statuses"):
                value = [[]]
            elif path.endswith("/check-runs"):
                sha = path.split("/")[-2]
                runs = [{"id": 10 * i + 1, "name": name, "head_sha": state.get("run_sha", sha),
                         "app": {"id": app}, "status": "in_progress" if c is None else "completed",
                         "conclusion": c,
                         "html_url": (url[0] if url else state["urls"].get(sha, f"https://github.com/acme/repo/runs/{i}"))}
                        for i, (name, c, app, *url) in enumerate(state["runs"].get(sha, []))]
                value = [{"total_count": len(runs), "check_runs": runs}]
            elif "/compare/" in path:
                ancestor, descendant = path.split("/compare/")[1].split("...")
                status, behind = state["compare"].get((ancestor, descendant), ("diverged", 1))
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

        def log_message(self, *args):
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


@pytest.mark.platforms("posix")
def test_merged_pr_completes_on_its_green_queue_batch_commit(queue):
    """Everguide #1434 / Meridian #661 shape: red ordinary `qualification` on the PR head,
    green on the 2-parent Mergify batch commit main landed as. The card completes, and the
    receipt keeps the reviewed head and names the exact landed commit and its checks."""
    with connect() as conn:
        tid = kb.create_task(conn, title="queued", completion_contract="acme/repo")
        assert kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status == "done"
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["ok"] and receipt["proof"] == "landed-commit"
    assert receipt["head_sha"] == HEAD and receipt["landed"]["sha"] == LANDED
    assert {c["head_sha"] for c in receipt["landed"]["checks"]} == {LANDED}
    assert [c["classification"] for c in receipt["checks"]] == ["failure"]


FAIL_CLOSED = {
    "unmerged PR keeps exact-head acceptance": {"merged": False},
    "landed qualification failed": {"runs": {LANDED: [("qualification", "failure", QUEUE_APP)]}},
    "landed qualification still running": {"runs": {LANDED: [("qualification", None, QUEUE_APP)]}},
    "one landed run failed beside a green one": {"runs": {LANDED: [("qualification", "success", QUEUE_APP),
                                                                    ("qualification", "failure", QUEUE_APP)]}},
    "landed qualification from another app": {"runs": {LANDED: [("qualification", "success", 999)]}},
    "landed commit has no qualification": {"runs": {LANDED: [("pr-checks", "success", QUEUE_APP)]}},
    "landed run reports another sha": {"run_sha": "4" * 40},
    "landed commit does not contain the reviewed head": {"compare": {(LANDED, "main"): ("ahead", 0)}},
    "landed commit is not on the protected base": {"compare": {(HEAD, LANDED): ("ahead", 0)}},
    "GitHub records no landed commit": {"landed": None},
    "required check not pinned to an app": {"app": None},
}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("fault", list(FAIL_CLOSED))
def test_landed_commit_proof_fails_closed(queue, fault):
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    runs = {**queue["runs"], **FAIL_CLOSED[fault].get("runs", {})}
    queue.update(FAIL_CLOSED[fault], runs=runs)
    receipt = collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert not receipt["ok"]
    assert receipt["classification"] != "success"
    assert receipt["head_sha"] == HEAD


@pytest.mark.platforms("posix")
def test_green_merged_head_needs_no_landed_lookup(queue):
    """Same-SHA behavior is unchanged: a green PR head is accepted on its own evidence."""
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    queue["runs"][HEAD] = [("qualification", "success", QUEUE_APP)]
    queue["runs"][LANDED] = [("qualification", "failure", QUEUE_APP)]
    receipt = collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert receipt["ok"] and receipt["proof"] == "merged-head" and "landed" not in receipt
    assert not any("/compare/" in path or LANDED in path for path in queue["requests"])


# --- Nested merge: the landed commit has no checks, a later queue batch tip does ---

TIP, BATCH_REF, RUN = "5" * 40, "mergify/merge-queue/abc", "777"
BATCH_BODY = "batch\n```yaml\npull_requests:\n  - number: 7\n    scopes: []\n  - number: 8\n    scopes: []\n```"


@pytest.fixture
def nested(queue):
    """#1418 shape: PR 7 landed as LANDED (no checks); the draft batch PR's tip TIP contains it."""
    queue["runs"] = {HEAD: [("pr-checks", "success", QUEUE_APP)], LANDED: [],
                     TIP: [("qualification", "success", QUEUE_APP)]}
    queue["urls"][TIP] = f"https://github.com/acme/repo/actions/runs/{RUN}/job/1"
    queue["commit_pulls"] = [{"number": 9, "user": {"login": "mergify[bot]"}, "body": BATCH_BODY,
                              "merged_at": "2026-12-01T00:00:00Z", "merge_commit_sha": TIP, "base": {"ref": "main"},
                              "head": {"sha": TIP, "ref": BATCH_REF, "repo": {"full_name": "acme/repo"}}}]
    queue["run_meta"][RUN] = {"head_sha": TIP, "head_branch": BATCH_REF, "event": "pull_request",
                              "conclusion": "success"}
    queue["compare"].update({(LANDED, TIP): ("ahead", 0), (TIP, "main"): ("identical", 0)})
    return queue


@pytest.mark.platforms("posix")
def test_nested_merge_is_accepted_on_its_qualified_batch_tip(nested):
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    receipt = collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert receipt["ok"], receipt
    assert receipt["proof"] == "queue-batch"
    assert receipt["landed"]["sha"] == LANDED and receipt["landed"]["batch_sha"] == TIP
    assert {c["head_sha"] for c in receipt["landed"]["checks"]} == {TIP}


def _drop(key, value=None):
    def edit(state):
        state["commit_pulls"][0].pop(key, None) if value is None else state["commit_pulls"][0].update({key: value})
    return edit


@pytest.mark.platforms("posix")
def test_batch_omitted_by_commit_pulls_is_found_by_listing(nested):
    """GitHub's commit-pulls lookup is eventually consistent and sometimes returns only the PR
    itself. The batch must still be found (through the closed-PR listing) and fully verified."""
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    nested["listed_pulls"] = nested["commit_pulls"]
    nested["commit_pulls"] = [{"number": 7, "user": {"login": "dev"}, "head": {"ref": "feature/x"}}]
    receipt = collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert receipt["ok"], receipt
    assert receipt["proof"] == "queue-batch"
    assert receipt["landed"]["batch_sha"] == TIP


@pytest.mark.platforms("posix")
def test_listed_batch_keeps_every_guard(nested):
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    nested["listed_pulls"] = nested["commit_pulls"]
    nested["commit_pulls"] = []
    nested["runs"][TIP] = [("qualification", "failure", QUEUE_APP)]
    assert not collect_acceptance("https://github.com/acme/repo/pull/7", None)["ok"]
    nested["runs"][TIP] = [("qualification", "success", QUEUE_APP)]
    nested["listed_pulls"][0]["user"] = {"login": "mallory"}
    assert not collect_acceptance("https://github.com/acme/repo/pull/7", None)["ok"]


@pytest.mark.platforms("posix")
def test_later_scheduled_run_on_the_batch_tip_does_not_mask_the_batch_run(nested):
    """The tip becomes main's head, so a newer scheduled run of the same workflow lands on it.
    Only the batch's own pull_request run is evidence, whichever run is newest."""
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    later = "https://github.com/acme/repo/actions/runs/888/job/2"
    nested["run_meta"]["888"] = {"head_sha": TIP, "head_branch": "main", "event": "schedule",
                                 "conclusion": "success"}
    own = nested["urls"][TIP]
    nested["runs"][TIP] = [("qualification", "success", QUEUE_APP, own), ("qualification", "success", QUEUE_APP, later)]
    receipt = collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert receipt["ok"], receipt
    assert {c["url"] for c in receipt["landed"]["checks"]} == {own}
    nested["runs"][TIP] = [("qualification", "failure", QUEUE_APP, own), ("qualification", "success", QUEUE_APP, later)]
    assert not collect_acceptance("https://github.com/acme/repo/pull/7", None)["ok"]


@pytest.mark.platforms("posix")
def test_newer_failed_batch_run_is_not_masked_by_an_older_green_run(nested):
    """Both runs are the batch's own pull_request runs on the tip. The newest one wins, so a newer
    failed or unfinished workflow run must block even though an older one succeeded."""
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    older = "https://github.com/acme/repo/actions/runs/700/job/1"
    newer = "https://github.com/acme/repo/actions/runs/800/job/1"
    nested["run_meta"]["700"] = {"head_sha": TIP, "head_branch": BATCH_REF, "event": "pull_request",
                                 "conclusion": "success"}
    nested["run_meta"]["800"] = {"head_sha": TIP, "head_branch": BATCH_REF, "event": "pull_request",
                                 "conclusion": "failure"}
    nested["runs"][TIP] = [("qualification", "success", QUEUE_APP, older),
                           ("qualification", "success", QUEUE_APP, newer)]
    assert not collect_acceptance("https://github.com/acme/repo/pull/7", None)["ok"]
    nested["runs"][TIP] = [("qualification", "success", QUEUE_APP, older),
                           ("qualification", "failure", QUEUE_APP, newer)]
    assert not collect_acceptance("https://github.com/acme/repo/pull/7", None)["ok"]
    nested["runs"][TIP] = [("qualification", "success", QUEUE_APP, older),
                           ("qualification", None, QUEUE_APP, newer)]
    assert not collect_acceptance("https://github.com/acme/repo/pull/7", None)["ok"]


@pytest.mark.platforms("posix")
def test_batch_beyond_the_first_pages_of_the_listing_is_found(nested):
    """A batch buried under hundreds of newer PRs is still found: the scan is bounded by the
    PR number, not by a recency window."""
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    batch = nested["commit_pulls"]
    filler = [{"number": 5000 - i, "user": {"login": "dev"}, "head": {"ref": f"f/{i}"}} for i in range(450)]
    nested["listed_pulls"] = filler + batch + [{"number": 3, "user": {"login": "dev"}, "head": {"ref": "old"}}]
    nested["commit_pulls"] = [{"number": 7, "user": {"login": "dev"}, "head": {"ref": "feature/x"}}]
    receipt = collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert receipt["ok"], receipt
    assert receipt["landed"]["batch_sha"] == TIP


@pytest.mark.platforms("posix")
def test_listing_that_never_reaches_the_pr_is_not_treated_as_no_batch(nested, monkeypatch):
    from hermes_cli import kanban_pr_acceptance as m

    monkeypatch.setattr(m, "_BATCH_SCAN_PAGES", 2)
    nested["listed_pulls"] = [{"number": 5000 - i, "user": {"login": "dev"}, "head": {"ref": f"f/{i}"}}
                              for i in range(450)] + nested["commit_pulls"]
    nested["commit_pulls"] = []
    receipt = m.collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert not receipt["ok"] and receipt["classification"] != "missing", receipt


NESTED_FAIL_CLOSED = {
    "batch tip qualification failed": lambda s: s["runs"].update({TIP: [("qualification", "failure", QUEUE_APP)]}),
    "batch tip qualification pending": lambda s: s["runs"].update({TIP: [("qualification", None, QUEUE_APP)]}),
    "batch tip check from another app": lambda s: s["runs"].update({TIP: [("qualification", "success", 999)]}),
    "batch tip has no qualification": lambda s: s["runs"].update({TIP: []}),
    "no queue batch holds the landed commit": lambda s: s.update(commit_pulls=[]),
    "batch opened by someone else": lambda s: s["commit_pulls"][0].update(user={"login": "mallory"}),
    "batch branch is not a queue branch": lambda s: s["commit_pulls"][0]["head"].update(ref="feature/x"),
    "batch from a fork": lambda s: s["commit_pulls"][0]["head"].update(repo={"full_name": "fork/repo"}),
    "batch never merged": _drop("merged_at"),
    "batch merged as a different commit": _drop("merge_commit_sha", "6" * 40),
    "batch targets another base": lambda s: s["commit_pulls"][0].update(base={"ref": "dev"}),
    "batch does not record this PR": _drop("body", "pull_requests:\n  - number: 8\n"),
    "batch tip is not a descendant of the landed commit": lambda s: s["compare"].pop((LANDED, TIP)),
    "batch tip is not on the protected base": lambda s: s["compare"].pop((TIP, "main")),
    "two batches claim the landed commit": lambda s: s["commit_pulls"].append(dict(s["commit_pulls"][0], number=10)),
    "checks come from a non-batch workflow run": lambda s: s["run_meta"][RUN].update(event="push"),
    "workflow run belongs to another sha": lambda s: s["run_meta"][RUN].update(head_sha="6" * 40),
    "workflow run is on another branch": lambda s: s["run_meta"][RUN].update(head_branch="main"),
    "workflow run did not succeed": lambda s: s["run_meta"][RUN].update(conclusion="failure"),
    "check url is not an actions job of this repo": lambda s: s["urls"].update({TIP: "https://example.com/x"}),
    "landed commit failed its own checks": lambda s: s["runs"].update({LANDED: [("qualification", "failure", QUEUE_APP)]}),
}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("fault", list(NESTED_FAIL_CLOSED))
def test_nested_merge_proof_fails_closed(nested, fault):
    from hermes_cli.kanban_pr_acceptance import collect_acceptance

    NESTED_FAIL_CLOSED[fault](nested)
    receipt = collect_acceptance("https://github.com/acme/repo/pull/7", None)
    assert not receipt["ok"] and receipt["classification"] != "success"
