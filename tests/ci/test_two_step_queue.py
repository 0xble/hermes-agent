"""The two-step queue contract: quick on PR push, full qualification on the Mergify batch."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

# Use upstream's expression evaluator unchanged to exercise the fork's gate.yml.
from tests.ci._gha_expr import render

yaml = pytest.importorskip("hermes_yaml")

ROOT = Path(__file__).resolve().parents[2]
GATE = yaml.safe_load((ROOT / ".github/workflows/gate.yml").read_text(encoding="utf-8"))
MERGIFY = yaml.safe_load((ROOT / ".mergify.yml").read_text(encoding="utf-8"))
JOBS = GATE["jobs"]


def test_queue_checks_two_dynamic_batches_of_up_to_five_and_qualifies_each_batch():
    rule, = MERGIFY["queue_rules"]
    assert rule["batch_size"] == {"min": 1, "max": 5}
    # Without scopes, Mergify processes batches in order.
    assert "scopes" not in MERGIFY
    assert MERGIFY["merge_queue"] == {"max_parallel_checks": 2}
    assert rule["merge_method"] == "fast-forward"
    assert rule["merge_conditions"] == ["check-success = qualification"]
    assert rule["max_checks_retries"] == 0


def test_ready_pr_reuses_the_checks_for_its_commit():
    assert GATE[True]["pull_request"]["types"] == ["opened", "synchronize", "reopened"]
    ready = MERGIFY["queue_rules"][0]["queue_conditions"]
    assert set(ready) == {
        "base = main", "-draft", "head-repo-full-name = 0xble/hermes-agent",
        "-label ~= (?i)^(hold|do-not-merge)(/|$)", "check-success = @github-actions/pr-checks",
    }
    automatic = MERGIFY["merge_protections_settings"]["auto_merge_conditions"]
    assert {"and": ready} in automatic
    assert "number > 2103" in automatic
    assert {"or": ["author = 0xble", "author = brianle-ci[bot]"]} in automatic


@pytest.mark.skipif(os.name == "nt", reason="The hosted route uses bash")
@pytest.mark.parametrize("override", [
    {}, {"BASE_REF": "elsewhere"}, {"HEAD_REPO": "external/fork"}, {"DRAFT": "false"},
    {"PR_AUTHOR": "other"}, {"PR_AUTHOR_ID": "1"}, {"HEAD_REF": "sync/new"}, {"HEAD_REF": "mergify/merge-queue/"},
])
def test_only_a_queue_batch_can_qualify(tmp_path, override):
    output = tmp_path / "outputs"
    env = dict(os.environ, GITHUB_REPOSITORY="owner/repo", BASE_REF="main", HEAD_REPO="owner/repo",
               DRAFT="true", PR_AUTHOR="mergify[bot]", PR_AUTHOR_ID="37929162",
               HEAD_REF="mergify/merge-queue/batch", GITHUB_OUTPUT=str(output))
    step, = JOBS["route"]["steps"]
    subprocess.run(["bash", "-c", step["run"]], env={**env, **override}, check=True)
    check = "pr-checks" if override else "qualification"
    assert output.read_text().strip() == f"check={check}"
    context = {"needs": {"route": {"outputs": {"check": check}}}}
    assert render(JOBS["result"]["name"], context) == check
    assert render(JOBS["python-shard"]["if"], context) is (not override)


@pytest.mark.parametrize(("author", "check"), [(37929162, "qualification"), (1, "pr-checks")])
def test_failed_routing_reports_to_the_right_check(author, check):
    context = {"needs": {"route": {"outputs": {}}}, "github": {"event": {"pull_request": {"user": {"id": author}}}}}
    assert render(JOBS["result"]["name"], context) == check


@pytest.mark.skipif(os.name == "nt", reason="The hosted check uses bash")
@pytest.mark.parametrize("check", ["pr-checks", "qualification"])
def test_result_requires_every_lane_including_all_batch_shards(check):
    assert JOBS["python-shard"]["strategy"]["matrix"]["shard"] == list(range(1, 11))
    for name in ("linux", "repository-guards", "prompt-surface"):
        assert "if" not in JOBS[name]
    result = JOBS["result"]
    assert result["if"] == "always()"
    assert set(result["needs"]) == {"route", "repository-guards", "linux", "prompt-surface", "python-shard"}
    script = result["steps"][0]["run"]
    needs = {job: {"result": "success"} for job in result["needs"]}
    if check == "pr-checks":
        needs["python-shard"]["result"] = "skipped"

    def passed(data):
        env = dict(os.environ, CHECK=check, NEEDS_JSON=json.dumps(data))
        return subprocess.run(["bash", "-ec", script], env=env).returncode == 0

    assert passed(needs)
    for name in needs:
        assert not passed({**needs, name: {"result": "failure"}})
    assert not passed({**needs, "python-shard": {"result": "cancelled"}})
    if check == "qualification":
        assert not passed({**needs, "python-shard": {"result": "skipped"}})
        assert not passed({name: value for name, value in needs.items() if name != "python-shard"})
