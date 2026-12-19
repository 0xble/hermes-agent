"""Recording a reply opens exactly one SQLite connection.

``record_obligation`` runs on every outbound final response. Its retention prune must run on the
recording connection, inside the recording transaction — the way the cron ledgers prune — not on a
second connection opened after the first one closed.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from gateway import delivery_ledger as dl
from persistence.core.errors import PersistenceError
from persistence_assembly import profile_scope


def test_recording_a_reply_does_not_open_a_second_connection(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=db.parent))
    real_connect = sqlite3.connect
    opened: list[str] = []

    def counting_connect(*args, **kwargs):
        target = args[0] if args else kwargs.get("database")
        # Only the ledger's own database counts: unrelated sqlite users in the
        # process (other modules, background threads) must not move the tally.
        if Path(str(target)).resolve() == db.resolve():
            opened.append(str(target))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)
    dl.record_obligation(obligation_id="ob-warm", session_key="s", platform="p", chat_id="c",
                         thread_id=None, content="warm-up (schema)")
    opened.clear()

    dl.record_obligation(obligation_id="ob-1", session_key="s", platform="p", chat_id="c",
                         thread_id=None, content="hello")

    assert len(opened) == 1, opened


def _record_test_reply():
    dl.record_obligation(obligation_id="ob", session_key="s", platform="p", chat_id="c",
                         thread_id=None, content="hello")


@pytest.mark.parametrize("damage", [b"", b"not a SQLite header" * 100], ids=["empty", "clobbered"])
def test_recording_refuses_invalid_store_without_moving_it(tmp_path, monkeypatch, damage):
    db = tmp_path / "state.db"
    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=tmp_path))
    db.write_bytes(damage)
    with pytest.raises(PersistenceError, match="invalid SQLite header"):
        _record_test_reply()
    assert db.read_bytes() == damage
    assert not list(tmp_path.glob("state.db.*.bak"))


def test_recording_without_startup_lock_does_not_create_store(tmp_path, monkeypatch):
    from persistence.sqlite import _holder

    @contextmanager
    def unavailable(_path):
        yield False

    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=tmp_path))
    monkeypatch.setattr(_holder, "quarantine_cross_process_lock", unavailable)
    with pytest.raises(PersistenceError, match="startup lock not acquired"):
        _record_test_reply()
    assert not (tmp_path / "state.db").exists()
