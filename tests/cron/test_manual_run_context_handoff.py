"""Per-run context from ``cronjob(action='run', prompt=...)`` reaches the restart-safe worker.

``run_one_job`` hands a supervised fire to ``_launch_external_cron_worker`` before it resolves
``extra_prompt``, and the worker re-enters ``run_one_job`` from the handoff payload. The explicit
context therefore has to ride that payload: dropping it ran the manual fire without the context
the caller asked for, while the in-process path kept it.

The fire crosses the real handoff file, adoption ledger and worker re-entry under a temp
``HERMES_HOME``; only the process spawn (run inline) and the job body (captured) are stubbed.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest


@contextlib.contextmanager
def _profile(home):
    """Bind another profile the way the ticker does: home override plus its cron store."""
    from cron.jobs import use_cron_store
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(home)
    try:
        with use_cron_store(home):
            yield
    finally:
        reset_hermes_home_override(token)


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    first, second = tmp_path / "profile-a", tmp_path / "profile-b"
    first.mkdir()
    second.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(first))
    return first, second


def _supervise_inline(monkeypatch, scheduler, payloads):
    """Dispatch as a supervised gateway and run the spawned worker in this process."""
    from gateway.systemd_scope import GatewayChildDispatch

    class WorkerProcess:
        pid = 0

        def __init__(self, command):
            arg = command.index
            payload = Path(command[arg("--external-worker-file") + 1])
            payloads.append(payload)
            ok = scheduler._run_external_worker_payload(payload, Path(command[arg("--ack-file") + 1]))
            self.returncode = 0 if ok else 1

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(
        "gateway.systemd_scope.restart_safe_gateway_child_argv",
        lambda command, **_kw: GatewayChildDispatch("detached", list(command)))
    real_popen = scheduler.subprocess.Popen

    def popen(command, *args, **kwargs):
        if isinstance(command, list) and "--external-worker-file" in command:
            return WorkerProcess(command)
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(scheduler.subprocess, "Popen", popen)


def _capture_body(monkeypatch, scheduler, seen):
    from cron.executions import finish_execution

    def body(job, *, extra_prompt=None, **_kwargs):
        seen.append((Path(scheduler._get_hermes_home()).resolve(), job["id"], extra_prompt))
        finish_execution(str(job["execution_id"]), success=True, output="ok")
        return True

    monkeypatch.setattr(scheduler, "_run_one_job_body", body)


def _fire(job_id, **kwargs):
    from cron import scheduler
    from cron.jobs import claim_job_for_fire

    claimed = claim_job_for_fire(job_id, return_job=True, manual=True)
    assert isinstance(claimed, dict)
    return scheduler.run_one_job(claimed, adapters=None, loop=None, **kwargs)


def test_explicit_context_reaches_the_worker_once_and_never_persists(profiles, monkeypatch):
    from cron import scheduler
    from cron.jobs import create_job, get_job

    first, second = profiles
    payloads, seen = [], []
    _supervise_inline(monkeypatch, scheduler, payloads)
    _capture_body(monkeypatch, scheduler, seen)
    job = create_job(prompt="base", schedule="every 1h", name="handoff-context")
    with _profile(second):
        other = create_job(prompt="base", schedule="every 1h", name="handoff-context")

    assert _fire(job["id"], extra_prompt="synthetic run context") is True
    assert _fire(job["id"]) is True
    with _profile(second):
        assert _fire(other["id"]) is True

    assert seen == [
        (first.resolve(), job["id"], "synthetic run context"),
        (first.resolve(), job["id"], None),
        (second.resolve(), other["id"], None),
    ]
    assert len(payloads) == 3 and not any(p.exists() for p in payloads)
    stored = get_job(job["id"])
    assert stored is not None and stored["prompt"] == "base"
    assert "synthetic run context" not in repr(stored)
    with _profile(second):
        assert "synthetic run context" not in repr(get_job(other["id"]))


def test_stamped_manual_context_still_reaches_the_worker(profiles, monkeypatch):
    from cron import scheduler
    from cron.jobs import create_job, get_job, trigger_job

    payloads, seen = [], []
    _supervise_inline(monkeypatch, scheduler, payloads)
    _capture_body(monkeypatch, scheduler, seen)
    job = create_job(prompt="base", schedule="every 1h", name="stamped-context")
    trigger_job(job["id"], extra_prompt="stamped context")

    assert _fire(job["id"]) is True

    assert [prompt for *_, prompt in seen] == ["stamped context"]
    stamped = get_job(job["id"])
    assert stamped is not None and stamped.get("manual_run_prompt") is None


def test_in_process_fire_keeps_explicit_context(profiles, monkeypatch):
    from cron import scheduler
    from cron.jobs import create_job

    seen = []
    monkeypatch.setattr(scheduler, "_launch_external_cron_worker", lambda _job, **_kw: False)
    _capture_body(monkeypatch, scheduler, seen)
    job = create_job(prompt="base", schedule="every 1h", name="in-process-context")

    assert _fire(job["id"], extra_prompt="in-process context") is True

    assert [prompt for *_, prompt in seen] == ["in-process context"]
