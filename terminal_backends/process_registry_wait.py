"""Bounded waits on background processes.

``max_wait_timeout`` is how long ``process_manage action=wait`` may block for one call, shared by
:meth:`ProcessRegistry.wait`, which enforces the window, and by the tool's ``deadline_floor``
declaration, which lets the generic tool deadline clear that same window instead of cutting the
wait short (see ``ToolEntry.deadline_floor``). :class:`ProcessLingerMixin` is a one-shot run's wait
for its ``notify_on_complete`` processes.
"""

from contextlib import suppress
import logging
import os
import threading
import time
from typing import Optional, Tuple

from tools.context import is_interrupted

logger = logging.getLogger("terminal_backends.process_registry")

# Only a process whose completion notice will actually reach this session benefits
# from a short wait: the session can end the turn and be woken. Every other caller
# can only wait, so it keeps the full configured window.
NOTIFIABLE_DEFAULT_TIMEOUT = 30

# A Kanban worker holds a dispatcher slot while it waits and no notice can reach it, so a single
# wait is capped here and the worker parks the ticket (kanban_schedule with ``until``) instead.
KANBAN_WORKER_MAX_WAIT = 60

NOTIFY_GUIDANCE = " You will be notified on completion. End the turn or do other work and avoid further waits."
KANBAN_PARK_GUIDANCE = (
    " You are a Kanban worker: do not keep waiting on CI, a merge, a review or any external event. "
    "Park the ticket with kanban_schedule(until=<ISO8601 a few minutes ahead>, reason=<what to check and the "
    "PR URL / head SHA>) and end your run; the dispatcher re-runs this ticket at that time. "
    "Never sleep-poll in a loop. A local process this run still needs may be waited on in 60 s windows; "
    "anything external (CI, merge, review) means park. Kill the process only if it is not needed after the wake."
)


def is_kanban_worker() -> bool:
    from agent.delegation_context import owned_kanban_task

    return bool(owned_kanban_task())


def monotonic() -> float:
    """Wait-window clock; a module seam so tests never patch the shared time module."""
    return time.monotonic()


def can_receive_later() -> bool:
    """Whether a completion notice or later turn can still reach this session.

    False for stateless channels (cron, one-shot CLI, Kanban workers, stateless
    HTTP) and for delegated children, whose notices reach nobody.
    """
    from agent.delegation_context import is_delegated_child_context
    from gateway.session_context import async_delivery_supported

    return async_delivery_supported() and not is_delegated_child_context()


def completion_reaches_session(session) -> bool:
    """Whether the registry's completion drain would route this process to this session.

    Processes owned by a delegated ``sa-`` task are suppressed by the drain (the child
    result is the deliverable) and are killed at child teardown unless explicitly handed
    off, so they never get the short, end-the-turn plan in their parent. The spawning
    session id is checked first because the gateway drops a notice across a user
    boundary such as /new, which keeps the chat's session key.
    """
    if str(session.owner_task_id or session.task_id or "").startswith("sa-"):
        return False
    from gateway.session_context import get_session_env

    current_session_id = str(get_session_env("HERMES_SESSION_ID", "") or "")
    current_session_key = str(get_session_env("HERMES_SESSION_KEY", "") or "")
    parent_session_id = str(session.parent_session_id or "")
    session_key = str(session.session_key or "")
    if parent_session_id and current_session_id:
        return parent_session_id == current_session_id
    if session_key and current_session_key:
        return session_key == current_session_key
    # Legacy/CLI callers may have no session routing metadata at all. Preserve
    # their existing local completion behavior, while failing closed whenever a
    # process does carry an origin that is not the current session.
    return not parent_session_id and not session_key


def plan_for(session, max_timeout: int) -> tuple[int, str]:
    """``wait_plan`` for a registry process session."""
    return wait_plan(bool(session.notify_on_complete), max_timeout,
                     completion_reaches_session=completion_reaches_session(session))


def wait_plan(
    notify_on_complete: bool,
    max_timeout: int,
    *,
    completion_reaches_session: bool = True,
) -> tuple[int, str]:
    """The single decision for a wait: (default window, guidance after it elapses).

    Deferring is safe only when a completion notice will actually arrive: the
    process has notify_on_complete set, its completion is routed to this session,
    AND this session can receive it later.
    Anywhere else, ending the turn or not waiting again loses the result, so the
    caller keeps the full window and must collect or kill the process itself.
    """
    from tools.process_registry_wait_policy import _completion_delivery_supported

    reachable = _completion_delivery_supported(explicit_notify=True)
    if is_kanban_worker():
        return (min(KANBAN_WORKER_MAX_WAIT, max_timeout), KANBAN_PARK_GUIDANCE)
    if notify_on_complete and completion_reaches_session and reachable:
        return min(NOTIFIABLE_DEFAULT_TIMEOUT, max_timeout), NOTIFY_GUIDANCE
    from agent.delegation_context import is_delegated_child_context

    if is_delegated_child_context():
        return (max_timeout,
                " You are a subagent: no completion notice will reach you or your parent, and this process is "
                "killed when you finish. Before finishing, wait again with a bounded timeout, kill it, or hand "
                "it to your parent with process_manage(action='handoff', session_id=..., data='<purpose>').")
    if not completion_reaches_session:
        reason = "This process's completion will not be routed to this session."
    elif not notify_on_complete:
        reason = "Completion notification was not enabled for this process, so no notice will arrive."
    elif not reachable:
        reason = "This session cannot receive a later completion notice or turn."
    else:
        reason = "The completion notice is not available to this session."
    return (max_timeout, f" {reason} Before finishing, wait again with a bounded timeout or kill it.")

