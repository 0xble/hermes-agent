"""Why the gateway restarted: the reason ``hermes gateway restart`` / ``hermes update`` record.

A person or an agent must say why (Brian, 2026-11-29): on a terminal the CLI asks, and an agent
session (a Hermes terminal command, Claude Code) is refused without ``--reason``. Scripts,
installers and the gateway's own spawns are recorded as "no reason given" with their process.

The CLI writes one reason file before any signal, kickstart or bootout. The draining gateway puts
it on its restart card and exit record; the next gateway records it as the prior restart, then
removes it. A restart signal with no fresh file is an unplanned restart, no reason given.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

REASON_RELATIVE = ("state", "gateway.restart-reason.json")
FRESH_SECONDS = 300.0  # the CLI writes it seconds before its signal; update refreshes it at the fleet restart
MAX_REASON_CHARS = 240
UNPLANNED = "unplanned restart, no reason given"
NO_REASON = "no reason given"
# Set in commands an agent runs: the Hermes terminal tool, Claude Code.
AGENT_ENV = ("HERMES_SESSION_KEY", "HERMES_SESSION_ID", "CLAUDECODE")


class ReasonRequired(SystemExit):
    """Refusal for an agent invocation without ``--reason`` (exit status 2)."""

    def __init__(self, verb: str):
        sys.stderr.write(
            f'hermes {verb} needs --reason "why" when an agent runs it: the reason is shown on the '
            "restart card and kept in the gateway lifecycle record.\n")
        super().__init__(2)


def _home(home: Optional[Path]) -> Path:
    if home is not None:
        return Path(home)
    from hermes_constants import get_default_hermes_root  # one host gateway serves every profile
    return get_default_hermes_root()


def reason_path(home: Optional[Path] = None) -> Path:
    return _home(home).joinpath(*REASON_RELATIVE)


def _clean(reason: Any) -> str:
    text = " ".join(str(reason or "").split())
    return text[:MAX_REASON_CHARS]


def requester() -> str:
    """The agent session or topic when known, else the calling process."""
    for name in ("HERMES_RESTART_REQUESTED_BY", "HERMES_SESSION_KEY", "HERMES_SESSION_ID"):
        if value := os.environ.get(name, "").strip():
            return value
    if os.environ.get("CLAUDECODE"):
        return "claude-code"
    try:
        import psutil  # type: ignore
        parent = psutil.Process(os.getppid())
        return f"{parent.name()} (pid {parent.pid})"
    except Exception:  # health: allow BLE001 -- identity is best-effort, never blocks the restart
        return f"pid {os.getppid()}"


def resolve(verb: str, given: Optional[str], *, interactive: Optional[bool] = None) -> str:
    """The reason to record for ``verb``: ``given``, else asked on a terminal, else refused for an
    agent, else "no reason given" for scripts and the gateway's own spawns."""
    # The environment carries a reason across processes (the nightly runner, update's post-swap
    # child) and to CLIs older than --reason, which ignore it instead of rejecting the flag.
    # HERMES_RESTART_EMERGENCY ("outage: …") is the shell-guard daytime override, a reason already.
    if reason := (_clean(given)
                  or _clean(os.environ.get("HERMES_RESTART_REASON"))  # health: allow HX002 -- per-invocation handoff between processes, not a setting
                  or _clean(os.environ.get("HERMES_RESTART_EMERGENCY"))):  # health: allow HX002 -- shell-guard's existing daytime override, read as the reason
        return reason
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if interactive:
        while not (reason := _clean(input(f"Reason for this {verb} (shown on the restart card): "))):
            pass
        return reason
    if any(os.environ.get(name) for name in AGENT_ENV):
        raise ReasonRequired(verb)
    return NO_REASON


def record(reason: str, verb: str, *, home: Optional[Path] = None, by: Optional[str] = None) -> Optional[dict]:
    """Write the reason file the draining gateway reads; never blocks the restart. "No reason
    given" never replaces a fresh real reason: the gateway's detached /restart helper runs the CLI
    after the requester (request-restart, update) already recorded why."""
    path = reason_path(home)
    try:
        from utils import atomic_json_write
        path.parent.mkdir(parents=True, exist_ok=True)
        # The read-then-write runs under a sidecar lock so a concurrent real reason is never lost.
        with open(path.with_name(path.name + ".lock"), "a", encoding="utf-8") as lock:
            _lock_exclusive(lock)
            if (_clean(reason) or NO_REASON) == NO_REASON and (fresh := read(home)) and \
                    _clean(fresh.get("reason")) not in ("", NO_REASON):
                return None
            written = {"reason": _clean(reason) or NO_REASON, "requested_by": by or requester(),
                       "verb": verb, "at": time.time(), "pid": os.getpid()}
            atomic_json_write(path, written, indent=None)
            _WRITTEN[0] = written
            return written
    except Exception:  # health: allow BLE001 -- an unwritable home costs the reason, not the restart
        logging.getLogger(__name__).debug("Could not record the restart reason", exc_info=True)
    return None


