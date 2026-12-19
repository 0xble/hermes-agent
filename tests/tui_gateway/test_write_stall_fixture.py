"""The opt-in TUI fixture suppresses only native helper startup, not writes."""

import sqlite3
import threading

import hermes_state_write_stalls as stalls
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def test_without_sampler_preserves_state_writes(
    tmp_path, monkeypatch, without_write_stall_sampler,
):
    def unexpected_thread(*args, **kwargs):
        raise AssertionError("a gateway thread double must not launch the sampler")

    # The store's modules subclass ``threading.Thread`` at import, so the store opens before the double.
    handle = open_persistence(profile_scope(home=tmp_path))
    db = raw_holder(handle)
    monkeypatch.setattr(threading, "Thread", unexpected_thread)
    watcher = stalls.WriteStallWatchdog()
    monkeypatch.setattr(stalls, "_watchdog", watcher)
    watcher.start()
    assert watcher._thread is None

    with handle:
        db._execute_write(lambda conn: conn.execute("CREATE TABLE proof (value TEXT)"))
        db._execute_write(lambda conn: conn.execute("INSERT INTO proof VALUES ('committed')"))
        with sqlite3.connect(db.db_path) as reader:
            assert reader.execute("SELECT value FROM proof").fetchall() == [("committed",)]
    assert not watcher._closed  # the fixture, not a fake DB, owns helper cleanup
