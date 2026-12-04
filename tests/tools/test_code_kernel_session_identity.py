"""execute_code processes carry the session that ran the cell.

The session kernel outlives turns, and compaction rotates the session id under a
stable session key, so identity is bound per cell rather than at spawn. Attribution
tools (``trail whoami``) read ``HERMES_SESSION_ID`` from the process a cell spawns.
"""

import contextvars
import json
import os

import pytest

from gateway import session_context
from gateway.session_context import scoped_current_session_id
from tools.approval_context import reset_current_session_key, set_current_session_key
from tools.code_execution_env import _scrub_child_env
from tools.code_execution_tool import execute_code
from tools.code_kernel import shutdown_all_kernels

PROBE = (
    "import os, subprocess, sys\n"
    "print(subprocess.run([sys.executable, '-c', "
    "\"import os; print(os.environ.get('HERMES_SESSION_ID', '<unset>'))\"], "
    "capture_output=True, text=True, env=None).stdout.strip())\n"
)


@pytest.fixture(autouse=True)
def _local_kernels(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    for name in ("HERMES_SESSION_ID", "HERMES_SESSION_KEY", "HERMES_SESSION_PROFILE", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("tools.code_execution_tool._load_config", lambda: {"mode": "strict", "timeout": 30})
    shutdown_all_kernels()
    yield
    shutdown_all_kernels()


def _probe(session_id=None, *, session_key="conv-key"):
    """Run PROBE as one turn of *session_key*'s conversation, bound to *session_id*."""
    def turn():
        token = set_current_session_key(session_key)
        try:
            with scoped_current_session_id(session_id):
                return json.loads(execute_code(PROBE, task_id="turn"))
        finally:
            reset_current_session_key(token)
    result = contextvars.copy_context().run(turn)
    assert result["status"] == "success", result
    return result["output"].strip(), result["kernel"]["reused"]


def test_spawned_process_names_the_calling_session_and_follows_rotation():
    first, reused_first = _probe("sess-before-compaction")
    second, reused_second = _probe("sess-after-compaction")
    assert (first, reused_first) == ("sess-before-compaction", False)
    # Same kernel, new id: identity is per cell, not baked in at spawn.
    assert (second, reused_second) == ("sess-after-compaction", True)


def test_engaged_gateway_never_leaks_another_turns_mirror(monkeypatch):
    monkeypatch.setattr(session_context, "_session_context_engaged", True)
    _probe("mine")
    # The last-writer os.environ mirror holds a concurrent turn's id; this turn bound none.
    monkeypatch.setenv("HERMES_SESSION_ID", "someone-elses-turn")
    output, reused = _probe(None)
    assert reused is True
    assert output == "<unset>"


def test_unengaged_cli_keeps_its_process_session(monkeypatch):
    monkeypatch.setattr(session_context, "_session_context_engaged", False)
    monkeypatch.setenv("HERMES_SESSION_ID", "cli-session")
    output, _ = _probe(None)
    assert output == "cli-session"


def test_delegated_child_cell_carries_its_own_id_not_the_parents():
    from agent.delegation_context import delegated_child_context

    def child_turn():
        token = set_current_session_key("conv-key")
        try:
            with scoped_current_session_id("parent-sess"), delegated_child_context("child-sess"):
                return json.loads(execute_code(PROBE, task_id="child-turn"))
        finally:
            reset_current_session_key(token)

    result = contextvars.copy_context().run(child_turn)
    assert result["status"] == "success", result
    assert result["output"].strip() == "child-sess"


def test_scrub_passes_workspace_location_but_not_worker_identity_or_secrets():
    env = _scrub_child_env({
        "PATH": "/usr/bin",
        "HERMES_KANBAN_WORKSPACE": "/ws/t_1",
        "HERMES_KANBAN_WORKSPACES_ROOT": "/ws",
        "HERMES_KANBAN_TASK": "t_1",
        "HERMES_SESSION_ID": "spawn-time-id",
        "OPENAI_API_KEY": "sk-secret",
    }, is_passthrough=lambda _name: False)
    assert env["HERMES_KANBAN_WORKSPACE"] == "/ws/t_1"
    assert env["HERMES_KANBAN_WORKSPACES_ROOT"] == "/ws"
    for dropped in ("HERMES_KANBAN_TASK", "HERMES_SESSION_ID", "OPENAI_API_KEY"):
        assert dropped not in env
