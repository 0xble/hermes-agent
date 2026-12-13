"""The live gateway housekeeping tick sweeps spillover archives on the session retention window.

The tick used to call a private copy of the media-cache chore that passed the 24h media age to
the spillover sweep. Every hourly tick then found thousands of "expired" archives and ran the
reference scan over every message row in state.db, holding a read snapshot for minutes and
pinning WAL checkpoints. The dedicated ``housekeeping_spillover_cache`` passes ``None`` (retention
window), so the scan only runs once an archive's mtime is older than ``sessions.retention_days``.
An archive that old but still referenced by an open session is kept, and can trigger the scan
again on later ticks.
"""

import threading

import gateway.run as gateway_run


class _TickBudgetStopEvent(threading.Event):
    """Run *ticks* housekeeping ticks without sleeping, then stop."""

    def __init__(self, ticks, sweep_started):
        super().__init__()
        self.remaining = ticks
        self.sweep_started = sweep_started

    def wait(self, timeout=None):
        self.remaining -= 1
        if self.remaining == 1:
            assert self.sweep_started.wait(5)
        if self.remaining <= 0:
            self.set()
        return self.is_set()


def test_gateway_drains_deliveries_during_retention_sweep(monkeypatch):
    import tools.tool_result_storage as trs
    from agent.provider_media import MEDIA_CACHE_MAX_AGE_HOURS
    from gateway.run_delivery_queue_watch import DRAIN_LABEL
    from gateway import runtime_ownership
    from gateway.platforms import base

    started, drained = threading.Event(), threading.Event()
    results = []
    image_passes = []

    def images(max_age_hours):
        image_passes.append((threading.current_thread(), max_age_hours))
        return 0

    def sweep(max_age_hours):
        started.set()
        results.append((max_age_hours, drained.wait(5)))
        return 0

    def drain(*args):
        if started.is_set():
            drained.set()

    monkeypatch.setattr(runtime_ownership, "process_ownership", runtime_ownership.ProfileOwnership())
    monkeypatch.setattr(trs, "cleanup_spillover_cache", sweep)
    monkeypatch.setattr(base, "cleanup_image_cache", images)
    monkeypatch.setattr(gateway_run, "_drain_restart_safe_cron_deliveries", drain)
    # Keep real cleaners away from shared temp files.
    allowed = {"Media cache cleanup", "Image cache cleanup", "Spillover cache cleanup", DRAIN_LABEL}
    monkeypatch.setattr(gateway_run, "_housekeeping_chore",
                        lambda label, fn, *a, **k: fn(*a, **k) if label in allowed else None)

    gateway_run._start_gateway_housekeeping(_TickBudgetStopEvent(61, started), interval=0, adapters={})

    assert results == [(None, True)]
    assert image_passes == [(threading.current_thread(), MEDIA_CACHE_MAX_AGE_HOURS)]


def test_shutdown_interrupts_active_reference_scan(monkeypatch, tmp_path):
    import os
    import sqlite3

    import tools.tool_result_storage as trs
    from gateway import runtime_ownership
    from gateway.run_housekeeping_disk import housekeeping_spillover_cache
    from gateway.state_db_maintenance import StateDbMaintenancePass
    from hermes_cli import sqlite_safe_read

    stop = threading.Event()
    rows = []
    spill = tmp_path / "cache" / "spillover"
    spill.mkdir(parents=True)
    archive = spill / "expired.txt"
    archive.write_text("keep until the reference check completes")
    os.utime(archive, (0, 0))
    (tmp_path / "state.db").touch()

    def read_row(n):
        rows.append(n)
        stop.set()  # Signal shutdown inside SQLite, after the initial budget check.
        return ""

    def connect(*args, **kwargs):
        conn = sqlite3.connect(":memory:")
        conn.create_function("read_row", 1, read_row)
        conn.execute("""CREATE VIEW messages AS
            WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n < 10000)
            SELECT read_row(n) AS content, NULL AS api_content FROM seq""")
        return conn

    monkeypatch.setattr(runtime_ownership, "process_ownership", runtime_ownership.ProfileOwnership())
    monkeypatch.setattr(sqlite_safe_read, "connect_tracked", connect)
    monkeypatch.setattr(trs, "get_spillover_dir", lambda: spill)
    monkeypatch.setattr(trs, "_spillover_retention_hours", lambda: 24)
    worker = StateDbMaintenancePass("Spillover cache cleanup", housekeeping_spillover_cache, stop)
    worker()
    worker.join(timeout=5)
    assert not worker.thread.is_alive()
    assert 0 < len(rows) < 10000
    assert archive.exists()


def test_stop_after_reference_check_preserves_expired_archive(monkeypatch, tmp_path):
    import os
    import pytest
    import tools.tool_result_storage as trs
    from gateway.run_housekeeping_disk import housekeeping_spillover_cache
    from hermes_state_prune_budget import PruneBudgetExpired, prune_cancel

    stop = threading.Event()
    archive = tmp_path / "old.txt"
    archive.write_text("expired")
    os.utime(archive, (0, 0))

    def unreferenced(_):
        stop.set()
        return set()

    monkeypatch.setattr(trs, "get_spillover_dir", lambda: tmp_path)
    monkeypatch.setattr(trs, "_spillover_retention_hours", lambda: 24)
    monkeypatch.setattr(trs, "referenced_spillover_names", unreferenced)
    with prune_cancel(stop), pytest.raises(PruneBudgetExpired):
        housekeeping_spillover_cache()
    assert archive.exists()
