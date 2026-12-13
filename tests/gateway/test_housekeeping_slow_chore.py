"""A housekeeping chore that holds the delivery tick is named in the log.

On 2026-12-12 the hourly spillover reference scan held the tick that drains queued cron results,
so a finished one-shot's send sat in cron/deliveries.db from 3:52 PM to 4:04 PM PT with no log
line saying why.
"""
import logging
import threading

import gateway.run as gateway_run


def _slow_chore_log(monkeypatch, caplog, thread_name):
    clock = iter([0.0, gateway_run._SLOW_CHORE_WARN_SECONDS + 1])
    monkeypatch.setattr(gateway_run.time, "monotonic", lambda: next(clock))
    caplog.set_level(logging.INFO, logger=gateway_run.logger.name)
    worker = threading.Thread(target=gateway_run._housekeeping_chore, args=("Slow thing", lambda: None),
                              name=thread_name)
    worker.start()
    worker.join()
    return [r for r in caplog.records if "Slow thing" in r.getMessage()]


def test_a_chore_that_holds_the_tick_is_logged(monkeypatch, caplog):
    [record] = _slow_chore_log(monkeypatch, caplog, gateway_run._HOUSEKEEPING_THREAD_NAME)
    assert record.levelno == logging.WARNING and "queued deliveries waited" in record.getMessage()


def test_a_slow_background_chore_does_not_claim_it_held_deliveries(monkeypatch, caplog):
    [record] = _slow_chore_log(monkeypatch, caplog, "housekeeping: Spillover cache cleanup")
    assert record.levelno == logging.INFO and "deliveries" not in record.getMessage()


def test_a_fast_chore_logs_nothing(caplog):
    caplog.set_level(logging.INFO, logger=gateway_run.logger.name)
    gateway_run._housekeeping_chore("Quick thing", lambda: None)
    assert not [r for r in caplog.records if "Quick thing" in r.getMessage()]
