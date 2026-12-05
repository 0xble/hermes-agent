"""A nightly auto-prune pass the deletion window cuts off keeps its progress and resumes."""

import time

import pytest

import hermes_cli.maintenance_window
from persistence_assembly import open_persistence, open_store_admin, profile_scope
from session_retention import run_auto_prune_and_vacuum
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def db(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        yield store


def _run(store, **kwargs):
    home = raw_holder(store).db_path.parent
    return run_auto_prune_and_vacuum(store, open_store_admin(profile_scope(home=home), read_only=False),
                                    store_home=home, media_root=str(home / "media"), **kwargs)


def _stale_ended_session(db, session_id: str) -> None:
    stale = time.time() - 60 * 86400
    seed_session(db, session_id, "cli", end_reason="cli_close")
    raw_holder(db)._execute_write(lambda conn: conn.execute(
        "UPDATE sessions SET started_at = ?, ended_at = ?, last_activity_at = ? WHERE id = ?",
        (stale, stale, stale, session_id),
    ))


def test_pass_cut_off_by_window_records_partial_progress_and_next_window_finishes(db, monkeypatch):
    window = {"open": True}
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: window["open"])
    _stale_ended_session(db, "old-1")
    real_prune = db.maintenance.prune_sessions

    def prune_until_window_closes(*args, **kwargs):
        pruned = real_prune(*args, **kwargs)
        window["open"] = False  # the window closes while the pass is still running
        return pruned

    monkeypatch.setattr(db.maintenance, "prune_sessions", prune_until_window_closes)

    first = _run(db, retention_days=30, min_interval_hours=24, vacuum=False)

    assert first["deadline_reached"] is True
    assert first["pruned"] == 1
    assert session_row(db, "old-1") is None  # committed work survives the cut-off
    assert db.state_meta.get("last_auto_prune_partial") is not None
    assert db.state_meta.get("last_auto_prune") is None  # throttle unspent: the next window resumes

    monkeypatch.setattr(db.maintenance, "prune_sessions", real_prune)
    window["open"] = True
    _stale_ended_session(db, "old-2")

    second = _run(db, retention_days=30, min_interval_hours=24, vacuum=False)

    assert second["skipped"] is False
    assert second["pruned"] == 1
    assert "deadline_reached" not in second
    assert db.state_meta.get("last_auto_prune") is not None

    third = _run(db, retention_days=30, min_interval_hours=24, vacuum=False)

    assert third["skipped"] is True  # a completed pass spends the 24 h throttle


def test_pass_stopped_by_gateway_shutdown_is_partial_and_resumes(db, monkeypatch):
    import threading

    from hermes_state_prune_budget import prune_cancel

    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    _stale_ended_session(db, "old-1")
    stop = threading.Event()
    stop.set()  # the gateway is stopping before the pass deletes anything

    with prune_cancel(stop):
        result = _run(db, retention_days=30, min_interval_hours=24, vacuum=False)

    assert result["deadline_reached"] is True
    assert result["pruned"] == 0
    assert session_row(db, "old-1") is not None
    assert db.state_meta.get("last_auto_prune") is None  # the next window resumes it
    assert db.state_meta.get("last_auto_prune_partial") is not None


def test_shutdown_during_the_sweep_does_not_spend_the_throttle(db, monkeypatch):
    import threading

    from hermes_state_prune_budget import prune_cancel

    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    stop = threading.Event()
    real_sweep = db.maintenance.sweep_orphaned_sessions

    def sweep_then_shutdown(*args, **kwargs):
        closed = real_sweep(*args, **kwargs)
        stop.set()
        return closed

    monkeypatch.setattr(db.maintenance, "sweep_orphaned_sessions", sweep_then_shutdown)

    with prune_cancel(stop):
        result = _run(db, retention_days=30, min_interval_hours=24, vacuum=True)

    assert result["deadline_reached"] is True
    assert result["vacuumed"] is False
    assert db.state_meta.get("last_auto_prune") is None
    assert db.state_meta.get("last_auto_prune_partial") is not None


def test_shutdown_during_a_running_statement_surfaces_as_budget_expiry(tmp_path):
    """The progress handler aborts the statement; prune_sql reports it as the resumable expiry."""
    import sqlite3
    import threading

    from hermes_state_prune_budget import PruneBudget, PruneBudgetExpired, prune_budget, prune_cancel, prune_sql

    conn = sqlite3.connect(tmp_path / "x.db")
    stop = threading.Event()
    endless = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c"
    with prune_cancel(stop), prune_budget(PruneBudget()):
        threading.Timer(0.1, stop.set).start()
        with pytest.raises(PruneBudgetExpired), prune_sql(conn):
            conn.execute(endless).fetchone()
