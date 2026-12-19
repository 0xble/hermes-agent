"""Reviewed cron delivery is retired: a stored job that still carries ``review`` is an ordinary job."""
import json

import pytest


@pytest.fixture
def cron_env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "cron" / "output").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    import cron.jobs as jobs_mod
    monkeypatch.setattr(jobs_mod, "HERMES_DIR", home)
    monkeypatch.setattr(jobs_mod, "CRON_DIR", home / "cron")
    monkeypatch.setattr(jobs_mod, "JOBS_FILE", home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs_mod, "OUTPUT_DIR", home / "cron" / "output")
    return home


@pytest.mark.parametrize("legacy_review", [None, {"subject": "weekly brief", "contract": "stripe-brief"}])
def test_a_job_with_a_leftover_review_field_loads_updates_and_formats_as_ordinary(cron_env, legacy_review):
    from cron import jobs
    from cron.job_args import _format_job

    created = jobs.create_job(prompt="Summarize the week", schedule="every 1h", name="brief")
    jobs_file = cron_env / "cron" / "jobs.json"
    document = json.loads(jobs_file.read_text(encoding="utf-8"))
    stored = document["jobs"] if isinstance(document, dict) else document
    for job in stored:
        if job["id"] == created["id"]:
            job["review"] = legacy_review
    jobs_file.write_text(json.dumps(document), encoding="utf-8")

    loaded = jobs.get_job(created["id"])
    assert loaded is not None and loaded["prompt"] == "Summarize the week"
    updated = jobs.update_job(created["id"], {"name": "brief renamed"})
    assert updated is not None and updated["name"] == "brief renamed"
    assert "review" not in _format_job(updated)


def test_leftover_review_keeps_local_delivery_local(cron_env, monkeypatch):
    from cron import scheduler_delivery

    job = {"id": "old-brief", "deliver": "local", "review": {"subject": "weekly"}}
    recorded = []
    monkeypatch.setattr(scheduler_delivery, "_record_delivery_verification",
                        lambda item, targets: recorded.append((item["id"], targets)))
    assert scheduler_delivery._deliver_result(job, "saved locally") is None
    assert recorded == [("old-brief", [])]
    assert job["_delivery_reached_none"] is False
