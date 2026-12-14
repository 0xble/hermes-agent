"""Restart-safe cron worker terminal-state contract (#7709)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def execution_ledger(tmp_path, monkeypatch):
    from cron import executions

    monkeypatch.setattr(executions, "EXECUTIONS_FILE", tmp_path / "executions.db")
    return executions


def _adopted_worker_payload(tmp_path, execution_ledger, monkeypatch):
    from cron import scheduler

    record = execution_ledger.create_execution("job-7709", source="builtin")
    assert execution_ledger.mark_execution_handoff_pending(record["id"]) is not None
    payload = tmp_path / "payload.json"
    payload.write_text(json.dumps({
        "job": {"id": "job-7709", "execution_id": record["id"]},
        "profile_home": str(tmp_path / "profile"),
    }), encoding="utf-8")
    monkeypatch.setattr(
        "cron.scheduler_detached_worker.arm_hard_wall_timeout",
        lambda *a, **k: SimpleNamespace(deadline=0.0, set=lambda: None))
    return scheduler, record["id"], payload, tmp_path / "ready"


@pytest.mark.parametrize("returned", [True, False])
def test_worker_that_returns_without_a_terminal_row_fails_loudly(
    tmp_path, execution_ledger, monkeypatch, returned
):
    """#7709: an adopted worker whose body returned without writing a terminal state exited 0 and
    left the attempt ``running`` for the gateway to file as ``unknown``. The worker must record
    the failure itself and report it through a non-zero exit."""
    scheduler, execution_id, payload, ack = _adopted_worker_payload(
        tmp_path, execution_ledger, monkeypatch)
    monkeypatch.setattr(scheduler, "run_one_job", lambda *_a, **_k: returned)

    assert scheduler._run_external_worker_payload(payload, ack) is False

    row = execution_ledger.get_execution(execution_id)
    assert row["status"] == "failed"
    assert "without recording a terminal state" in row["error"]


def test_worker_that_exits_zero_without_a_terminal_row_exits_non_zero(
    tmp_path, execution_ledger, monkeypatch
):
    scheduler, execution_id, payload, ack = _adopted_worker_payload(
        tmp_path, execution_ledger, monkeypatch)

    def quiet_exit(*_a, **_k):
        raise SystemExit(0)

    monkeypatch.setattr(scheduler, "run_one_job", quiet_exit)

    with pytest.raises(SystemExit) as exited:
        scheduler._run_external_worker_payload(payload, ack)

    assert exited.value.code == 1
    row = execution_ledger.get_execution(execution_id)
    assert row["status"] == "failed"
    assert "exit(0)" in row["error"]


@pytest.mark.parametrize("record", [None, {"status": "unexpected"}])
def test_worker_cannot_confirm_terminal_state(tmp_path, execution_ledger, monkeypatch, record):
    scheduler, _, payload, ack = _adopted_worker_payload(tmp_path, execution_ledger, monkeypatch)
    monkeypatch.setattr(scheduler, "run_one_job", lambda *a, **k: True)
    monkeypatch.setattr(scheduler, "get_execution", lambda _id: record)

    assert scheduler._run_external_worker_payload(payload, ack) is False


@pytest.mark.parametrize(("code", "expected"), [(None, 1), (0, 1), (7, 7)])
def test_setup_exit_before_adoption_is_not_success(
    tmp_path, execution_ledger, monkeypatch, code, expected
):
    scheduler, execution_id, payload, ack = _adopted_worker_payload(
        tmp_path, execution_ledger, monkeypatch)

    def exit_setup(_home):
        raise SystemExit(code)

    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", exit_setup)
    monkeypatch.setattr("hermes_logging.setup_logging", lambda **kw: None)
    monkeypatch.setattr(scheduler, "finish_worker_boot", lambda: None)
    monkeypatch.setattr(sys, "argv", ["cron.scheduler", "--external-worker-file", str(payload),
                                      "--ack-file", str(ack)])
    with pytest.raises(SystemExit) as exited:
        scheduler._main()
    assert exited.value.code == expected
    assert not ack.exists()
    assert execution_ledger.get_execution(execution_id)["status"] == "claimed"


def test_worker_that_finished_its_row_is_not_rewritten(
    tmp_path, execution_ledger, monkeypatch
):
    scheduler, execution_id, payload, ack = _adopted_worker_payload(
        tmp_path, execution_ledger, monkeypatch)

    def finish(*_a, **_k):
        assert execution_ledger.finish_execution(execution_id, success=True) is not None
        return True

    monkeypatch.setattr(scheduler, "run_one_job", finish)

    assert scheduler._run_external_worker_payload(payload, ack) is True
    assert execution_ledger.get_execution(execution_id)["status"] == "completed"


def test_module_entrypoint_runs_the_canonical_scheduler_module(tmp_path):
    """``-m cron.scheduler`` re-executes the file as ``__main__`` after ``cron/__init__`` imported it,
    giving the worker a second copy of every lock and registry. The entrypoint must hand over to
    the canonical module."""
    from cron import worker_bootstrap

    repo_root = Path(worker_bootstrap.__file__).resolve().parent.parent
    probe = (
        "import runpy, sys, cron.scheduler as canonical\n"
        "canonical._main = lambda: print('canonical:' + __import__('sys').modules['cron.scheduler'].__name__) or 0\n"
        "try:\n"
        "    runpy.run_module('cron.scheduler', run_name='__main__')\n"
        "except SystemExit as e:\n"
        "    print('exit', e.code)\n"
    )
    child = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", probe], cwd=repo_root,
        env=dict(os.environ, PYTHONPATH=str(repo_root)), capture_output=True, text=True,
        timeout=120, check=False)
    assert "canonical:cron.scheduler" in child.stdout and "exit 0" in child.stdout, child.stderr
