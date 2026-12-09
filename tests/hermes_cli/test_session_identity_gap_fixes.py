"""Regression tests for review findings on the session-identity PR (#1751)."""

import sqlite3
from unittest import mock

from hermes_cli import config as hermes_config
from hermes_cli import kanban_db
from hermes_cli.kanban_db_graph import persisted_session_id
from tools.environments.local import strip_session_context_env


def test_persisted_session_id_never_raises_on_unexpected_error(monkeypatch):
    """An unexpected failure opening state.db must not abort kanban create."""
    import persistence_assembly

    def boom(*args, **kwargs):
        raise ValueError("unexpected state.db failure")

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", boom)
    assert persisted_session_id("sess-1") is None


def test_persisted_session_id_never_raises_on_unexpected_read_error(monkeypatch):
    import persistence_assembly

    fake = mock.MagicMock()
    fake.__enter__.return_value = fake
    fake.sessions.get.side_effect = OSError("disk went away")
    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", lambda *a, **k: fake)
    assert persisted_session_id("sess-1") is None


def test_cron_job_id_is_scrubbed_from_sessionless_child_env():
    env = {"HERMES_CRON_JOB_ID": "job-123", "PATH": "/usr/bin"}
    strip_session_context_env(env)
    assert "HERMES_CRON_JOB_ID" not in env
    assert env["PATH"] == "/usr/bin"


def test_cron_job_id_is_rejected_by_env_write_denylist():
    import pytest

    with pytest.raises(ValueError):
        hermes_config.validate_env_var_name_for_write("HERMES_CRON_JOB_ID")


def test_run_from_row_tolerates_missing_newer_columns():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE runs (id INTEGER, task_id TEXT, profile TEXT, step_key TEXT, "
        "status TEXT, started_at INTEGER)"
    )
    conn.execute(
        "INSERT INTO runs VALUES (7, 't_1', 'default', NULL, 'running', 1700000000)"
    )
    row = conn.execute("SELECT * FROM runs").fetchone()
    run = kanban_db.Run.from_row(row)
    assert run.id == 7
    assert run.task_id == "t_1"
    assert run.worker_session_id is None
    assert run.metadata is None
