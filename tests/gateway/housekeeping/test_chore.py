"""A housekeeping chore that holds the delivery tick is named in the log.

On 2026-12-12 the hourly spillover reference scan held the tick that drains queued cron results,
so a finished one-shot's send sat in cron/deliveries.db from 3:52 PM to 4:04 PM PT with no log
line saying why.
"""
import logging
import threading

from gateway.housekeeping import chore


def _slow_chore_log(monkeypatch, caplog, thread_name):
    # The patch is process-wide (logging and threading may read monotonic too), so the clock is
    # a fixed reading that only the chore itself advances: any number of extra reads is harmless.
    now = [0.0]
    monkeypatch.setattr(chore.time, "monotonic", lambda: now[0])
    caplog.set_level(logging.INFO, logger=chore.logger.name)
    worker = threading.Thread(
        target=chore.run_chore,
        args=("Slow thing", lambda: now.__setitem__(0, chore.SLOW_CHORE_WARN_SECONDS + 1)),
        name=thread_name)
    worker.start()
    worker.join()
    return [r for r in caplog.records if "Slow thing" in r.getMessage()]


def test_a_chore_that_holds_the_tick_is_logged(monkeypatch, caplog):
    [record] = _slow_chore_log(monkeypatch, caplog, chore.HOUSEKEEPING_THREAD_NAME)
    assert record.levelno == logging.WARNING and "queued deliveries waited" in record.getMessage()


def test_a_slow_background_chore_does_not_claim_it_held_deliveries(monkeypatch, caplog):
    [record] = _slow_chore_log(monkeypatch, caplog, "housekeeping: Spillover cache cleanup")
    assert record.levelno == logging.INFO and "deliveries" not in record.getMessage()


def test_a_fast_chore_logs_nothing(caplog):
    caplog.set_level(logging.INFO, logger=chore.logger.name)
    chore.run_chore("Quick thing", lambda: None)
    assert not [r for r in caplog.records if "Quick thing" in r.getMessage()]
