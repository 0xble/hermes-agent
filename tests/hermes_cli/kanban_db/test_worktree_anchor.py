"""A worktree task with no repo anchor is refused at create, not at spawn.

With no ``workspace_path``, no project and no board ``default_workdir`` the
dispatcher can never materialize the worktree, so such a card used to be
inserted and then fail every spawn attempt until it gave up. Creation now
refuses it before the insert, with the same fix the spawn error names.
Upstream report: NousResearch/hermes-agent#159047.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import projects_db as pdb
from hermes_cli.kanban_db_graph import decompose_triage_task


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _count(conn) -> int:
    return conn.execute("SELECT count(*) FROM tasks").fetchone()[0]


def test_unanchored_worktree_is_refused_before_insert(kanban_home):
    with kbc.connect_closing() as conn:
        with pytest.raises(ValueError, match=r"--workspace worktree:<absolute-repo-path>"):
            kb.create_task(conn, title="no anchor", assignee="dev", workspace_kind="worktree")
        assert _count(conn) == 0
        root = kb.create_task(conn, title="root", assignee="dev", workspace_kind="worktree",
                              workspace_path="/repo", triage=True)
        with pytest.raises(ValueError, match=r"--workspace worktree:<absolute-repo-path>"):
            decompose_triage_task(conn, root, root_assignee="dev",
                                  children=[{"title": "a"}, {"title": "b"}])
        assert _count(conn) == 1
        root_task = kb.get_task(conn, root)
        assert root_task is not None and root_task.status == "triage"


@pytest.mark.parametrize("anchor", ["path", "project", "board_default"])
def test_anchored_worktree_is_created(kanban_home, tmp_path, anchor):
    repo = str(tmp_path / "repo")
    kwargs: dict = {}
    if anchor == "path":
        kwargs["workspace_path"] = repo
    elif anchor == "project":
        with pdb.connect_closing() as pc:
            kwargs["project_id"] = pdb.create_project(pc, name="Web", folders=[repo])
    else:
        kb.write_board_metadata("default", default_workdir=repo)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="anchored", assignee="dev", workspace_kind="worktree",
                             **kwargs)
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.workspace_kind == "worktree"
    assert task.workspace_path and task.workspace_path.startswith(repo)
