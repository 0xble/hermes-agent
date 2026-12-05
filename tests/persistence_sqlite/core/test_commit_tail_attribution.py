"""A slow commit's warning separates wall time from thread CPU and names the writer."""

import logging
import os
import sqlite3
import threading
import types
from typing import Any, cast

from hermes_state_transactions import settle_write_transaction
from hermes_state_write_stalls import current_observation
from persistence.sqlite._holder import _DIRECT_WARNINGS


class _Clock:
    def __init__(self):
        self.wall = 0.0
        self.cpu = 0.0

    def monotonic(self):
        return self.wall

    def thread_time(self):
        return self.cpu


class _SlowCommit:
    """A real connection whose commit advances the deterministic clocks."""

    def __init__(self, conn, clock):
        self.conn = conn
        self.clock = clock

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def commit(self):
        self.clock.wall += 12.0
        self.clock.cpu += 0.25
        return self.conn.commit()


def _settle(tmp_path, caplog, *, warn_s):
    conn = sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("BEGIN IMMEDIATE")
    clock = _Clock()

    def append(c):
        c.execute("INSERT INTO t VALUES ('secret payload')")

    token = current_observation.set(_DIRECT_WARNINGS)
    try:
        with caplog.at_level(logging.WARNING, logger="hermes_state"):
            settle_write_transaction(
                cast(Any, _SlowCommit(conn, clock)), append, clock=cast(Any, types.SimpleNamespace(
                    monotonic=clock.monotonic, thread_time=clock.thread_time)),
                logger=logging.getLogger("hermes_state"), warn_s=warn_s, acquire_s=0.0,
                session_id="s", input_rows=1)
    finally:
        current_observation.reset(token)
    rows = conn.execute("SELECT v FROM t").fetchall()
    conn.close()
    return [r.getMessage() for r in caplog.records
            if r.getMessage().startswith("state.db write transaction held the write lock")], rows


def test_slow_commit_reports_cpu_tid_and_operation_without_payload(tmp_path, caplog):
    warnings, rows = _settle(tmp_path, caplog, warn_s=1.0)
    warning, = warnings
    for field in ("commit_s=12.000", "commit_cpu_s=0.250", f"native_tid={threading.get_native_id()}",
                  f"pid={os.getpid()}", "operation=", "outcome=committed"):
        assert field in warning
    assert "secret payload" not in warning
    assert rows == [("secret payload",)]


def test_fast_commit_stays_quiet(tmp_path, caplog):
    warnings, rows = _settle(tmp_path, caplog, warn_s=60.0)
    assert warnings == []
    assert rows == [("secret payload",)]
