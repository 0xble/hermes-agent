"""A long writer hold names the receipt member and any GC pause that caused it."""
import gc
import logging

import hermes_state_transactions as transactions
import hermes_state_write_metrics as metrics_mod
from persistence.sqlite.workers import _receipt_batch as batching
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.fixtures.storage_holder import raw_holder
from tests.persistence_sqlite.core.test_worker_receipt_group_commit import _activity, _receipt, _worker


def test_slow_receipt_member_and_gc_pause_appear_in_the_slow_write_line(tmp_path, monkeypatch, caplog):
    handle = open_persistence(profile_scope(home=tmp_path))
    db = raw_holder(handle)
    try:
        epoch = begin_runtime_epoch(db, instance_id='owner')
        scope = _worker(db, epoch, 'attrib')
        monkeypatch.setattr(db, '_WRITE_LOCK_WARN_S', 0.0)
        monkeypatch.setattr(batching, 'SLOW_MEMBER_S', 0.0)
        monkeypatch.setattr(transactions, 'GC_NOTE_S', 0.0)
        original = batching._run

        def run_with_collection(member, conn):
            gc.collect()
            return original(member, conn)

        monkeypatch.setattr(batching, '_run', run_with_collection)
        caplog.set_level(logging.WARNING, logger='hermes_state')
        _receipt(db, scope, 1, _activity(1000))()
        line = next(r.getMessage() for r in caplog.records if 'held the write lock' in r.getMessage())
        assert 'member[session.activity]=' in line
        assert 'member[session.activity]_cpu=' in line
        assert 'gc_pause=' in line
    finally:
        handle.close()


def test_gc_pause_total_grows_across_a_collection():
    before = metrics_mod.gc_pause_total()
    gc.collect()
    assert metrics_mod.gc_pause_total() > before
