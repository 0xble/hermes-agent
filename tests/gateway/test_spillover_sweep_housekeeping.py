"""The live gateway housekeeping tick sweeps spillover archives on the session retention window.

The tick used to call a private copy of the media-cache chore that passed the 24h media age to
the spillover sweep. Every hourly tick then found thousands of "expired" archives and ran the
reference scan over every message row in state.db, holding a read snapshot for minutes and
pinning WAL checkpoints. The shared ``housekeeping_media_caches`` passes ``None`` (retention
window), so the scan only runs once an archive's mtime is older than ``sessions.retention_days``.
An archive that old but still referenced by an open session is kept, and can trigger the scan
again on later ticks.
"""

import threading

import gateway.run as gateway_run


class _TickBudgetStopEvent(threading.Event):
    """Run *ticks* housekeeping ticks without sleeping, then stop."""

    def __init__(self, ticks):
        super().__init__()
        self.remaining = ticks

    def wait(self, timeout=None):
        self.remaining -= 1
        if self.remaining <= 0:
            self.set()
        return self.is_set()


def test_gateway_tick_sweeps_spillover_on_the_retention_window(monkeypatch):
    import tools.tool_result_storage as trs

    ages = []
    monkeypatch.setattr(trs, "cleanup_spillover_cache", lambda max_age_hours=None: ages.append(max_age_hours) or 0)
    # Only the media-cache chore and its spillover step run. Every other chore and cache cleaner
    # is a no-op: some (Bot DM) delete aged files under the shared system temp directory.
    allowed = {"Media cache cleanup", "Spillover cache cleanup"}
    monkeypatch.setattr(gateway_run, "_housekeeping_chore",
                        lambda label, fn, *a, **k: fn(*a, **k) if label in allowed else None)

    gateway_run._start_gateway_housekeeping(_TickBudgetStopEvent(60), interval=0)

    assert ages == [None]
