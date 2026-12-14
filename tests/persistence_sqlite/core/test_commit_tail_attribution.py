"""Commit envelopes distinguish thread CPU and keep the caller's operation identity."""

import os
import threading

import pytest

from persistence.sqlite import _holder
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.fixtures.storage_holder import raw_holder
from tests.persistence_sqlite.core.test_transcript_write_diagnostics import _Clock, _Connection, _warnings
from tests.persistence_sqlite.core.test_worker_receipt_group_commit import _activity, _last_activity, _receipt, _worker


@pytest.mark.parametrize("delay", [0.0, 12.0])
def test_receipt_commit_attribution_outside_writer(tmp_path, monkeypatch, caplog, delay):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        db = raw_holder(store)
        scope = _worker(db, begin_runtime_epoch(db, instance_id="boot"), "s")
        clock = _Clock()
        conn = _Connection(db._conn, clock, commit=delay)
        original_commit = conn.commit

        def commit():
            original_commit()
            clock.cpu += 0.25

        monkeypatch.setattr(conn, "commit", commit)
        monkeypatch.setattr(db, "_conn", conn)
        monkeypatch.setattr(_holder, "time", clock)
        warning_locks = []
        original_warning = _holder.logger.warning

        def emit_warning(message, *args, **kwargs):
            if message.startswith("state.db write transaction"):
                warning_locks.append(db._lock.locked())
            return original_warning(message, *args, **kwargs)

        monkeypatch.setattr(_holder.logger, "warning", emit_warning)
        with caplog.at_level("WARNING", logger="hermes_state"):
            payload = dict(_activity(1000), description="secret payload")
            assert _receipt(db, scope, 1, payload)() == {"value": None}
        assert _last_activity(db, "s") == 1000
        assert conn.commits == 1
        if not delay:
            assert _warnings(caplog) == []
            return
        warning, = _warnings(caplog)
        assert warning_locks == [False]
        wal = tmp_path / "state.db-wal"
        for field in ("commit_s=12.000", "commit_cpu_s=0.250", f"native_tid={threading.get_native_id()}",
                      f"pid={os.getpid()}", "operation=session.activity", "outcome=committed",
                      f"wal_bytes={wal.stat().st_size if wal.exists() else 0}"):
            assert field in warning
        assert "secret payload" not in warning