def _lock_exclusive(handle) -> None:
    """Block until ``handle`` holds an exclusive lock: ``flock`` on POSIX, ``msvcrt`` on Windows."""
    try:
        import fcntl
    except ImportError:
        import msvcrt
        if handle.seek(0, 2) == 0:  # msvcrt locks a byte range that must exist
            handle.write("\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)  # retries for about 10s
        except OSError:
            pass  # still contended: record unlocked rather than lose the reason
        return
    fcntl.flock(handle, fcntl.LOCK_EX)


def forget(written: Optional[dict], home: Optional[Path] = None) -> None:
    """Remove the reason file if it is still the one ``written`` describes: a refused or failed
    command must not lend its reason to a later, unrelated restart."""
    if not written:
        return
    path = reason_path(home)
    try:
        # Compare and unlink under the writers' lock, so a newer record never goes with it.
        with open(path.with_name(path.name + ".lock"), "a", encoding="utf-8") as lock:
            _lock_exclusive(lock)
            found = read(home)
            if found and found.get("pid") == written.get("pid") and found.get("at") == written.get("at"):
                path.unlink()
    except OSError:
        pass


_WRITTEN: list[Optional[dict]] = [None]


def discard_own(home: Optional[Path] = None) -> None:
    """Remove the reason file only if it is still the exact record this process last wrote
    (pid and timestamp), for a restart that restarts no gateway. A reused pid never matches."""
    forget(_WRITTEN[0], home)


def _guarded(handler, args, written: Optional[dict]):
    """Run ``handler``; drop the reason it was given if the command fails or is refused."""
    try:
        result = handler(args)
    except SystemExit as exc:
        if exc.code not in (None, 0):
            forget(written)
        raise
    except BaseException:
        forget(written)
        raise
    if result is False or (type(result) is int and result != 0):  # an exit status, not 1 == True
        forget(written)
    return result


def read(home: Optional[Path] = None, *, consume: bool = False) -> Optional[dict]:
    """The fresh reason record, or None. ``consume`` removes it (the next gateway's boot)."""
    path = reason_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if consume:
        try:
            path.unlink()
        except OSError:
            pass
    if not isinstance(data, dict) or time.time() - float(data.get("at") or 0) > FRESH_SECONDS:
        return None
    return data


def card_line(record_: Optional[dict]) -> str:
    """``<reason> (requested by X)`` for the restart card and the exit record."""
    if not record_:
        return UNPLANNED
    reason = _clean(record_.get("reason")) or NO_REASON
    by = _clean(record_.get("requested_by"))
    return f"{reason} (requested by {by})" if by else reason


ENV_REASON = "HERMES_RESTART_REASON"
ENV_BY = "HERMES_RESTART_REQUESTED_BY"
# `hermes update` modes that never restart a gateway.
# (`--rollback` restarts the fleet onto the previous release, so it needs a reason too.)
_UPDATE_NO_RESTART = ("check", "plan", "list_venv_holders", "post_swap", "no_gateway_restart",
                      "install_id", "set_channel")


def for_gateway_restart(handler):
    """``hermes gateway restart``: resolve the reason, write the reason file, then restart."""
    def run(args):
        from hermes_cli import gateway as gw, gateway_service_owner as owner

        reason = resolve("gateway restart", getattr(args, "reason", None))
        # The reason file is itself a write. Classify the unit before creating
        # even the sidecar lock when the caller selected another user's home.
        with owner.service_operation():
            if gw.supports_systemd_services() and gw._select_systemd_scope(getattr(args, "system", False)):
                pinned = gw._hermes_home_from_systemd_unit_file(system=True)
                if pinned:
                    owner.note_system_unit_home(pinned)
            foreign = owner.foreign_service_home_account(_home(None))
        written = None if foreign else record(reason, "gateway restart")
        return _guarded(handler, args, written)
    return run


def for_update(handler):
    """``hermes update``: resolve the reason up front (refusing an agent before any work) and hand
    it to the fleet restart through the environment, which the post-swap child inherits."""
    def run(args):
        if not any(getattr(args, name, None) for name in _UPDATE_NO_RESTART):
            given = getattr(args, "reason", None)
            if getattr(args, "gateway", False) and not _clean(given):
                given = _pending_update_reason() or NO_REASON  # /update and app updates never refuse
            # This invocation's resolved reason (an explicit --reason beats an inherited one).
            os.environ[ENV_REASON] = resolve("update", given)
            os.environ[ENV_BY] = requester()
            # Before any pause-for-update or drain signal, as `gateway restart` does.
            return _guarded(handler, args, record_from_environment())
        return handler(args)
    return run


def record_from_environment(verb: str = "update") -> Optional[dict]:
    """The fleet restart's half of :func:`for_update`: record the reason right before restarting."""
    if reason := os.environ.get(ENV_REASON):
        return record(reason, verb, by=os.environ.get(ENV_BY) or None)
    return None


def _pending_update_reason() -> Optional[str]:
    try:
        from gateway.update_notifications import read_pending
        found = read_pending(_home(None))
    except Exception:  # health: allow BLE001 -- a missing or unreadable record means no reason
        return None
    return _clean((found[1] if found else {}).get("reason")) or None


def current() -> str:
    """The card line for a restart the CLI asked for: the fresh reason, else "no reason given"."""
    return card_line(found) if (found := read()) else NO_REASON


_NOTED: list[Optional[str]] = [None]


def note(line: Optional[str]) -> None:
    """Remember this process's restart line for its exit record (``mark_exited``)."""
    if line:
        _NOTED[0] = line


def noted() -> Optional[str]:
    return _NOTED[0]
