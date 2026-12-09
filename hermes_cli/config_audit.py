"""Audit trail and protected keys for every write to a profile's ``config.yaml``.

Every user-layer write funnels through :mod:`hermes_cli.config_backend` (``write_config_document``,
``write_config_keys``, ``write_changes``), so this is the one place that sees them all: ``hermes
config set`` / ``unset``, ``save_config``, migrations, ``/focus``, ``/verbose``, the TUI and the
dashboard. Each changed leaf, read back from the store after the write, becomes one JSON line in
``<home>/logs/config-audit.log`` naming the key, old and new value (credential-shaped keys masked at
any depth), the writer's session and process, and the time. A write that changed nothing still gets
one line. Without it a setting that flips leaves no record of who flipped it.

``security.protected_config_keys`` lists dotted keys (or sections, ``*`` matching one segment) an
agent session may not change unless the write carries explicit user intent (``hermes config set
--user-intent``, or :func:`user_intent` in-process). The list itself is always protected. The read,
the check, the write and the read-back run under one cross-process lock (``<home>/.config-write.lock``,
beside ``config.yaml`` so an unwritable ``logs`` never blocks a write), so a protection added by
another process between them is never bypassed. ``hermes config set``/``unset`` hold that lock from
the check of every destination the command writes (``.env`` under its stored name, mirrored terminal
variables) through the command's last store write, via :func:`run_with_user_intent`. Writes Hermes
does not perform itself, the user's editor (``hermes config edit``) and the template seed, go
through :func:`audited_external_edit`.

An agent session is a process launched inside one: ``hermes_cli`` snapshots the session markers it
inherited at import (``hermes_cli._LAUNCH_SESSION_ENV``), which is how a terminal-tool ``hermes
config set`` or ``python -c`` is recognised. A long-lived host (gateway, TUI, interactive CLI)
binds sessions only after start, so its own writes, including the user's slash commands, are
audited but not refused.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import io
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

logger = logging.getLogger(__name__)

AUDIT_LOG_NAME = "config-audit.log"
CONFIG_NAME = "config.yaml"
LOCK_NAME = ".config-write.lock"
PROTECTED_KEYS_KEY = "security.protected_config_keys"
_LOCK_TIMEOUT_SECONDS = 15.0
# Command words recorded verbatim; anything else on argv (a script's flags and values) is dropped.
_TOP_COMMANDS = frozenset({
    "acp", "chat", "config", "cron", "dashboard", "gateway", "kanban", "migrate", "model",
    "profile", "serve", "setup", "tools", "tui", "update"})
_CONFIG_COMMANDS = frozenset({"check", "edit", "migrate", "set", "unset"})
_MISSING = object()

_USER_INTENT: contextvars.ContextVar[bool] = contextvars.ContextVar("config_write_user_intent", default=False)
_LOCK_HOLD = threading.local()

KeyPath = tuple[str, ...]
Diff = tuple[KeyPath, Any, Any]


@contextlib.contextmanager
def user_intent(enabled: bool = True) -> Iterator[None]:
    """Mark writes in the block as explicitly requested by the user (``--user-intent``)."""
    token = _USER_INTENT.set(bool(enabled) or _USER_INTENT.get())
    try:
        yield
    finally:
        _USER_INTENT.reset(token)


def run_with_user_intent(handler: Callable[[Any], Any], args: Any) -> Any:
    """``hermes config set|unset|edit`` dispatch: ``--user-intent`` covers this command's writes
    only. ``set``/``unset`` hold the profile's write lock from the protected-key check through the
    command's last store write, so no store (``.env`` included) changes after a policy it was not
    checked against; ``edit`` cannot hold it while the editor is open (see audited_external_edit)."""
    from hermes_cli.config_backend import ConfigWriteError
    action, key = getattr(args, "config_command", None), getattr(args, "key", None)
    try:
        with user_intent(bool(getattr(args, "user_intent", False))):
            if action not in ("set", "unset"):
                return handler(args)
            from hermes_cli.config import get_config_path
            with _write_lock(Path(get_config_path()).parent):
                if isinstance(key, str) and key.strip():
                    refuse_protected_request(key, action, getattr(args, "value", _MISSING))
                return handler(args)
    except ConfigWriteError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)


def launch_session_env() -> dict[str, str]:
    """Agent-session markers this process inherited at start (empty for a host or a user shell)."""
    import hermes_cli
    return dict(getattr(hermes_cli, "_LAUNCH_SESSION_ENV", {}) or {})


def _flatten(value: Any, prefix: KeyPath = ()) -> dict[KeyPath, Any]:
    if isinstance(value, Mapping) and value:
        out: dict[KeyPath, Any] = {}
        for key, child in value.items():
            out.update(_flatten(child, (*prefix, str(key))))
        return out
    return {prefix: value} if prefix else {}


def _typed(value: Any) -> Any:
    """A comparison key where ``True`` and ``1`` differ, as they do to YAML readers and the file
    writer (``utils.atomic_roundtrip_yaml_save``); ``1`` and ``1.0`` stay equal, as there."""
    if isinstance(value, Mapping):
        return ("map", frozenset((str(k), _typed(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return ("seq", tuple(_typed(v) for v in value))
    if isinstance(value, bool):
        return ("bool", value)
    try:
        hash(value)
    except TypeError:
        return ("repr", repr(value))
    return ("value", value)


def _same(a: Any, b: Any) -> bool:
    if a is _MISSING or b is _MISSING:
        return a is b
    return _typed(a) == _typed(b)


def changed_leaves(old: Any, new: Any) -> list[Diff]:
    """``(path, old, new)`` for every leaf that differs; a missing side is ``_MISSING``."""
    before, after = _flatten(old or {}), _flatten(new or {})
    paths = sorted(set(before) | set(after))
    return [(p, before.get(p, _MISSING), after.get(p, _MISSING)) for p in paths
            if not _same(before.get(p, _MISSING), after.get(p, _MISSING))]


def _at(doc: Any, path: KeyPath) -> Any:
    current = doc
    for seg in path:
        if not isinstance(current, Mapping):
            return _MISSING
        match = [k for k in current if str(k) == seg]
        if not match:
            return _MISSING
        current = current[match[0]]
    return current


def _predict(old: Any, document: Any, sets: Mapping[str, Any], unsets: tuple[str, ...]) -> dict:
    """The document the file backend leaves: a keyed set of ``None`` deletes the key
    (``atomic_roundtrip_yaml_update``)."""
    from hermes_cli.config import _set_nested, _unset_nested
    state = copy.deepcopy(document if document is not None else (old if isinstance(old, dict) else {}))
    for key, value in sets.items():
        if value is None:
            _unset_nested(state, key)
        else:
            _set_nested(state, key, copy.deepcopy(value))
    for key in unsets:
        _unset_nested(state, key)
    return state


def _touched(old: Any, changes: Any) -> list[Diff]:
    """Every path the write may change: the predicted diff plus each requested key, so a backend
    whose keyed semantics differ from the prediction (an explicit null) is still covered."""
    from hermes_cli.config import _split_key_path
    try:
        diffs = changed_leaves(old, _predict(old, changes.document, changes.set, tuple(changes.unset)))
    except (ValueError, TypeError, KeyError, IndexError):  # a path _set_nested cannot model
        diffs = []
    seen = {d[0] for d in diffs}
    for key in (*changes.set, *changes.unset):
        path = tuple(_split_key_path(key))
        if path not in seen:
            seen.add(path)
            value = changes.set[key] if key in changes.set else None
            diffs.append((path, _at(old, path), _MISSING if value is None else value))
    return diffs


def _protected_paths(old: Any) -> list[KeyPath]:
    from hermes_cli.config import _split_key_path
    listed = ((old or {}).get("security") or {}).get("protected_config_keys") if isinstance(old, dict) else None
    keys = [k for k in (listed if isinstance(listed, list) else []) if isinstance(k, str) and k.strip()]
    return [tuple(_split_key_path(_canonical_env_name(k.strip()))) for k in (PROTECTED_KEYS_KEY, *keys)]


def _canonical_env_name(key: str) -> str:
    """The name a ``.env``-routed key is stored under: ``config set`` upper-cases credential and
    env-setting names typed in any case, so a protection is matched the same way."""
    from hermes_cli.config import _is_env_config_key
    from hermes_cli.config_env_routing import is_env_setting_key
    return key.upper() if _is_env_config_key(key) or is_env_setting_key(key) else key


def _segments_match(a: KeyPath, b: KeyPath) -> bool:
    return all(x == y or "*" in (x, y) for x, y in zip(a, b))


def _is_protected(path: KeyPath, protected: list[KeyPath]) -> bool:
    """A change at, under or above a listed key; ``*`` matches one segment
    (``display.platforms.*.tool_progress`` covers every platform)."""
    return any(_segments_match(path, p) for p in protected)


# Credential aliases the secret classifier does not recognize by name: ``model.api`` is the legacy
# spelling of ``model.api_key`` (credential_lifecycle rotates both). ``api`` under any other section
# means a base URL, so the alias is the whole path.
_SECRET_PATHS = (("model", "api"),)


def _secret_path(dotted: str) -> bool:
    """Whether any segment of *dotted* names a credential, or the path is a known credential alias:
    everything under ``token:`` is one, whatever its child keys are called (``token.primary``)."""
    from hermes_cli.config import _is_secret_config_key
    parts = dotted.split(".")
    return (tuple(parts) in _SECRET_PATHS
            or any(_is_secret_config_key(".".join(parts[:i])) for i in range(1, len(parts) + 1)))


def _render(dotted: str, value: Any, secret: bool = False) -> Any:
    """*value* safe to log: mappings and lists are walked so everything at or under a
    credential-shaped key is masked at any depth (numbers included), and every other string goes
    through the secret redactor."""
    if value is _MISSING:
        return "<unset>"
    secret = secret or _secret_path(dotted)
    if isinstance(value, Mapping):
        return {str(k): _render(f"{dotted}.{k}", v, secret) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_render(dotted, v, secret) for v in value]
    from hermes_cli.config import _ENV_PLACEHOLDER_RE
    placeholder = isinstance(value, str) and _ENV_PLACEHOLDER_RE.match(value)
    if secret and value is not None and value != "" and not placeholder:
        from agent.redact import mask_secret
        return mask_secret(str(value), head=6, tail=4, floor=18)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    from agent.redact import redact_sensitive_text
    return redact_sensitive_text(str(value), force=True)


def _command_words() -> str:
    """The executable and recognised command names only: argv after them can hold values."""
    argv = list(sys.argv) if sys.argv else []
    words = [Path(argv[0]).name] if argv else []
    if len(argv) > 1 and argv[1] in _TOP_COMMANDS:
        words.append(argv[1])
        if argv[1] == "config" and len(argv) > 2 and argv[2] in _CONFIG_COMMANDS:
            words.append(argv[2])
    return " ".join(w for w in words if w)


def _actor() -> dict[str, Any]:
    launched = launch_session_env()
    try:
        from gateway.session_context import get_session_env
        session_id = get_session_env("HERMES_SESSION_ID") or ""
        platform = get_session_env("HERMES_SESSION_PLATFORM") or ""
    except ImportError:  # a PM/bootstrap closure without the gateway package
        session_id, platform = os.environ.get("HERMES_SESSION_ID", ""), ""
    return {
        "session_id": session_id or launched.get("HERMES_SESSION_ID", ""),
        "platform": platform,
        "kanban_task": os.environ.get("HERMES_KANBAN_TASK") or launched.get("HERMES_KANBAN_TASK", ""),
        "agent_session": bool(launched),
        "user_intent": _USER_INTENT.get(),
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "command": _command_words(),
    }


def _emit(config_path: Path, build: Callable[[], list[dict]]) -> None:
    """Build and append audit lines; any failure is a warning, never the writer's error."""
    try:
        records = build()
        text = "".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in records).encode()
        # Every append (written or refused) holds the profile's write lock, so lines never interleave.
        with _write_lock(config_path.parent):
            from hermes_constants import mkdir_under_hermes_home
            log_dir = mkdir_under_hermes_home(config_path.parent / "logs")
            fd = os.open(log_dir / AUDIT_LOG_NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                view = memoryview(text)
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
    except Exception:  # the audit trail must never block or fail the user's write; say so loudly
        logger.warning("config audit: could not record a write to %s", config_path, exc_info=True)


def _records(config_path: Path, diffs: list[Diff], outcome: str, actor: dict,
             requested: tuple[KeyPath, ...] = (), now: Any = None) -> list[dict]:
    """One line per changed leaf; with none, one ``no_change`` line per *requested* key (its value
    in *now* as both old and new), or a single keyless line for a whole-document write."""
    try:
        from hermes_cli.config_backend import pinned_keys
        pinned = pinned_keys()
    except ImportError:
        pinned = ()
    if not requested and pinned:
        requested = tuple(tuple(key.split(".")) for key in pinned)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    no_change = {} if diffs else {"no_change": True}
    if not diffs:
        if not requested:
            return [{"ts": stamp, "outcome": outcome, "key": "", **no_change, "file": str(config_path), **actor}]
        diffs = [(path, _at(now, path), _at(now, path)) for path in requested]
    return [{"ts": stamp, "outcome": outcome, "key": ".".join(path), "old": _render(".".join(path), old),
             "new": _render(".".join(path), new), **no_change, "file": str(config_path), **actor}
            for path, old, new in diffs]


def _refusal(config_path: Path, blocked: list[Diff], actor: dict) -> Exception:
    from hermes_cli.config_backend import ConfigWriteError
    _emit(config_path, lambda: _records(config_path, blocked, "refused", actor))
    keys = ", ".join(dict.fromkeys(".".join(d[0]) for d in blocked[:5]))
    return ConfigWriteError(
        f"{keys} is protected ({PROTECTED_KEYS_KEY}); an agent session cannot change it "
        "unless the user explicitly asked for this change. Nothing was written. If the user "
        "asked for it, rerun the same `hermes config set` or `unset` command with "
        "--user-intent; otherwise leave the setting alone.", code="config_key_protected")


@contextlib.contextmanager
def _write_lock(home: Path) -> Iterator[None]:
    """One writer per profile across processes, re-entrant within a thread."""
    held = _LOCK_HOLD.__dict__.setdefault("homes", {})
    key = str(home)
    if held.get(key):
        held[key] += 1
        try:
            yield
        finally:
            held[key] -= 1
        return
    from hermes_constants import mkdir_under_hermes_home
    from pm.filesystem import lock_path
    fd = lock_path(mkdir_under_hermes_home(home) / LOCK_NAME, timeout=_LOCK_TIMEOUT_SECONDS)
    if fd is None:
        from hermes_cli.config_backend import ConfigWriteError
        raise ConfigWriteError(
            f"{home / 'config.yaml'} is being written by another process; nothing was written. "
            "Retry the command.", code="config_write_busy")
    held[key] = 1
    try:
        yield
    finally:
        held.pop(key, None)
        os.close(fd)


def _destinations(key: str) -> list[str]:
    """Every name ``config set``/``unset`` of *key* writes: the canonical display path, the key as
    typed, its legacy alias, the ``.env`` name it is stored under, and a mirrored terminal variable."""
    from hermes_cli.config import (
        _legacy_gateway_platforms_key, _redirect_platform_display_key, terminal_config_env_var_for_key)
    from hermes_cli.left_core_migration import LEFT_CORE_TERMINAL_KEYS
    canonical = _redirect_platform_display_key(key)[0]
    mirrored = terminal_config_env_var_for_key(canonical) or LEFT_CORE_TERMINAL_KEYS.get(canonical)
    # ``model.api`` is the legacy alias credential_lifecycle rotates alongside ``model.api_key``.
    names = (canonical, key, _legacy_gateway_platforms_key(key), _canonical_env_name(key), mirrored,
             *(("model.api",) if canonical == "model.api_key" else ()))
    return list(dict.fromkeys(n for n in names if n))


def refuse_protected_request(key: str, action: str, value: Any = _MISSING) -> None:
    """``hermes config set``/``unset`` from an agent session: refuse a protected key before any
    store is touched (a credential routed to ``.env``, a mirrored terminal variable)."""
    actor = _actor()
    if not actor["agent_session"] or actor["user_intent"]:
        return
    from hermes_cli.config import _redirect_platform_display_key, _split_key_path, get_config_path
    from hermes_cli.config_backend import ConfigWriteError, read_config_doc
    config_path = Path(get_config_path())
    try:
        old = read_config_doc(config_path) or {}
    except FileNotFoundError:
        old = {}
    except OSError as exc:
        raise ConfigWriteError(f"{config_path} could not be read before writing: {exc}") from exc
    protected = _protected_paths(old)
    paths = [tuple(_split_key_path(k)) for k in _destinations(key)]
    if action == "set" and isinstance(value, str) and "." in key:
        from hermes_cli.config import _coerce_config_set_value
        # The logged value as set_config_value would store it; a malformed literal is its error.
        with contextlib.suppress(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            value = _coerce_config_set_value(_redirect_platform_display_key(key)[0], value)
    blocked = [(p, _at(old, p), value if action == "set" else _MISSING)
               for p in paths if _is_protected(p, protected)]
    if blocked:
        raise _refusal(config_path, blocked, actor)


def _audited_target(config_path) -> Path | None:
    """The profile ``config.yaml`` a write lands in, or None for any other file (an import source,
    a fixture). A differently named link to a ``config.yaml`` is that file, so it is audited and
    locked where the real file lives; Hermes reads no other file name as its config."""
    path = Path(config_path)
    if path.name == CONFIG_NAME:
        return path
    with contextlib.suppress(OSError, RuntimeError):  # a symlink loop is not a config file
        real = path.resolve()
        return real if real.name == CONFIG_NAME else None
    return None


@contextlib.contextmanager
def write_span(config_path) -> Iterator[None]:
    """Hold the profile's write lock across a caller's own read, validate and write, so the state it
    validated is the state the audited write replaces (re-entrant with :func:`audited_write`)."""
    path = _audited_target(config_path)
    if path is None:
        yield
        return
    with _write_lock(path.parent):
        yield


def audited_write(config_path, changes, read_old: Callable[[], Any], write: Callable[[], None]) -> None:
    """Under the profile's write lock: read, refuse an agent's unflagged change to a protected
    key, write, then log what the store actually holds now."""
    path = _audited_target(config_path)
    if path is None:
        write()
        return
    with _write_lock(path.parent):
        old = read_old()
        actor = _actor()
        if actor["agent_session"] and not actor["user_intent"]:
            protected = _protected_paths(old)
            blocked = [d for d in _touched(old, changes) if _is_protected(d[0], protected)]
            if blocked:
                raise _refusal(path, blocked, actor)
        from hermes_cli.config import _split_key_path
        requested = tuple(tuple(_split_key_path(k)) for k in (*changes.set, *changes.unset))
        try:
            write()
        except BaseException:
            # A grouped keyed write commits key by key: record whatever did land before the error.
            _emit(path, lambda: _records(path, changed_leaves(old, read_old()), "failed", actor))
            raise

        def build() -> list[dict]:
            now = read_old()
            return _records(path, changed_leaves(old, now), "written", actor, requested, now)
        _emit(path, build)


def _commit_external(path: Path, before: Any, undo: Callable[[], Any]) -> None:
    """Check and log a change Hermes did not make key by key (a template copy, an editor repair),
    already on disk, under the lock the caller holds: an agent's unflagged change to a protected
    key is undone and refused like a keyed write, anything else is logged."""
    from hermes_cli.config_backend import read_config_doc
    try:
        after = read_config_doc(path) or {}
    except FileNotFoundError:
        after = {}
    diffs, actor = changed_leaves(before or {}, after), _actor()
    if actor["agent_session"] and not actor["user_intent"]:
        protected = _protected_paths(before)
        blocked = [d for d in diffs if _is_protected(d[0], protected)]
        if blocked:
            undo()
            raise _refusal(path, blocked, actor)
    _emit(path, lambda: _records(path, diffs, "written", actor))


def audited_seed(config_path: Path, seed: Callable[[], bool]) -> bool:
    """Run a template seed under the profile lock, then check and audit a newly copied template.
    The fallback seed uses the normal config writer, which audits itself through the re-entrant
    lock; a template copy does not, so its parsed leaves are checked before anyone can read them."""
    path = Path(config_path)
    with _write_lock(path.parent):
        created = seed()
        if created:
            _commit_external(path, {}, lambda: path.unlink(missing_ok=True))
        return created


def edit_with_audit(config_path, editor: str) -> None:
    """``hermes config edit``: refuse an agent session without declared user intent, open the
    user's editor, then log what it changed."""
    import subprocess
    from hermes_cli.config import _exit_invalid
    from hermes_cli.config_backend import ConfigWriteError
    try:
        # health: allow HX006 -- interactive child: the user's editor runs until they save and quit
        audited_external_edit(
            config_path,
            # health: allow HX006 -- interactive editor intentionally runs until the user exits
            lambda edited_path: subprocess.run([editor, str(edited_path)], check=False, timeout=86400),
        )
    except ConfigWriteError as exc:
        _exit_invalid(f"Error: {exc}")


def _refuse_agent_edit(config_path) -> None:
    """An editor's change cannot be checked key by key, so an agent session declares intent first."""
    from hermes_cli.config_backend import ConfigWriteError
    path = Path(config_path)
    actor = _actor()
    if not (actor["agent_session"] and not actor["user_intent"]):
        return
    # Refused before the editor opens: nothing was attempted yet, so the line names no key or value.
    _emit(path, lambda: [{"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "outcome": "refused", "key": "",
                          "file": str(path), **actor}])
    raise ConfigWriteError(
        f"An agent session cannot edit {path} wholesale; its protected keys could not be checked. "
        "Nothing was written. Use `hermes config set` or `unset` for each key, or, if the user "
        "explicitly asked for this edit, rerun it with --user-intent.", code="config_key_protected")


def audited_external_edit(config_path, edit: Callable[[Path], Any]) -> Any:
    """``hermes config edit``: the user edits a copy, then the result is committed through the
    locked backend against the file as it was when the editor opened. A concurrent write is not
    overwritten, and a file that does not parse is repaired rather than refused."""
    import shutil
    import tempfile
    from ruamel.yaml.error import YAMLError
    from hermes_cli.config_backend import ConfigWriteError, read_config_doc
    from hermes_yaml import safe_load
    from utils import atomic_write_text
    path = Path(config_path)
    _refuse_agent_edit(path)
    try:
        before_bytes = path.read_bytes()  # config-reader: ok — file tooling, edit_config gates on supports_file_tooling()
    except FileNotFoundError:
        before_bytes = None
    try:
        before = read_config_doc(path) or {}
        unparseable = False
    except FileNotFoundError:
        before, unparseable = {}, False
    except (OSError, UnicodeError, ValueError, TypeError, YAMLError):
        before, unparseable = {}, True
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch) / path.name
        if path.exists():  # config-reader: ok — file tooling, edit_config gates on supports_file_tooling()
            shutil.copy2(path, copy)  # config-reader: ok — file tooling, edit_config gates on supports_file_tooling()
        else:
            copy.write_text("", encoding="utf-8")
        result = edit(copy)
        try:
            edited_text = copy.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            raise ConfigWriteError(
                f"Could not read the edited {path}: {exc}; nothing was written.",
                code="config_invalid",
            ) from exc
    try:
        edited = safe_load(edited_text)
        edited_parseable = True
    except (OSError, UnicodeError, ValueError, TypeError, YAMLError):
        edited = None
        edited_parseable = False
    if not unparseable and (not edited_parseable or not isinstance(edited, dict)):
        raise ConfigWriteError(
            f"{path} must contain a YAML mapping; nothing was written.", code="config_invalid")
    with _write_lock(path.parent):
        try:
            current_bytes = path.read_bytes()  # config-reader: ok — file tooling, edit_config gates on supports_file_tooling()
        except FileNotFoundError:
            current_bytes = None
        if current_bytes != before_bytes:
            raise ConfigWriteError(
                f"{path} changed while the editor was open; nothing was written. Reopen the editor "
                "to edit the current file.", code="config_write_busy")
        if unparseable:
            atomic_write_text(path, edited_text, encoding="utf-8", preserve_mode=True)  # config-reader: ok — file tooling, edit_config gates on supports_file_tooling()
            _commit_external(path, before, lambda: path.write_bytes(before_bytes or b""))  # config-reader: ok — file tooling, edit_config gates on supports_file_tooling()
            return result
        from typing import cast
        from hermes_cli.config import atomic_config_replace
        atomic_config_replace(path, cast(dict[str, Any], edited))
    return result
