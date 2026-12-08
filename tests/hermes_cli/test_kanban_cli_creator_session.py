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