def pattern_error(until_pattern) -> dict | None:
    """Error result for an ``until_pattern`` that is set but not a non-empty string."""
    if until_pattern is None or (isinstance(until_pattern, str) and until_pattern):
        return None
    return {"status": "error", "error": "until_pattern must be a non-empty string"}


# Output appends do not signal the completion event, so a pattern wait re-checks this often.
PATTERN_POLL_SECONDS = 0.1

# Private result key: ``output`` already went through the public transform and redaction.
OUTPUT_FINAL = "_output_final"


def caller_view(session, buffer: str) -> str:
    """The public result pipeline over the whole retained buffer, in its order: ANSI strip, the
    owner's output hook, redaction. Callers cut their tail from this, never before it."""
    from agent.redact import redact_terminal_output
    from utils.text import strip_ansi
    from terminal_backends.process_registry import transform_process_output

    return redact_terminal_output(transform_process_output(
        strip_ansi(buffer), command=session.command, returncode=None,
        task_id=str(getattr(session, "task_id", "") or "")), session.command)


def visible_tail(session) -> dict:
    """``command`` and the caller-view 1000-char ``output`` of a still-running wait result. The cut
    comes after redaction: a raw cut can drop a credential's label and leave its bare value."""
    with session._lock:
        buffer = session.output_buffer
    return {"command": session.command, "output": caller_view(session, buffer)[-1000:], OUTPUT_FINAL: True}


class PatternWatch:
    """Matches ``until_pattern`` against what the caller is allowed to see: the retained output
    through the owner's output-transform hook, ANSI-stripped and redacted the way the wait result
    is, so a match never confirms hidden text. Only a running session matches: an exit, even one
    whose reader is still draining, belongs to the exit result."""

    def __init__(self, pattern: str):
        self.pattern = pattern
        self._scanned = None

    def match(self, session) -> dict | None:
        """The ``matched`` result, its output tail taken from the same snapshot as the match."""
        with session._lock:  # exit state and output from one snapshot
            if session.exited:
                return None
            buffer = session.output_buffer
        if buffer is self._scanned:
            return None
        self._scanned = buffer
        visible = caller_view(session, buffer)
        start = visible.rfind(self.pattern)
        if start < 0:
            return None
        # The output is already the caller's view; OUTPUT_FINAL keeps the dispatcher from
        # running the hook over it a second time.
        result = {"status": "matched", "command": session.command, "output": visible[-1000:],
                  "process_running": True, "matched_pattern": self.pattern, OUTPUT_FINAL: True}
        if start < len(visible) - 1000:
            # The match scrolled out of the tail; show it so the caller sees what matched.
            result["match_context"] = visible[max(0, start - 200):start + len(self.pattern) + 200]
        return result


def pattern_watch(until_pattern: str | None) -> PatternWatch | None:
    return PatternWatch(until_pattern) if until_pattern else None


def timeout_result(session, task_id: str, effective_timeout: float, guidance: str, timeout_note: str | None) -> dict:
    """Result for a wait whose window elapsed while the process kept running.

    ``output`` is the caller's view (the owner's hook, then redaction) and ``task_id`` is the
    process owner's, so the dispatcher applies the same hook a poll result would."""
    # Not a failure: models re-issued identical waits after misreading this as an error.
    result = {"status": "timeout", **visible_tail(session),
              "task_id": str(getattr(session, "task_id", "") or task_id), "process_running": True}
    note = f"Wait window of {effective_timeout}s elapsed — the process is still running. This is not an error."
    if session.started_at:
        note += f" Uptime: {int(time.time() - session.started_at)}s."
    note += guidance
    result["timeout_note"] = f"{timeout_note}. {note}" if timeout_note else note
    return result


def max_wait_timeout() -> int:
    """``TERMINAL_TIMEOUT`` (capped at 60 s for a Kanban worker): the default wait, and the cap on a requested one."""
    try:
        ceiling = int(os.getenv("TERMINAL_TIMEOUT", "180"))
    except (ValueError, TypeError):
        ceiling = 180
    return min(ceiling, KANBAN_WORKER_MAX_WAIT) if is_kanban_worker() else ceiling


def process_deadline_floor(args: dict) -> float | None:
    """Only ``wait`` blocks; it mirrors :meth:`ProcessRegistry.wait` — the requested window
    clamped by ``TERMINAL_TIMEOUT``, or that default when none was requested."""
    if args.get("action") != "wait":
        return None
    max_timeout = float(max_wait_timeout())
    requested = args.get("timeout")
    if requested is None:
        return max_timeout
    try:
        requested = float(requested)
    except (TypeError, ValueError):
        return max_timeout
    return min(requested, max_timeout) if requested > 0 else None


