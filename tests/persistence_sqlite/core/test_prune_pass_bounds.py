"""A retention prune pass: one per store at a time, and only inside the deletion window when bound to it.

Regression for the 2026-11-07 daytime prune: a client timed out, asked again while the gateway
was still running the shielded first pass, and two passes on one store held the write lock in
turn for five hours.
"""
import threading
import time

import pytest

import hermes_cli.maintenance_window
from persistence.housekeeping.maintenance import PruneCriteria
from persistence.sqlite.admin import prune_pacing
from persistence.sqlite.admin.prune_pacing import DeletionWindowClosedError, PruneInProgressError
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session, end_session, get_session
from persistence.sqlite.housekeeping import maintenance as maintenance_module


@pytest.fixture
def store(backend, scope_a):
    return backend.open(scope_a)


def _old_ended(db, *ids):
    at = time.time() - 200 * 86400
    for sid in ids:
        create_session(db, sid, "cron")
        append_message(db, sid, role="user", content=sid, timestamp=at)
        end_session(db, sid, "done")
    db._execute_write(lambda conn: conn.execute(
        f"UPDATE sessions SET started_at=?, ended_at=?, last_activity_at=? WHERE id IN ({','.join('?' * len(ids))})",
        (at, at, at, *ids)))


def _prune(store, **kwargs):
    return store.maintenance.prune_sessions(older_than_days=90, criteria=PruneCriteria(), media_root="/media",
                                            **kwargs)


def test_a_second_pass_on_the_same_store_is_refused_while_the_first_runs(store, monkeypatch):
    db = store.holder()
    _old_ended(db, "a", "b")
    entered, release = threading.Event(), threading.Event()
    real_groups = maintenance_module._prune_conversation_groups

    def held_first_pass(holder, candidates):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return real_groups(holder, candidates)
    monkeypatch.setattr(maintenance_module, "_prune_conversation_groups", held_first_pass)
    first = {}
    runner = threading.Thread(target=lambda: first.update(n=_prune(store).count))
    runner.start()
    assert entered.wait(10)

    with pytest.raises(PruneInProgressError):
        _prune(store)
    release.set()
    runner.join(10)

    assert first["n"] == 2
    # The slot is released: the next pass runs (nothing left to delete).
    assert _prune(store).count == 0


def test_a_window_bound_pass_refuses_to_start_and_stops_when_the_window_closes(store, monkeypatch):
    db = store.holder()
    ids = [f"s{n:02d}" for n in range(30)]  # more than one 25-session transaction
    _old_ended(db, *ids)
    monkeypatch.setattr(prune_pacing.time, "sleep", lambda _s: None)
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: False)
    with pytest.raises(DeletionWindowClosedError):
        _prune(store, within_deletion_window=True)
    assert all(get_session(db, sid) is not None for sid in ids)

    checks = iter([True, True])  # the start gate and the first batch, then the window closes
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: next(checks, False))
    deleted = _prune(store, within_deletion_window=True).count

    assert deleted == 25
    assert sum(get_session(db, sid) is None for sid in ids) == 25


def test_a_budgeted_pass_stops_between_transactions(store, monkeypatch):
    db = store.holder()
    ids = [f"b{n:02d}" for n in range(30)]
    _old_ended(db, *ids)
    monkeypatch.setattr(prune_pacing.time, "sleep", lambda _s: None)

    # A spent budget leaves every candidate for the next run instead of starting a transaction.
    assert _prune(store, max_seconds=1e-9).count == 0
    assert all(get_session(db, sid) is not None for sid in ids)
    assert _prune(store, max_seconds=60).count == 30


def test_a_local_reset_conversation_is_pruned_whole_even_one_session_per_transaction(store, tmp_path, monkeypatch):
    """Its segments sweep only together, so a shrunken batch must still carry the whole conversation."""
    from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
    from tests.persistence_sqlite.authority.test_target_advance_fence import _local_session, _mutate
    real_pacer = prune_pacing.PrunePacer
    monkeypatch.setattr(prune_pacing, "PrunePacer", lambda max_size: real_pacer(max_size=1))
    monkeypatch.setattr(prune_pacing.time, "sleep", lambda _s: None)
    db = store.holder()
    epoch = begin_runtime_epoch(db, instance_id="owner")
    owner = _local_session(store, epoch, tmp_path)
    child = _mutate(db, epoch, owner, "reset")["target_session_id"]
    append_message(db, child, role="user", content="turn")
    end_session(db, child, "done")
    at = time.time() - 200 * 86400
    db._execute_write(lambda conn: (
        conn.execute("UPDATE sessions SET started_at=?, ended_at=?, last_activity_at=? WHERE id IN (?,?)",
                     (at, at, at, owner, child)),
        conn.execute("UPDATE messages SET timestamp=? WHERE session_id IN (?,?)", (at, owner, child))))

    assert _prune(store).count == 2
    assert get_session(db, owner) is None and get_session(db, child) is None
