"""Process-tree termination and post-kill survivor verification for ProcessRegistry."""

import logging
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from typing import TYPE_CHECKING, List, Optional

from hermes_cli._subprocess_compat import windows_hide_flags

try:
    from tools import code_kernel_memory
except ImportError:  # Lean clients can import the registry without psutil.
    code_kernel_memory = None

if TYPE_CHECKING:
    from terminal_backends.process_registry import ProcessSession

logger = logging.getLogger("terminal_backends.process_registry")


def _descendant_snapshot(parent):
    """Avoid a host-wide parent scan for a verified leaf on macOS."""
    if sys.platform == "darwin" and code_kernel_memory is not None and isinstance(parent.pid, int):
        try:
            if not code_kernel_memory.darwin_child_pids(parent.pid) and parent.is_running():
                return []
        except (AttributeError, OSError):
            pass  # An unavailable kernel query says nothing about the tree.
    return parent.children(recursive=True)


class ProcessTerminationMixin:
    """The subclass supplies ``_host_pid_is_ours``, ``_is_host_pid_alive``,
    ``_detached_host_fate`` and ``_daemon_term_grace_seconds``. See ProcessRegistry."""

    def _already_exited_kill_result(self, session, consume_output: bool, deadline) -> dict:
        """Retry a finished scope without replacing the collected exit or consuming partial output."""
        scope_stopped = self._stop_scope(session, deadline)
        with session._lock:
            result = self._exit_snapshot(session, "already_exited")
            finalizing = self._reader_finalizing(session)
        if not scope_stopped:
            result["scope_stop_failed"] = session.systemd_unit
        if consume_output and not finalizing:
            self._completion_consumed.add(session.id)
            self._consume_survivor_completion(session.id)
        return result

    def _partition_kill_targets(self, targets, deadline, stop_event, scope_retries, consume_output):
        """Collect published results before checking PID identity or planning any signals."""
        active, detached_nonrunning = [], []
        # As with pre-cut receipts, reserve half the remaining sweep for live signals.
        collection_deadline = (time.monotonic() + max(0.0, deadline - time.monotonic()) / 2
                               if deadline is not None else None)
        for session in targets:
            budget_expired = ((stop_event is not None and stop_event.is_set())
                              or (deadline is not None and time.monotonic() >= deadline))
            if (not budget_expired
                    and self._collect_recorded_exit(session, deadline=collection_deadline)):
                if session.systemd_unit:
                    scope_retries.append(session)
                if consume_output and not self._reader_finalizing(session):
                    self._completion_consumed.add(session.id)
                    self._consume_survivor_completion(session.id)
                continue
            if (not budget_expired and session.detached and session.pid_scope == "host"
                    and session.pid
                    and self._detached_host_fate(session.pid, session.host_start_time) != "running"):
                detached_nonrunning.append(session)
            else:
                active.append(session)
        return active, detached_nonrunning

    @staticmethod
    def _proc_alive(proc) -> bool:
        """True if a psutil.Process is running and not a zombie (already dead, just unreaped)."""
        try:
            import psutil
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return False

    @classmethod
    def _terminate_host_pid(
        cls, pid: int, expected_start: Optional[int] = None, *, deadline: Optional[float] = None,
    ) -> None:
        """Terminate a host-visible PID and its descendants.
        ``expected_start`` (kernel start time at spawn) is re-validated first: a mismatch
        or dead PID means the number was recycled onto a stranger and we refuse to touch
        it — a leaked orphan beats tree-killing someone's browser. POSIX: snapshot descendants,
        SIGTERM the parent alone so it can perform an orderly shutdown, then clean up snapshot
        descendants that survive its grace window. Survivors are SIGKILLed after a second
        ``terminal.daemon_term_grace_seconds`` window. Windows:
        ``taskkill /T /F`` (psutil's stale PPID links miss orphans there); ``os.kill``
        is the fallback."""
        from terminal_backends.process_registry import _IS_WINDOWS

        if expected_start is not None and not cls._host_pid_is_ours(pid, expected_start):
            logger.warning(
                "Refusing to terminate host pid %d: start-time mismatch — "
                "PID was recycled onto an unrelated process.", pid)
            return

        def _deadline_active() -> bool:
            return deadline is None or time.monotonic() < deadline

        def _sigterm_quietly():
            if not _deadline_active():
                return
            with suppress(OSError, ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)
        if _IS_WINDOWS:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True,
                    encoding='utf-8', errors='replace',
                    timeout=remaining if remaining is not None else 10,
                    creationflags=windows_hide_flags(),
                    stdin=subprocess.DEVNULL, check=False)
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                _sigterm_quietly()
            return
        import psutil
        gone = (psutil.NoSuchProcess, psutil.AccessDenied, OSError)
        try:
            parent = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        except (OSError, PermissionError):
            _sigterm_quietly()
            return
        # Snapshot before signalling: once the parent exits, psutil can no longer
        # reliably find children that it failed to reap.
        try:
            descendants = _descendant_snapshot(parent)
        except gone:
            descendants = []

        # Let self-managing parents (notably Chromium/Electron) shut down their
        # tree before touching children. Killing their zygotes first can turn a
        # graceful browser shutdown into a crash dump.
        if not _deadline_active():
            return
        with suppress(gone):
            parent.terminate()

        grace = cls._daemon_term_grace_seconds()

        def _wait_for_exit(targets) -> None:
            if grace <= 0:
                return
            wait_deadline = time.monotonic() + grace
            if deadline is not None:
                wait_deadline = min(wait_deadline, deadline)
            while time.monotonic() < wait_deadline and any(cls._proc_alive(p) for p in targets):
                time.sleep(0.05)

        # Preserve descendants during the parent's configured shutdown window.
        _wait_for_exit([parent])
        if not _deadline_active():
            return

        # A file-backed wrapper waits in a subshell which may spawn more children
        # during the parent's grace window. Capture them BEFORE terminating that
        # subshell: its exit would reparent them and hide them from the final scan.
        with suppress(*gone):
            if cls._proc_alive(parent):
                known = {proc.pid for proc in descendants}
                descendants.extend(p for p in _descendant_snapshot(parent) if p.pid not in known)
        # The snapshot is an anti-orphan guarantee: only descendants still alive
        # after the parent had its chance are asked to terminate themselves.
        remaining = descendants if grace <= 0 else [
            proc for proc in descendants if cls._proc_alive(proc)
        ]
        for proc in remaining:
            if not _deadline_active():
                return
            with suppress(gone):
                proc.terminate()

        # Preserve the existing SIGKILL escalation semantics for every owned
        # process that remains after its SIGTERM grace window. The parent is
        # included in case it ignored the first signal.
        targets = [parent, *remaining]
        # Escalate to SIGKILL for anything that ignored SIGTERM within the grace window.
        # ``psutil.wait_procs``' gone/alive partition is deliberately NOT trusted: it
        # reaps via ``Process.wait()`` and mis-partitions across zombie transitions in a
        # parent/child tree, leaving survivors un-killed. Re-probing every target is
        # deterministic.
        if grace <= 0:
            return
        _wait_for_exit(targets)
        if not _deadline_active():
            return
        # A parent that ignored SIGTERM (the interactive ``bash -lic`` wrapper does) keeps
        # running its script through both grace windows and can spawn children the first
        # snapshot never saw. Re-snapshot while it is still alive: once it is SIGKILLed
        # they reparent to init and nothing can find them again.
        with suppress(gone):
            if cls._proc_alive(parent):
                known = {proc.pid for proc in targets}
                targets.extend(p for p in _descendant_snapshot(parent) if p.pid not in known)
        for proc in targets:
            if not _deadline_active():
                return
            with suppress(gone):
                if cls._proc_alive(proc):
                    proc.kill()  # SIGKILL on POSIX
                    logger.info("Escalated to SIGKILL for pid %d (ignored SIGTERM within %.1fs grace)", proc.pid, grace)

    @staticmethod
    def _live_descendants(pid: int) -> list[int]:
        """PIDs of living non-zombie descendants of host PID ``pid`` (best-effort)."""
        try:
            import psutil
            children = _descendant_snapshot(psutil.Process(pid))
        except Exception:
            logger.debug("Could not list descendants of pid %s", pid, exc_info=True)
            return []
        return [c.pid for c in children if ProcessTerminationMixin._proc_alive(c)]

    # SIGKILL / taskkill are asynchronous: the kernel needs a scheduling tick to
    # tear the process down and the parent must reap it before poll()/isalive()
    # stop saying "alive". Verifying survivors in that window flagged every
    # escalated kill as incomplete.
    _KILL_SETTLE_SECONDS = 1.0

    def _post_kill_survivors(
        self, session: "ProcessSession", deadline: Optional[float] = None,
    ) -> list[int]:
        """Host PIDs still alive once the kill signals have had time to land (#115490).

        Fail-closed: anything unverifiable counts as a survivor, so a kill
        that leaves a live tree can never write a killed receipt. Sandbox
        (env) sessions have no host-visible tree and are unverifiable by
        design — they return no survivors, preserving existing behavior.

        A bounded caller owns the full kill budget: the settle probe may use the
        shorter of the normal settle window and that caller's deadline, but it
        never extends the operation past the deadline.
        """
        settle_deadline = time.monotonic() + self._KILL_SETTLE_SECONDS
        if deadline is not None:
            settle_deadline = min(settle_deadline, deadline)
        while True:
            # A probe walks psutil's full host ppid map, which can itself outlast the
            # settle window under load. Its "alive" answer then predates the reap it was
            # waiting for, so only a probe that began after the window closed is final.
            probe_started = time.monotonic()
            survivors = self._probe_survivors(session)
            if not survivors or probe_started >= settle_deadline:
                return survivors
            now = time.monotonic()
            if now >= settle_deadline:
                if deadline is not None and now >= deadline:
                    return survivors
                continue
            time.sleep(min(0.05, max(0.0, settle_deadline - now)))

    def _probe_survivors(self, session: "ProcessSession") -> list[int]:
        survivors: list[int] = []
        proc = getattr(session, "process", None)
        if proc is not None:
            try:
                root_alive = proc.poll() is None
            except Exception:
                root_alive = True
            if root_alive:
                survivors.append(getattr(proc, "pid", None) or session.pid)
        pty = getattr(session, "_pty", None)
        if pty is not None:
            try:
                pty_alive = bool(pty.isalive())
            except Exception:
                pty_alive = self._is_host_pid_alive(session.pid)
            if pty_alive:
                survivors.append(session.pid)
        if session.pid_scope == "host" and session.pid:
            if self._detached_host_fate(session.pid, session.host_start_time) == "running":
                if session.pid not in survivors:
                    survivors.append(session.pid)
                survivors.extend(
                    pid for pid in self._live_descendants(session.pid)
                    if pid not in survivors)
            # A dead/recycled root has no PID-scope descendants left to find:
            # reparented orphans are outside PID scope (systemd scope stop,
            # issued before this check, covers the cgroup case).
        return [pid for pid in survivors if pid]
