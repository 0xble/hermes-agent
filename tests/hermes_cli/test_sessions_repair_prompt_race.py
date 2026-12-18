"""Repair consent applies to the scanned prompt and pin, never a live replacement."""

from types import SimpleNamespace

import pytest

from hermes_cli import sessions_cmd
from persistence.sqlite.conversation._store.sessions import update_session_tool_names
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import session_row
from tests.fixtures.storage_seed import seed_session


@pytest.mark.parametrize("change", ["prompt", "tools"])
def test_repair_keeps_state_changed_after_scan(tmp_path, monkeypatch, capsys, change):
    store = open_persistence(profile_scope(home=tmp_path))
    holder = raw_holder(store)
    sid = seed_session(store, "race", "telegram", system_prompt="degraded prompt")
    update_session_tool_names(holder, sid, ["skill_manage"])
    expected = []

    def confirm(_message):
        if change == "prompt":
            store.sessions.update_system_prompt(sid, "healthy rebuilt prompt")
        else:
            update_session_tool_names(holder, sid, ["memory"])
        expected.append(session_row(store, sid))
        return True

    monkeypatch.setattr(sessions_cmd, "_confirm_prompt", confirm)
    try:
        args = SimpleNamespace(session_id=None, apply=True, json=False)
        assert sessions_cmd._cmd_repair_prompts(args, persistence=store) == 0
        assert session_row(store, sid) == expected[0]
        assert "changed since" in capsys.readouterr().out
    finally:
        store.close()
