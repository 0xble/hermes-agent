"""Live-environment cwd sanitising for the terminal tool: maps a requested cwd onto a container mount or remote path. Split out of terminal_tool, which re-imports it."""

from __future__ import annotations

from terminal_backends.config import _is_container_backend, _is_mounted_host_cwd, _is_unusable_container_cwd, coerce_ssh_remote_cwd, translate_mounted_host_path
from terminal_backends.docker_mount_guard import is_within_host_dir
from typing import Optional, Any


def _under_refused_host_cwd(path: str, env) -> bool:
    """True when *path* is, or is under, the host cwd the Docker backend declined to bind (both sides
    resolved, so a symlink alias or ``..`` into it counts and a ``..`` out of it does not)."""
    refused = getattr(env, "refused_host_cwd", None) if env is not None else None
    return isinstance(path, str) and isinstance(refused, str) and is_within_host_dir(path, refused)


def _sanitize_cwd_for_live_env(env: Any, new_cwd: str) -> Optional[str]:
    """Cwd to write into a LIVE cached env, or None to leave it untouched.

    On container backends a raw host path (a desktop/TUI session registering its
    workspace, e.g. ``C:\\Users\\me`` or ``/Users/me/workspace``) cannot be the
    in-sandbox workdir: every file-tools ``_exec`` wrapper does
    ``builtin cd -- <env.cwd> || exit 126``, so a host cwd poisons all later
    file operations with an unrelated ``cd:`` error. Prefix-shaped host paths
    are already rejected on the creation paths. This write classifies the
    directory mounted at ``/workspace`` as unusable before that prefix
    heuristic, then remaps the match (or a child of it) to its container mount
    instead of storing the host path. SSH maps the Hermes subprocess home onto
    the peer's home, as environment creation already does. Other backends apply
    the override verbatim (ACP project-root switching must keep working).
    """
    env_type = getattr(env, "env_type", None)
    new_cwd = coerce_ssh_remote_cwd(new_cwd, env_type)
    if not env_type or not _is_container_backend(env_type):
        return new_cwd
    if _under_refused_host_cwd(new_cwd, env):
        return None
    host_mount = getattr(env, "host_cwd", None)
    mounted = host_mount if isinstance(host_mount, str) and host_mount else None
    # Mount equality before the prefix heuristic. /mnt and /srv are absolute,
    # so the heuristic alone would write the host path through as env.cwd and
    # every later file-tools exec would `cd` to it (exit 126).
    if not _is_unusable_container_cwd(new_cwd, mounted_host=mounted):
        return new_cwd
    if mounted:
        # The bind may sit at a fallback mount when /workspace is claimed.
        container_mount = getattr(env, "host_cwd_mount", None) or "/workspace"
        if _is_mounted_host_cwd(new_cwd, mounted):
            return container_mount
        translated = translate_mounted_host_path(new_cwd, mounted, container_mount)
        if translated:
            return translated
    return None
