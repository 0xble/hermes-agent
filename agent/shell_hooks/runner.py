"""One hook run: the callback ``invoke_hook()`` calls per firing, and the failure semantics that turn
a run of ``spawn.spawn_hook`` into the hook's contribution."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from typing import Any, Callable, Optional

from agent.shell_hooks.rewake import WAKE_EXIT_CODE, start, wake_output
from agent.shell_hooks.spawn import spawn_hook
from agent.shell_hooks.spec import _BLOCKING_EVENTS, _TOOL_EVENTS, MAX_TIMEOUT_SECONDS, ShellHookSpec
from agent.shell_hooks.wire import _DEFAULT_BLOCK_MESSAGE, _is_json_object, _parse_response, _serialize_payload

logger = logging.getLogger(__name__)

# Exit code that signals "block this action" independent of stdout (Claude Code / Cursor).
BLOCK_EXIT_CODE = 2

_STDERR_MESSAGE_LIMIT = 400


# Fail-open hooks that repeatedly time out or fail to spawn are temporarily suppressed so a
# broken observer cannot consume the full subprocess timeout on every agent event. The first
# failure waits 60s, then the window doubles up to 15 minutes; any completed subprocess resets it.
_SHELL_HOOK_BACKOFF_BASE_SECONDS = 60.0
_SHELL_HOOK_BACKOFF_MAX_SECONDS = 15 * 60.0
# 2**10 * 60s is far past the cap; bounding the exponent keeps the float math finite forever.
_SHELL_HOOK_BACKOFF_MAX_EXPONENT = 10
# Tests replace this indirection with a deterministic clock without changing subprocess timing.
_monotonic = time.monotonic
# (home, event, matcher, command) -> (consecutive failures, suppressed-until monotonic timestamp).
_shell_hook_backoff: dict[tuple[str, str, Optional[str], str], tuple[int, float]] = {}
_shell_hook_backoff_lock = threading.Lock()


def _shell_hook_key(spec: ShellHookSpec) -> tuple[str, str, Optional[str], str]:
    """Backoff identity matches registration identity, so one failing hook never silences a
    sibling with the same command under another matcher or profile."""
    return spec.home, spec.event, spec.matcher, spec.command


def shell_hook_should_skip(spec: ShellHookSpec) -> bool:
    """Return whether a shell callback can be skipped before its worker/subprocess is started."""
    missing = spec.missing_required_env()
    if missing:
        logger.debug(
            "shell hook skipped (event=%s command=%s): missing required env %s",
            spec.event, spec.command, ", ".join(missing),
        )
        return True
    if spec.fail_closed:
        return False
    now = _monotonic()
    with _shell_hook_backoff_lock:
        state = _shell_hook_backoff.get(_shell_hook_key(spec))
        if state is None or state[1] <= now:
            return False
        remaining = state[1] - now
    logger.debug(
        "shell hook skipped during backoff (event=%s command=%s remaining=%.1fs)",
        spec.event, spec.command, remaining,
    )
    return True


def _record_shell_hook_failure(spec: ShellHookSpec, reason: str) -> None:
    """Start or extend a fail-open cooldown after a subprocess timeout/spawn failure."""
    if spec.fail_closed:
        return
    now = _monotonic()
    with _shell_hook_backoff_lock:
        key = _shell_hook_key(spec)
        failures, suppressed_until = _shell_hook_backoff.get(key, (0, 0.0))
        # A concurrent worker may have failed after another worker already started this window.
        if suppressed_until > now:
            return
        delay = min(_SHELL_HOOK_BACKOFF_BASE_SECONDS * (2 ** min(failures, _SHELL_HOOK_BACKOFF_MAX_EXPONENT)),
                    _SHELL_HOOK_BACKOFF_MAX_SECONDS)
        # Saturate the streak too, so a hook failing for weeks never grows an unbounded counter.
        _shell_hook_backoff[key] = (min(failures + 1, _SHELL_HOOK_BACKOFF_MAX_EXPONENT), now + delay)
    logger.warning(
        "shell hook entering fail-open backoff for %.0fs (event=%s command=%s; %s)",
        delay, spec.event, spec.command, reason,
    )


def _reset_shell_hook_backoff(spec: ShellHookSpec) -> None:
    if spec.fail_closed:
        return
    with _shell_hook_backoff_lock:
        _shell_hook_backoff.pop(_shell_hook_key(spec), None)


def _make_callback(spec: ShellHookSpec) -> Callable[..., Optional[dict[str, Any]]]:
    """Build the closure that ``invoke_hook()`` will call per firing."""

    def _callback(**kwargs: Any) -> Optional[dict[str, Any]]:
        from agent.safe_worker_policy import safe_worker_enabled
        from tools.context import host_feature_enabled

        # A hosted scope's events carry the tenant's payload; a shell hook is a process on this host.
        if safe_worker_enabled() or not host_feature_enabled("shell_hooks"):
            return None
        if spec.event in _TOOL_EVENTS and not spec.matches_tool(kwargs.get("tool_name")):
            return None
        if shell_hook_should_skip(spec):
            return None
        if spec.async_rewake:  # never waits, never directs: the event goes on at once
            start(spec, getattr(_callback, "shell_hook_key", None), kwargs, _serialize_payload(spec.event, kwargs))
            return None
        result = spawn_hook(spec, _serialize_payload(spec.event, kwargs))
        if result["error"] or result["timed_out"]:
            _record_shell_hook_failure(spec, result["error"] or f"timed out after {spec.timeout}s")
        else:
            _reset_shell_hook_backoff(spec)
        return _evaluate_result(spec, result)

    _callback.__name__ = _callback.__qualname__ = f"shell_hook[{spec.event}:{spec.command}]"
    _callback.hermes_shell_hook_spec = spec
    return _callback


def _fail_closed_block(spec: ShellHookSpec, reason: str) -> dict[str, Any]:
    return {"action": "block", "message": f"hook {spec.command} failed closed: {reason}"}


def _evaluate_result(
    spec: ShellHookSpec, r: dict[str, Any],
) -> Optional[dict[str, Any]]:
    """Turn a :func:`spawn.spawn_hook` diagnostic dict into the hook's contribution.

    Single place that encodes the failure semantics:

    * spawn error / timeout — fail open (log + ``None``) unless the spec
      is ``fail_closed`` on a blocking-capable event, in which case a
      canonical block shape is returned;
    * exit code 2 on a blocking-capable event — block, with the message
      taken from stdout block JSON, then stderr, then a default
      (Claude-Code / Cursor compatible);
    * other non-zero exits — warn, then parse stdout normally; a
      ``fail_closed`` hook blocks if no directive was produced;
    * non-JSON / unparseable stdout on a ``fail_closed`` blocking hook —
      block instead of silently contributing nothing.

    Shared by the live callback path (:func:`_make_callback`) and the CLI
    test helper (:func:`run_once`) so ``hermes hooks test`` reflects
    production behaviour exactly.
    """
    blocking_event = spec.event in _BLOCKING_EVENTS
    fail_closed = spec.fail_closed and blocking_event
    if r["error"]:
        logger.warning("shell hook failed (event=%s command=%s): %s", spec.event, spec.command, r["error"])
    elif r["timed_out"]:
        logger.warning("shell hook timed out after %.2fs (event=%s command=%s)", r["elapsed_seconds"], spec.event, spec.command)
    if r["error"] or r["timed_out"]:
        return _fail_closed_block(spec, r["error"] or f"timed out after {spec.timeout}s") if fail_closed else None
    stderr = r["stderr"].strip()
    if stderr:
        logger.debug("shell hook stderr (event=%s command=%s): %s", spec.event, spec.command, stderr[:_STDERR_MESSAGE_LIMIT])
    if r["returncode"] == BLOCK_EXIT_CODE and blocking_event:
        parsed = _parse_response(spec.event, r["stdout"])
        if isinstance(parsed, dict) and parsed.get("action") == "block":
            return parsed
        message = stderr[:_STDERR_MESSAGE_LIMIT] or _DEFAULT_BLOCK_MESSAGE
        logger.info("shell hook exited %d — blocking (event=%s command=%s): %s", BLOCK_EXIT_CODE, spec.event, spec.command, message)
        return {"action": "block", "message": message}
    # Other non-zero exits: still parse stdout so exit-code failures can carry a block directive.
    if r["returncode"] != 0:
        logger.warning("shell hook exited %d (event=%s command=%s); stderr=%s",
                       r["returncode"], spec.event, spec.command, stderr[:_STDERR_MESSAGE_LIMIT])
    stdout = (r["stdout"] or "").strip()
    parsed = _parse_response(spec.event, stdout)
    if parsed is None and fail_closed and r["returncode"] != 0:
        return _fail_closed_block(
            spec, f"hook exited {r['returncode']} with no directive",
        )

    if parsed is None and fail_closed and stdout and not _is_json_object(stdout):
        # The hook produced output we could not turn into a directive.
        # A fail-closed gate must not silently allow the action on
        # garbage output (e.g. a stack trace on stdout).
        return _fail_closed_block(spec, "unparseable stdout (expected a JSON object)")
    return parsed


def run_once(spec: ShellHookSpec, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Fire one hook with a synthetic payload (``hermes hooks test`` / doctor) through the production path.
    An ``async_rewake`` hook runs in the foreground here, capped at the synchronous maximum, and reports
    the wake it would deliver."""
    if spec.async_rewake:
        result = spawn_hook(replace(spec, timeout=min(spec.timeout, MAX_TIMEOUT_SECONDS)), _serialize_payload(spec.event, kwargs))
        result["parsed"] = {"wake": wake_output(result) if result["returncode"] == WAKE_EXIT_CODE else None}
        return result
    result = spawn_hook(spec, _serialize_payload(spec.event, kwargs))
    result["parsed"] = _evaluate_result(spec, result)
    return result
