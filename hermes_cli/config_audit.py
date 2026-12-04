"""Audit trail and protected keys for every write to a profile's ``config.yaml``.

Every user-layer write funnels through :mod:`hermes_cli.config_backend` (``write_config_document``,
``write_config_keys``, ``write_changes``), so this is the one place that sees them all: ``hermes
config set`` / ``unset``, ``save_config``, migrations, ``/focus``, ``/verbose``, the TUI and the
dashboard. Each changed leaf becomes one JSON line in ``<home>/logs/config-audit.log`` naming the
key, old and new value (credential-shaped keys masked), the writer's session and process, and the
time. Without it a setting that flips leaves no record of who flipped it.

``security.protected_config_keys`` lists dotted keys (or sections) an agent session may not change
unless the write carries explicit user intent (``hermes config set --user-intent``, or
:func:`user_intent` in-process). The list itself is always protected, and it is read from the
config on disk before the write, so one write cannot unprotect and change a key together.

An agent session is a process launched inside one: ``hermes_cli`` snapshots the session markers it
inherited at import (``hermes_cli._LAUNCH_SESSION_ENV``), which is how a terminal-tool ``hermes
config set`` or ``python -c`` is recognised. A long-lived host (gateway, TUI, interactive CLI)
binds sessions only after start, so its own writes, including the user's slash commands, are
audited but not refused.
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import copy
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Optional

logger = logging.getLogger(__name__)

AUDIT_LOG_NAME = "config-audit.log"
PROTECTED_KEYS_KEY = "security.protected_config_keys"
# Lines per write: a first save of a large document would otherwise log every default it seeds.
_MAX_LINES_PER_WRITE = 50
_MISSING = object()

_USER_INTENT: contextvars.ContextVar[bool] = contextvars.ContextVar("config_write_user_intent", default=False)


@contextlib.contextmanager
def user_intent(enabled: bool = True) -> Iterator[None]:
    """Mark writes in the block as explicitly requested by the user (``--user-intent``)."""
    token = _USER_INTENT.set(bool(enabled) or _USER_INTENT.get())
    try:
        yield
    finally:
        _USER_INTENT.reset(token)


class UserIntentFlag(argparse.Action):
    """``hermes config set|unset --user-intent``: marks the rest of this command's writes."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, default=False, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, True)
        _USER_INTENT.set(True)  # parse and dispatch share one context in a one-shot CLI


def launch_session_env() -> dict[str, str]:
    """Agent-session markers this process inherited at start (empty for a host or a user shell)."""
    import hermes_cli
    return dict(getattr(hermes_cli, "_LAUNCH_SESSION_ENV", {}) or {})


def _flatten(value: Any, prefix: tuple[str, ...] = ()) -> dict[tuple[str, ...], Any]:
    if isinstance(value, Mapping) and value:
        out: dict[tuple[str, ...], Any] = {}
        for key, child in value.items():
            out.update(_flatten(child, (*prefix, str(key))))
        return out
    return {prefix: value} if prefix else {}


def changed_leaves(old: Any, new: Any) -> list[tuple[tuple[str, ...], Any, Any]]:
    """``(path, old, new)`` for every leaf that differs; a missing side is ``_MISSING``."""
    before, after = _flatten(old or {}), _flatten(new or {})
    paths = sorted(set(before) | set(after))
    return [(p, before.get(p, _MISSING), after.get(p, _MISSING)) for p in paths
            if before.get(p, _MISSING) != after.get(p, _MISSING)]


def _predict(old: Any, document: Optional[dict], sets: Mapping[str, Any], unsets: tuple[str, ...]) -> dict:
    from hermes_cli.config import _set_nested, _unset_nested
    state = copy.deepcopy(document if document is not None else (old if isinstance(old, dict) else {}))
    for key, value in sets.items():
        _set_nested(state, key, copy.deepcopy(value))
    for key in unsets:
        _unset_nested(state, key)
    return state


def _protected_paths(old: Any) -> list[tuple[str, ...]]:
    from hermes_cli.config import _split_key_path
    listed = ((old or {}).get("security") or {}).get("protected_config_keys") if isinstance(old, dict) else None
    keys = [k for k in (listed if isinstance(listed, list) else []) if isinstance(k, str) and k.strip()]
    return [tuple(_split_key_path(k.strip())) for k in (PROTECTED_KEYS_KEY, *keys)]


