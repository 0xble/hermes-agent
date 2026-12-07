"""What a hosted scope may run: an allowlist of tools, and one switch for host-state features.

In a hosted scope nothing tenant-supplied may execute on this host or touch its filesystem, and no
agent may read or write state this host keeps for its profile. Two decisions enforce that. Each is
made in one function and is deny-by-default, so a new tool or feature stays off in a hosted scope
until someone shows it acts only through the agent's sandbox:

* :func:`hosted_tool_refusal` — a tool runs in a hosted scope only if it is on
  :data:`HOSTED_TOOL_ALLOWLIST`, the tools whose every effect goes through the agent's own sandbox
  (``tools.environments.sandbox_scope``). Everything else (memory, recall, todo, vision, browser, web,
  MCP, connectors, catalog, delegation, skills, cron, ...) is refused before its handler. The agent
  loop asks once per call, in ``agent.tool_executor._dispatch_authorized_once``: the one function every
  sequential, concurrent and batched call goes through, whatever executes it (inline agent tools,
  memory-provider and context-engine tools, the registry, connectors). The execution primitives also
  ask, for callers outside the loop: ``ToolRegistry.dispatch`` (execute_code RPC, the session kernel,
  the MCP bridge, plugin ``dispatch_tool``), the inline-executor table and connector dispatch.
* :func:`host_feature_enabled` — the agent features outside tool dispatch that read or write this
  host's state for the profile, or run here (:data:`HOST_FEATURES`). Every one is off in a hosted
  scope; each site asks this one function. They come back per agent through storage ports.

A local install (no scope, or a local one) is untouched: neither set is consulted, and every
function here answers "allowed", with one exception. The features that start a command the profile's
own files name (:data:`RUNS_PROFILE_COMMANDS`) are also off while a plugin runs this process's
profile elsewhere (``hermes_cli.profiles_run_elsewhere``): that backend writes those files and starts
the commands itself, so no host process does, whichever command asks (``hermes hooks test``,
``hermes mcp test``, a process that was already running when the profile was marked).
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

# Tools whose every effect goes through the agent's ScopedEnvironment and nothing on this host:
#   terminal        commands run by env.execute in the sandbox; background spawns via spawn_via_env,
#                   their records stamped with the sandbox key.
#   process_manage  acts only on the bound agent's own records (sandbox_visible); polls via its env.
#   execute_code    always the remote kernel / per-call script in the sandbox, never the host kernel;
#                   its RPC tool calls re-enter ToolRegistry.dispatch, so they meet this allowlist too.
#   read_file, write_file, patch, search_files
#                   ShellFileOperations over the sandbox env: no host fast path, a lexical path policy,
#                   no host document extraction; an oversized result spills into the sandbox.
HOSTED_TOOL_ALLOWLIST = frozenset({
    "terminal", "process_manage", "execute_code", "read_file", "write_file", "patch", "search_files",
})

# Agent features outside tool dispatch that read or write this host's profile state, or run here.
HOST_FEATURES = frozenset({
    "context_files",              # AGENTS.md / CLAUDE.md / .cursorrules / SOUL.md in the system prompt
    "subdirectory_hints",         # AGENTS.md found beside the paths a tool call names
    "context_references",         # @file / @diff / @url expansion of the user's message
    "workspace_snapshot",         # git and project facts for the system prompt
    "backend_probe",              # a throwaway environment built to describe the backend
    "builtin_memory",             # MEMORY.md / USER.md and external memory providers
    "session_recall",             # the profile's state.db opened for recall
    "background_review",          # the post-turn memory/skill review fork
    "trajectory_export",          # trajectory JSONL in the working directory
    "file_mutation_bookkeeping",  # host stat of a failed write's target
    "checkpoints",                # shadow-git checkpoints and rollback of the working directory
    "media_processing",           # images/video decoded, converted and cached on this host
    "skills",                     # the profile's skill files: index, preload, auto-load, slash commands
    "skill_inline_shell",         # !`cmd` blocks in a skill body
    "cron_scripts",               # a cron job's pre-run script
    "shell_hooks",                # operator shell hooks: a host process fed the event payload
    "tool_host_artifacts",        # files an allowed tool keeps here about a call: terminal output
                                  # spill, saved blocked scripts, the verification ledger
    "mcp_stdio",                  # a profile MCP server started as a host process
    "media_delivery",             # a reply attachment named by host path
    "transcription",              # audio read and speech engines run here
    "delegation",                 # child agents started outside a tool call (/review)
})


# The host features that start a process from a command line or script in the profile's own files.
RUNS_PROFILE_COMMANDS = frozenset({"skill_inline_shell", "cron_scripts", "shell_hooks", "mcp_stdio"})


class HostedToolRefused(PermissionError):
    """A hosted scope asked for something that would run or read on this host, or a profile a
    plugin runs elsewhere asked to start one of its own commands here."""


def _hosted() -> bool:
    from tools.environments.sandbox_scope import hosted_scope
    return hosted_scope() is not None


def _message(what: str, why: str) -> str:
    return (f"{what} is not available to a hosted agent: {why}. A hosted agent's tools are "
            f"{', '.join(sorted(HOSTED_TOOL_ALLOWLIST))}, all run in its own sandbox.")


# A turn whose committed producer identity is a reaction injection (gateway.run_plugin_injection.
# reaction_admission) may read, plan and edit, but never act on anyone else: a reaction is not
# approval. Deny-by-default: a tool not listed here, including every MCP, connector and plugin
# tool, is refused before its handler. tests/gateway/test_reaction_effect_policy.py fails when a
# registered tool is in neither set, so a new tool must be classified on purpose.
#   terminal / process_manage / execute_code run local code; a command that itself sends
#   (curl, a mail CLI) is outside what a name-level policy can see.
#   cronjob_manage only creates or lists a job delivering to this chat (reaction_cron_refusal).
#   memory only adds; removing or rewriting a saved entry is refused (reaction_memory_refusal).
# ToolRegistry.dispatch also refuses an allowlisted name not registered by the shipped tool module
# (an operator-approved plugin override was never classified here), and the agent loop refuses a
# name a memory provider or context engine serves instead of the registry.
REACTION_TURN_ALLOWLIST = frozenset({
    "read_file", "search_files", "write_file", "patch", "terminal", "process_manage", "execute_code",
    "todo_list", "goal_set", "loop_set", "cronjob_manage", "session_state", "session_search", "memory",
    "skill_view", "skills_list", "clarify", "compact_context",
    "web_search", "web_extract", "vision_analyze", "video_analyze",
    "kanban_attach", "kanban_attach_url", "kanban_attachments", "kanban_block", "kanban_comment",
    "kanban_complete", "kanban_heartbeat", "kanban_link", "kanban_list",
    "kanban_request_changes", "kanban_request_review", "kanban_show", "kanban_unblock",
})
# Registered tools that send to others, spend, book, drive a logged-in browser or delegate.
REACTION_TURN_DENYLIST = frozenset({
    "kanban_create", "kanban_schedule", "react", "skill_manage", "telegram_topic", "message_agent", "discord", "discord_admin", "send_message",
    "feishu_doc_read", "feishu_drive_add_comment", "feishu_drive_list_comment_replies",
    "feishu_drive_list_comments", "feishu_drive_reply_comment",
    "browser_back", "browser_click", "browser_close", "browser_console", "browser_downloads",
    "browser_get_images", "browser_handoff", "browser_navigate", "browser_press", "browser_scroll",
    "browser_snapshot", "browser_tabs", "browser_type", "browser_upload", "browser_vault",
    "browser_vault_list", "browser_vision", "browser_cdp", "browser_dialog", "browser_exec",
    "computer_use", "manage_catalog", "manage_connections", "setup_mcp", "delegate_task", "fast_mode",
    "a2a_call", "a2a_discover", "a2a_history", "a2a_list", "a2a_orchestrate",
    "image_generate", "text_to_speech", "video_generate", "xai_video_edit", "xai_video_extend", "x_search",
    "annotate_preview", "close_terminal", "desktop_preview", "drive_preview", "focus_pane", "gui_tour",
    "read_terminal", "read_window_below", "set_theme", "show_tip", "setup_beat", "desktop_project",
})

_reaction_turn = ContextVar("reaction_origin_turn", default=False)


@contextmanager
def reaction_origin_turn():
    """Mark the current turn as reaction-origin for the tool dispatch policy."""
    token = _reaction_turn.set(True)
    try:
        yield
    finally:
        _reaction_turn.reset(token)


def reaction_turn_active() -> bool:
    return _reaction_turn.get()


def reaction_turn_refusal(what: str) -> str:
    return (f"{what} cannot run in a turn started by an emoji reaction: a reaction is not approval "
            "to send, spend, book or delete. Draft or stage it and wait for explicit human approval.")


_REACTION_CRON_ACTIONS = frozenset({"create", "list"})
_REACTION_CRON_TARGETS = frozenset({"", "origin", "local"})


def reaction_cron_refusal(args: dict) -> Optional[str]:
    """A reaction may set a reminder for this chat, not run, change or remove a job, or address
    its output anywhere else."""
    if not _reaction_turn.get():
        return None
    action = str(args.get("action") or "").strip().lower()
    if action not in _REACTION_CRON_ACTIONS:
        return reaction_turn_refusal(f"cronjob_manage action={action or '(none)'}")
    # A script or monitor runs host code on every fire, outside any later agent turn's policy.
    for field in ("script", "no_agent", "monitor", "monitor_script", "monitor_url"):
        if args.get(field):
            return reaction_turn_refusal(f"cronjob_manage {field}")
    for field in ("deliver", "failure_deliver"):
        value = args.get(field)
        targets = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
        if any(str(target).strip().lower() not in _REACTION_CRON_TARGETS for target in targets):
            return reaction_turn_refusal(f"cronjob_manage {field}={value!r}")
    return None


def reaction_patch_refusal(mode, patch) -> Optional[str]:
    """A reaction may edit a file, never delete or move one. V4A mode carries ``*** Delete File:``
    and ``*** Move File:`` operations that unlink; refuse the whole patch before any part applies."""
    if not _reaction_turn.get() or str(mode or "").strip().lower() != "patch":
        return None
    if re.search(r"^\*\*\*\s*(Delete|Move)\s+File:", patch or "", re.MULTILINE):
        return reaction_turn_refusal("patch delete/move")
    return None


def reaction_memory_refusal(action, operations) -> Optional[str]:
    """A reaction may add to memory, never remove or rewrite a saved entry (single op or batch)."""
    if not _reaction_turn.get():
        return None
    actions = [op.get("action") if isinstance(op, dict) else None for op in operations] \
        if isinstance(operations, list) and operations else [action]
    if all(str(a or "").strip().lower() == "add" for a in actions):
        return None
    return reaction_turn_refusal("memory remove/patch")


def hosted_tool_refusal(tool_name: str) -> Optional[str]:
    """Why the current scope may not run *tool_name*, or ``None``."""
    if _reaction_turn.get() and tool_name not in REACTION_TURN_ALLOWLIST:
        return reaction_turn_refusal(tool_name)
    return hosted_scope_refusal(tool_name)


def hosted_scope_refusal(tool_name: str) -> Optional[str]:
    """The hosted-scope half of :func:`hosted_tool_refusal`: what the tool list may advertise. A
    reaction turn is refused at dispatch only, so cached definitions and cached agents built
    during one never lose tools for the next human turn."""
    if not _hosted() or tool_name in HOSTED_TOOL_ALLOWLIST:
        return None
    return _message(tool_name, "only tools that act solely through the agent's sandbox are enabled")


def _home_elsewhere() -> bool:
    """Whether a plugin runs this process's profile elsewhere (the home a multi-profile host has
    bound for the caller). Kept per home, so asking at every hook event is cheap."""
    from hermes_cli.profiles_run_elsewhere import home_runs_elsewhere
    from hermes_constants import get_hermes_home
    return home_runs_elsewhere(get_hermes_home())


def host_feature_enabled(feature: str) -> bool:
    """Whether *feature* (one of :data:`HOST_FEATURES`) may use this host's state now: never inside
    a hosted scope; outside one always, except that a feature in :data:`RUNS_PROFILE_COMMANDS` is
    off while a plugin runs this process's profile elsewhere."""
    if feature not in HOST_FEATURES:
        raise KeyError(f"unknown host feature {feature!r}")
    return not _hosted() and not (feature in RUNS_PROFILE_COMMANDS and _home_elsewhere())


def host_feature_refusal(feature: str, what: str) -> Optional[str]:
    """:func:`host_feature_enabled` as a message for *what*: the refusal in a hosted scope, the
    run-elsewhere message for a profile a plugin runs elsewhere, else ``None``."""
    if host_feature_enabled(feature):
        return None
    if not _hosted():
        from hermes_cli.profiles_run_elsewhere import run_elsewhere_for_home
        from hermes_constants import get_hermes_home
        if (elsewhere := run_elsewhere_for_home(get_hermes_home())) is not None:
            return elsewhere.message()
    return _message(what, f"it uses this host's {feature.replace('_', ' ')}")


def require_host_feature(feature: str, what: str) -> None:
    """Raise :class:`HostedToolRefused` when *feature* is off (a hosted scope); a no-op otherwise."""
    if refusal := host_feature_refusal(feature, what):
        raise HostedToolRefused(refusal)