def consume_settled_exit(registry, session_id: str, session) -> dict | None:
    """Consume a settled exit from collected state without another backend probe."""
    if not session.exited or registry._reader_finalizing(session):
        return None
    registry._completion_consumed.update((session_id, session.id))
    return registry._exit_snapshot(session, "exited")




class ProcessLingerMixin:
    """``ProcessRegistry``'s bounded wait for pending ``notify_on_complete`` completions; the registry
    supplies the state and hooks declared here."""

    _lock: threading.Lock
    _running: dict
    _finished: dict

    def _reconcile_local_exit(self, session) -> None:
        raise NotImplementedError

    def _refresh_detached_session(self, session):
        raise NotImplementedError

    @staticmethod
    def _oneshot_completion_wait_seconds() -> float:
        raise NotImplementedError

    def wait_for_pending_completions(
        self, task_id: Optional[str] = None, *, timeout: float | None = None, poll_interval: float = 1.0,
        return_when: str = "all",
    ) -> dict:
        """Bounded linger for ``notify_on_complete`` background processes at one-shot exit.
        A one-shot CLI run (``hermes -q/-Q/-z``) exits when its turn ends; a background
        process it spawned still holds a stdout pipe owned by the dying parent and dies of
        SIGPIPE seconds later (Bot Mode handoff replies were the visible casualty). Only
        ``notify_on_complete`` processes carry a completion contract — servers/daemons/
        watchers aren't the parent's to wait for. ``task_id=None`` waits on every tracked
        process; ``timeout=None`` reads ``terminal.oneshot_completion_wait_seconds`` (``<= 0``
        disables). ``return_when="first"`` wakes as soon as any pending process completes
        (used mid-turn so one slow sibling never blocks delivery of a finished one).
        Each pass re-reconciles child state so an orphaned-pipe exit can't wedge
        the linger. Returns ``{"waited", "completed", "timed_out"}`` id lists.

        Bot Mode handoff REPLIES are the visible casualty (#90879): a recipient invoked as ``hermes -p <bot>
        chat -Q --query-file ...`` dispatches its reply via ``message_agent`` / ``bot_relay`` exactly this
        way, then exits, and the reply process is destroyed ~3s later. The sender waits forever for a reply
        that was already killed.
        See #17327.
        """
        if timeout is None:
            timeout = self._oneshot_completion_wait_seconds()
        result: dict = {"waited": [], "completed": [], "timed_out": []}
        with self._lock:
            # `_finished` too: `_move_to_finished` pops a session from `_running` and enqueues its completion
            # only after releasing handles and writing the checkpoint. A parent whose turn ends inside that
            # window would otherwise see nothing pending, drain nothing and exit without the follow-up turn.
            pending = [
                s for store in (self._running, self._finished) for s in store.values()
                if s.notify_on_complete and not s._completion_event.is_set()
                and (task_id is None or s.owner_task_id == task_id)
            ]
        if not pending or timeout <= 0:
            return result
        result["waited"] = [s.id for s in pending]
        logger.info("One-shot exit lingering (bounded %ss) for %d notify_on_complete background process(es): %s",
                    timeout, len(pending), ", ".join(s.id for s in pending))
        deadline = time.monotonic() + max(float(timeout), 0.0)
        interval = max(float(poll_interval), 0.05)
        interrupted = False
        # "first" watches all pending sessions in one group (waking on ANY exit); "all" waits on each in turn.
        groups = [pending] if return_when == "first" and len(pending) > 1 else [[s] for s in pending]
        step = min(interval, 0.1) if return_when == "first" and len(pending) > 1 else interval
        for group in groups:
            try:
                while not any(s._completion_event.is_set() for s in group):
                    if interrupted or is_interrupted():
                        interrupted = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    # Reconcile first: catches direct-child exits whose reader is blocked on a pipe held
                    # open by a descendant (#17327) and detached/env sessions, so the event actually fires.
                    gone = False
                    for s in group:
                        with suppress(Exception):
                            self._reconcile_local_exit(s)
                            if self._refresh_detached_session(s) is None and len(group) == 1:
                                gone = True
                    if gone or any(s._completion_event.is_set() for s in group):
                        break
                    group[0]._completion_event.wait(min(remaining, step))
            except KeyboardInterrupt:
                interrupted = True
        result["completed"] = [s.id for s in pending if s._completion_event.is_set()]
        remaining_ids = [s.id for s in pending if not s._completion_event.is_set()]
        if return_when == "first" and result["completed"]:
            if remaining_ids:
                result["still_running"] = remaining_ids
        else:
            result["timed_out"] = remaining_ids
        if result["timed_out"]:
            logger.warning("One-shot exit linger timed out after %ss with %d background process(es) still running: %s — they may be killed when this process exits.",
                           timeout, len(result["timed_out"]), ", ".join(result["timed_out"]))
        return result