def _is_protected(path: tuple[str, ...], protected: list[tuple[str, ...]]) -> bool:
    return any(path[:len(p)] == p or p[:len(path)] == path for p in protected)


def _render(dotted: str, value: Any) -> Any:
    if value is _MISSING:
        return "<unset>"
    from hermes_cli.config import _ENV_PLACEHOLDER_RE, _is_secret_config_key
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    if _is_secret_config_key(dotted) and value not in (None, "") and not _ENV_PLACEHOLDER_RE.match(text):
        from agent.redact import mask_secret
        return mask_secret(text, head=6, tail=4, floor=18)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    from agent.redact import redact_sensitive_text
    return redact_sensitive_text(text, force=True)


def _actor() -> dict[str, Any]:
    launched = launch_session_env()
    try:
        from gateway.session_context import get_session_env
        session_id = get_session_env("HERMES_SESSION_ID") or ""
        platform = get_session_env("HERMES_SESSION_PLATFORM") or ""
    except ImportError:  # a PM/bootstrap closure without the gateway package
        session_id, platform = os.environ.get("HERMES_SESSION_ID", ""), ""
    argv = [Path(sys.argv[0]).name if sys.argv else "", *sys.argv[1:3]]  # command words, never values
    return {
        "session_id": session_id or launched.get("HERMES_SESSION_ID", ""),
        "platform": platform,
        "kanban_task": os.environ.get("HERMES_KANBAN_TASK") or launched.get("HERMES_KANBAN_TASK", ""),
        "agent_session": bool(launched),
        "user_intent": _USER_INTENT.get(),
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "command": " ".join(a for a in argv if a),
    }


def _append(home: Path, records: list[dict]) -> None:
    try:
        from hermes_constants import mkdir_under_hermes_home
        log_dir = mkdir_under_hermes_home(home / "logs")
        fd = os.open(log_dir / AUDIT_LOG_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in records))
    except Exception:  # the audit trail must never block the user's write; say so loudly
        logger.warning("config audit: could not append to %s/logs/%s", home, AUDIT_LOG_NAME, exc_info=True)


def _records(config_path: Path, diffs, outcome: str, actor: dict) -> list[dict]:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    records = [{"ts": stamp, "outcome": outcome, "key": ".".join(path), "old": _render(".".join(path), old),
                "new": _render(".".join(path), new), "file": str(config_path), **actor}
               for path, old, new in diffs[:_MAX_LINES_PER_WRITE]]
    if len(diffs) > _MAX_LINES_PER_WRITE:
        records.append({"ts": stamp, "outcome": outcome, "key": "*", "file": str(config_path),
                        "omitted_changes": len(diffs) - _MAX_LINES_PER_WRITE, **actor})
    return records


def audited_write(config_path, changes, read_old: Callable[[], Any], write: Callable[[], None]) -> None:
    """Refuse an agent's unflagged change to a protected key, run *write*, then log what changed."""
    path = Path(config_path)
    if path.name != "config.yaml":  # an explicit non-config file (import source, fixture)
        write()
        return
    old = read_old()
    try:
        new = _predict(old, changes.document, changes.set, tuple(changes.unset))
        diffs = changed_leaves(old, new)
    except (ValueError, TypeError, KeyError, IndexError):
        # A path _set_nested cannot model: audit the requested keys as given.
        from hermes_cli.config import _split_key_path
        diffs = [(tuple(_split_key_path(k)), _MISSING, v) for k, v in changes.set.items()]
        diffs += [(tuple(_split_key_path(k)), _MISSING, _MISSING) for k in changes.unset]
    actor = _actor()
    if actor["agent_session"] and not actor["user_intent"]:
        protected = _protected_paths(old)
        blocked = [d for d in diffs if _is_protected(d[0], protected)]
        if blocked:
            _append(path.parent, _records(path, blocked, "refused", actor))
            from hermes_cli.config_backend import ConfigWriteError
            keys = ", ".join(".".join(d[0]) for d in blocked[:5])
            raise ConfigWriteError(
                f"{keys} is protected ({PROTECTED_KEYS_KEY}); an agent session cannot change it "
                "unless the user explicitly asked for this change. Nothing was written. If they did, "
                "rerun with --user-intent.", code="config_key_protected")
    write()
    if diffs:
        _append(path.parent, _records(path, diffs, "written", actor))
