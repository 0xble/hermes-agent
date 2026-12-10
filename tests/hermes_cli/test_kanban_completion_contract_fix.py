"""Placeholder completion contracts are refused, and a card's contract can be corrected."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_pr_acceptance import correct_contract, validate_contract


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.mark.parametrize("value", [
    "OWNER/REPO", "owner/repo", "Owner/Repo", "OWNER/REPOSITORY",
    "your-org/your-repo", "https://github.com/OWNER/REPO/pull/1",
])
def test_validate_contract_rejects_placeholders(value):
    with pytest.raises(ValueError, match="placeholder"):
        validate_contract(value)


@pytest.mark.parametrize("value", [
    "acme/repo", "acme/widgets", "owner/widgets", "0xble/hermes-agent", "https://github.com/acme/widgets/pull/7", "local-only", None,
])
def test_validate_contract_accepts_real_contracts(value):
    assert validate_contract(value) == (value or "local-only")


def test_create_task_refuses_owner_repo_placeholder(kanban_home):
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError, match="placeholder"):
            kb.create_task(conn, title="bad", completion_contract="OWNER/REPO")


def test_cli_edit_corrects_contract_and_records_event(kanban_home):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pr work", assignee="alice")
        # Restore the state produced by an older create path that accepted the placeholder.
        with kbc.write_txn(conn):
            conn.execute("UPDATE tasks SET completion_contract = 'OWNER/REPO' WHERE id = ?", (tid,))
    out = kc.run_slash(f"edit {tid} --completion-contract acme/widgets")
    assert "Edited" in out
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).completion_contract == "acme/widgets"
        events = [e for e in kb.list_events(conn, tid) if e.kind == "contract_changed"]
    assert len(events) == 1
    assert events[0].payload == {"from": "OWNER/REPO", "to": "acme/widgets"}


def test_cli_edit_refuses_placeholder_contract(kanban_home):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pr work", assignee="alice", completion_contract="acme/widgets")
    out = kc.run_slash(f"edit {tid} --completion-contract OWNER/REPO")
    assert "placeholder" in out
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).completion_contract == "acme/widgets"


def test_edit_contract_refused_on_done_task(kanban_home):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="finished", assignee="alice")
        kb.complete_task(conn, tid, result="ok")
        assert correct_contract(conn, tid, "acme/widgets") is False
        assert kb.get_task(conn, tid).completion_contract in (None, "local-only")
    out = kc.run_slash(f"edit {tid} --completion-contract acme/widgets")
    assert "cannot edit" in out


def test_contract_correction_clears_stale_acceptance_auth_hold(kanban_home):
    from hermes_cli import kanban_db_dispatch as kbd

    stale = "PR acceptance unavailable: gh api 403 forbidden for gone/repo; fix access or the contract"
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pr work", assignee="alice", completion_contract="gone/repo")
        with kbc.write_txn(conn):
            conn.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?", (stale, tid))
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"
        assert correct_contract(conn, tid, "acme/widgets")
        card = kb.get_task(conn, tid)
        assert card is not None and card.last_failure_error is None
        assert kbd.check_respawn_guard(conn, tid) is None


def test_contract_correction_keeps_unrelated_failure_stamp(kanban_home):
    other = "provider returned 401 unauthorized"
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pr work", assignee="alice", completion_contract="gone/repo")
        with kbc.write_txn(conn):
            conn.execute("UPDATE tasks SET last_failure_error = ? WHERE id = ?", (other, tid))
        assert correct_contract(conn, tid, "acme/widgets")
        card = kb.get_task(conn, tid)
        assert card is not None and card.last_failure_error == other


def test_repeating_same_contract_records_no_event(kanban_home):
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="pr work", assignee="alice", completion_contract="acme/widgets")
        assert correct_contract(conn, tid, "acme/widgets")
        assert not [e for e in kb.list_events(conn, tid) if e.kind == "contract_changed"]


def test_completion_rechecks_contract_after_concurrent_edit(kanban_home, monkeypatch):
    from hermes_cli import kanban_pr_acceptance_store as store

    prepare = store.prepare_acceptance
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="publication", assignee="alice")

        def prepare_then_edit(*args, **kwargs):
            acceptance = prepare(*args, **kwargs)
            with kbc.connect_closing() as editor:
                assert correct_contract(editor, tid, "acme/widgets")
            return acceptance

        monkeypatch.setattr(store, "prepare_acceptance", prepare_then_edit)
        assert not kb.complete_task(conn, tid, result="done without PR proof")
        card = kb.get_task(conn, tid)
        assert card is not None
        assert card.status != "done"
        assert card.completion_contract == "acme/widgets"
