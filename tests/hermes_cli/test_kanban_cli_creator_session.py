"""``hermes kanban create`` from a session records that session as the card's origin.

A card created by ``kanban_create`` already carries its creator's session. The CLI path did
not, so a ticket filed from an agent's terminal had no origin topic to resolve back to.
"""
import argparse
import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban import kanban_command
from hermes_cli.kanban_parser import build_parser


def _create(args, capsys):
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers())
    assert kanban_command(parser.parse_args(args)) == 0
    return json.loads(capsys.readouterr().out)["id"]


@pytest.mark.parametrize("session_id", ["local-creator", None])
def test_cli_create_records_the_calling_session(tmp_path, monkeypatch, capsys, session_id):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    if session_id is None:
        monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    else:
        from hermes_state import SessionDB

        state = SessionDB(db_path=tmp_path / "state.db")
        try:
            state.create_session(session_id, "telegram", profile_name="default")
        finally:
            state.close()
        monkeypatch.setenv("HERMES_SESSION_ID", session_id)
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = _create(["kanban", "create", "child", "--json"], capsys)
        task = kb.get_task(conn, tid)
        assert task is not None and task.session_id == session_id


def test_cli_create_drops_an_unpersisted_session_id(tmp_path, monkeypatch, capsys):
    """A synthetic or rotated env id is not provenance: the card stores no origin."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "cron_synthetic")
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = _create(["kanban", "create", "child", "--json"], capsys)
        task = kb.get_task(conn, tid)
        assert task is not None and task.session_id is None


def _persist_sessions(home, *session_ids):
    from hermes_state import SessionDB

    state = SessionDB(db_path=home / "state.db")
    try:
        for sid in session_ids:
            state.create_session(sid, "telegram", profile_name="default")
    finally:
        state.close()


def test_worker_created_card_inherits_creator_origin(tmp_path, monkeypatch, capsys):
    """A dispatcher worker carrying HERMES_KANBAN_TASK must not stamp its own persisted
    session on the child: the creator task's durable origin wins (inherit_creator_origin)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _persist_sessions(tmp_path, "local-origin", "local-worker")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "local-origin")
    kb.init_db()
    parent = _create(["kanban", "create", "parent", "--json"], capsys)
    # The worker's own (persisted!) session rides the bridged env; the parent's origin
    # must still win over it.
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent)
    monkeypatch.setenv("HERMES_SESSION_ID", "local-worker")
    with kbc.connect_closing() as conn:
        child = _create(["kanban", "create", "child", "--json"], capsys)
        task = kb.get_task(conn, child)
        assert task is not None and task.session_id == "local-origin"


def test_worker_created_card_stays_closed_without_parent_origin(tmp_path, monkeypatch, capsys):
    """A creator task with no recorded origin must not fall back to the worker's
    transient session: fail closed (NULL), never wrong provenance."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _persist_sessions(tmp_path, "local-worker")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    kb.init_db()
    parent = _create(["kanban", "create", "parent", "--json"], capsys)
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent)
    monkeypatch.setenv("HERMES_SESSION_ID", "local-worker")
    with kbc.connect_closing() as conn:
        child = _create(["kanban", "create", "child", "--json"], capsys)
        task = kb.get_task(conn, child)
        assert task is not None and task.session_id is None


def test_contextvar_binding_beats_env_mirror(tmp_path, monkeypatch, capsys):
    """In a multi-session gateway the process-global env mirror holds whichever session
    built last; the request-scoped ContextVar binding is the caller's session."""
    from gateway.session_context import scoped_current_session_id

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _persist_sessions(tmp_path, "local-bound", "local-mirror")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_SESSION_ID", "local-mirror")
    kb.init_db()
    with scoped_current_session_id("local-bound"):
        with kbc.connect_closing() as conn:
            tid = _create(["kanban", "create", "child", "--json"], capsys)
            task = kb.get_task(conn, tid)
            assert task is not None and task.session_id == "local-bound"


def test_persisted_session_id_survives_session_store_errors(tmp_path, monkeypatch, capsys):
    """Provenance is best-effort: a guarded or broken session store must not break
    ``kanban create`` (previously only sqlite3.Error/OSError were tolerated)."""
    from hermes_cli.kanban_db_graph import persisted_session_id

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    def guarded(*args, **kwargs):
        raise RuntimeError("live system guard: the session store is single-threaded")

    monkeypatch.setattr("persistence_assembly.open_persistence_reader", guarded)
    assert persisted_session_id("local-anything") is None
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = _create(["kanban", "create", "child", "--json"], capsys)
        task = kb.get_task(conn, tid)
        assert task is not None and task.session_id is None
