"""The two-step queue contract: quick on PR push, full qualification on the Mergify batch."""

from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("hermes_yaml")

ROOT = Path(__file__).resolve().parents[2]
GATE = yaml.safe_load((ROOT / ".github/workflows/gate.yml").read_text(encoding="utf-8"))
MERGIFY = yaml.safe_load((ROOT / ".mergify.yml").read_text(encoding="utf-8"))
FULL_LANES = "needs.route.outputs.lane == 'batch' || needs.route.outputs.lane == 'legacy'"


def test_queue_checks_two_dynamic_batches_of_up_to_five_and_qualifies_each_batch():
    rule, = MERGIFY["queue_rules"]
    assert rule["batch_size"] == {"min": 1, "max": 5}
    assert MERGIFY["merge_queue"] == {"mode": "serial", "max_parallel_checks": 2}
    assert rule["merge_method"] == "fast-forward"
    assert rule["merge_conditions"] == ["check-success = qualification"]
    assert "check-success = pr-checks" in rule["queue_conditions"]
    assert "check-success = qualification" not in rule["queue_conditions"]
    assert rule["max_checks_retries"] == 0


def test_only_batch_and_bootstrap_heads_run_every_test_lane():
    jobs = GATE["jobs"]
    assert jobs["python-shard"]["if"].strip("${} ") == FULL_LANES
    assert jobs["python-shard"]["strategy"]["matrix"]["shard"] == list(range(1, 11))
    # The static, Node, guard and prompt-surface lanes run on every head.
    for name in ("linux", "repository-guards", "prompt-surface"):
        assert "if" not in jobs[name]
    assert set(jobs["pr-checks"]["needs"]) == {"route", "repository-guards", "linux", "prompt-surface"}
    # A batch qualifies only after every lane, every Python and e2e shard included, has finished.
    assert set(jobs["qualification"]["needs"]) == {"route", "linux", "python-shard", "prompt-surface", "repository-guards"}
    # Every head that can merge reports it; an ordinary draft leaves it skipped (neutral).
    assert jobs["qualification"]["if"].split() == (
        "${{ always() && (github.event_name != 'pull_request' || !github.event.pull_request.draft || "
        "github.event.pull_request.user.login == 'mergify[bot]') }}"
    ).split()


def test_route_trusts_only_the_queue_bot_draft_and_a_base_without_a_queue():
    steps = GATE["jobs"]["route"]["steps"]
    assert steps[0]["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    script = next(step["run"] for step in steps if step.get("id") == "select")
    assert "mergify[bot]" in script and "37929162" in script
    assert 'git cat-file -e "$BASE_SHA:.mergify.yml"' in script


def test_pull_request_events_cover_ready_for_review():
    assert GATE[True]["pull_request"]["types"] == ["opened", "synchronize", "reopened", "ready_for_review"]
