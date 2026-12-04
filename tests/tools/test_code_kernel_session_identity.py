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
from gateway.session_context import scoped_current_session_id, scoped_session_key
from tools.approval_context import reset_current_session_key, set_current_session_key
from tools import code_kernel_remote
from tools.code_execution_env import _scrub_child_env, session_identity_env
from tools.code_execution_tool import execute_code
from tools.code_kernel import shutdown_all_kernels

PROBE = (
    "import os, subprocess, sys\n"
    "print(subprocess.run([sys.executable, '-c', "
    "\"import os; print(os.environ.get('HERMES_SESSION_ID', '<unset>'))\"], "
    "capture_output=True, text=True, env=None).stdout.strip())\n"
)
IDENTITY_PROBE = (
    "import subprocess, sys\n"
    "print(subprocess.run([sys.executable, '-c', \"import os; print('|'.join(os.environ.get(n, '<unset>') "
    "for n in ('HERMES_SESSION_ID', 'HERMES_SESSION_KEY', 'HERMES_KANBAN_WORKSPACE', "
    "'HERMES_KANBAN_WORKSPACES_ROOT')))\"], "
    "capture_output=True, text=True).stdout.strip())\n"
)


@pytest.fixture(autouse=True)
def _local_kernels(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    for name in ("HERMES_SESSION_ID", "HERMES_SESSION_KEY", "HERMES_SESSION_PROFILE", "HERMES_KANBAN_TASK",
                 "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_WORKSPACES_ROOT"):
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


def _identity_turn(*, session_id=None, gateway_key=None, explicit_id=None):
    def turn():
        token = set_current_session_key("conv-key")
        try:
            with scoped_current_session_id(session_id):
                if gateway_key is None:
                    return json.loads(execute_code(IDENTITY_PROBE, task_id="turn", session_id=explicit_id))
                with scoped_session_key(gateway_key):
                    return json.loads(execute_code(IDENTITY_PROBE, task_id="turn", session_id=explicit_id))
        finally:
            reset_current_session_key(token)
    result = contextvars.copy_context().run(turn)
    assert result["status"] == "success", result
    return result["output"].strip()


def test_spawned_process_carries_the_session_key_and_worker_workspace(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", "/ws/t_1")
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", "/ws")
    assert _identity_turn(session_id="sess", gateway_key="agent:main:telegram:dm:1") == (
        "sess|agent:main:telegram:dm:1|/ws/t_1|/ws")


def test_explicit_call_session_id_names_the_caller_when_none_is_bound(monkeypatch):
    monkeypatch.setattr(session_context, "_session_context_engaged", True)
    assert _identity_turn(explicit_id="from-the-call").split("|")[0] == "from-the-call"


def test_bound_id_wins_over_the_call_argument():
    from agent.delegation_context import delegated_child_context

    def child_turn():
        token = set_current_session_key("conv-key")
        try:
            with delegated_child_context("child-sess"):
                return session_identity_env("parent-sess")["HERMES_SESSION_ID"]
        finally:
            reset_current_session_key(token)
    assert contextvars.copy_context().run(child_turn) == "child-sess"


def test_key_without_a_session_id_carries_no_partial_identity(monkeypatch):
    monkeypatch.setattr(session_context, "_session_context_engaged", True)
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", "/ws/t_1")
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", "/ws")
    assert _identity_turn(session_id="first", gateway_key="k") == "first|k|/ws/t_1|/ws"
    assert _identity_turn(gateway_key="k") == "<unset>|<unset>|<unset>|<unset>"


def test_remote_kernel_cell_request_carries_the_callers_identity(monkeypatch):
    written = []
    monkeypatch.setattr(code_kernel_remote, "_remote_write",
                        lambda _env, _path, body, **_: written.append(json.loads(body)))
    kernel = code_kernel_remote.RemoteKernel(None, "ssh", "/k", "1", "token", "owner")
    monkeypatch.setattr(kernel, "sh", lambda *_a, **_k: json.dumps({"status": "ok"}))
    monkeypatch.setattr("tools.code_execution_tool._rpc_poll_loop", lambda *_a, **_k: None)

    def turn():
        with scoped_current_session_id("remote-sess"), scoped_session_key("remote-key"):
            code_kernel_remote._run_attached_cell(
                kernel, ("owner",), "pass", env=None, task_env_id="turn", sandbox_tools=frozenset(),
                timeout=5, max_tool_calls=1, reused=True, state_reset=False, state_lost=False)
    contextvars.copy_context().run(turn)
    (request,) = written
    assert request["env"]["HERMES_SESSION_ID"] == "remote-sess"
    assert request["env"]["HERMES_SESSION_KEY"] == "remote-key"


def test_missing_session_context_clears_identity(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_gateway(name, *args, **kwargs):
        if name == "gateway.session_context":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", no_gateway)
    overlay = session_identity_env("ignored")
    assert overlay and all(value is None for value in overlay.values())


def test_scrub_keeps_stripping_session_identity_workspace_and_secrets():
    env = _scrub_child_env({
        "PATH": "/usr/bin",
        "HERMES_KANBAN_WORKSPACE": "/ws/t_1",
        "HERMES_KANBAN_WORKSPACES_ROOT": "/ws",
        "HERMES_KANBAN_TASK": "t_1",
        "HERMES_SESSION_ID": "spawn-time-id",
        "OPENAI_API_KEY": "sk-secret",
    }, is_passthrough=lambda _name: False)
    for dropped in ("HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_TASK",
                    "HERMES_SESSION_ID", "OPENAI_API_KEY"):
        assert dropped not in env
