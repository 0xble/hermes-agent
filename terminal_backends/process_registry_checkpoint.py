"""Running-process checkpoint persistence and PID-safe recovery."""

import json
import logging
import threading
import os
import time
from typing import Any, Dict, List, Optional

from agent.redact import redact_sensitive_text
from hermes_constants import get_hermes_home
from terminal_backends.hosted_scope import hosted_scope
from terminal_backends.teardown_scope import profile_home_scope
from tools.process_registry_survival import has_exit_marker, is_restart_safe
from gateway.systemd_scope import _stop_systemd_unit

logger = logging.getLogger("terminal_backends.process_registry")


class ProcessCheckpointMixin:
    def _detached_host_fate(self, pid: Optional[int], expected_start: Optional[int]) -> str:
        """Subclass supplies the live PID decision. See ProcessRegistry."""
        raise NotImplementedError

    # ----- Checkpoint (crash recovery) -----

    def _checkpoint_producer(self, session) -> None:
        """Completion threads can run outside the spawning profile."""
        if session.sandbox_key or hosted_scope() is not None:
            return
        with profile_home_scope(session._producer_home) as bound:
            if bound:
                self._write_checkpoint()
            else:
                logger.warning("Cannot bind producer profile for process checkpoint %s", session.id)

    def _write_checkpoint(self, extra_entries: Optional[list[dict[str, Any]]] = None, *, required: bool = False):
        """Write running process metadata to the checkpoint file atomically."""
        from terminal_backends.process_registry import _checkpoint_path, _CHECKPOINT_FIELDS
        from tools.process_registry_ssh import binding_record

        # A hosted caller only changes its own agent's records, which are never persisted here, so
        # it has no host change to write: it neither takes the lock nor rewrites this host's file.
        if hosted_scope() is not None:
            return
        from agent.runtime_session_store import is_worker_process
        # Every interpreter on the home writes this file; ``hermes update --force`` sweeps only what
        # the gateway it killed owns (update_cmd_force_stop): a managed worker's jobs are its owner's.
        home = get_hermes_home()
        owner_pid = os.getppid() if is_worker_process() else os.getpid()  # windows-footgun: ok — getppid exists on Windows
        try:
            with self._lock:
                entries = []
                pending_survivors = [
                    s for s in self._finished.values()
                    if self._retain_survivor_completion(s) or self._retain_drain_completion(s)
                ]
                for s in (*self._running.values(), *pending_survivors):
                    # A hosted agent's process is not this host's to persist: its record (command,
                    # cwd, owner) stays in memory, whoever triggers the write (scoped or not).
                    if s.sandbox_key or s._producer_home != home:
                        continue
                    if s.exited and not is_restart_safe(s) and not self._retain_drain_completion(s):
                        continue
                    # Backfill the start time so recovery can detect PID recycling
                    # even for sessions spawned before this field existed.
                    if s.host_start_time is None and s.pid_scope == "host" and s.pid:
                        s.host_start_time = self._safe_host_start_time(s.pid)
                    entry = {"session_id": s.id, **{f: getattr(s, f) for f in _CHECKPOINT_FIELDS}}
                    if not has_exit_marker(s):
                        entry.pop("exit_path", None)
                    # Redact inline credentials before persisting (~/.hermes/processes.json).
                    # Recovery uses command only for display (adoption re-validates the
                    # PID, never re-runs it), so masking is lossless.
                    # See #77484.
                    entry["ssh_binding"] = binding_record(s.ssh_binding)
                    entry["command"] = redact_sensitive_text(s.command, code_file=True)
                    entry["handoff_note"] = redact_sensitive_text(s.handoff_note, code_file=True)
                    entry["owner_task_id"] = s.owner_task_id or s.task_id
                    entry["owner_pid"] = owner_pid
                    entries.append(entry)
                if extra_entries:
                    tracked_ids = {item.get("session_id") for item in entries}
                    entries.extend(item for item in extra_entries if item.get("session_id") not in tracked_ids)
                known = {*self._running, *self._finished}
            from hermes_cli.active_sessions import _FileLock
            from utils import atomic_json_write
            path = _checkpoint_path()
            # Every interpreter of the profile (owner, each managed worker) rewrites this file from
            # its own table; a worker's output-log handoff is its only path to the next one, so a
            # writer keeps the handoffs it does not track (read-merge-write under one file lock).
            with _FileLock(path.with_name(path.name + ".lock")):
                entries.extend(self._foreign_handoffs(path, known))
                atomic_json_write(path, entries)
        except Exception as e:
            if required:
                raise RuntimeError("Cannot persist process run identity, no remote command was launched") from e
            logger.debug("Failed to write checkpoint file: %s", e, exc_info=True)

    def _foreign_handoffs(self, path, known) -> list[dict[str, Any]]:
        """On-disk worker handoffs this registry never tracked whose log still decides an outcome:
        the process is alive (same start time) or its recorded exit is waiting to be read."""
        from pathlib import Path
        from terminal_backends.process_registry_output_log import _exit_path, adoptable_log
        try:
            on_disk = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        return [entry for entry in on_disk if isinstance(entry, dict) and entry.get("session_id") not in known
                and (entry.get("pid_scope") == "ssh" or (
                    (log := adoptable_log(entry.get("output_log"))) and Path(log).exists()
                    and (_exit_path(log).exists() or self._detached_host_fate(
                        entry.get("pid"), entry.get("host_start_time")) == "running")))]

    @staticmethod
    def _checkpoint_identity_missing(pid, survivor, pid_scope) -> bool:
        return not pid and not survivor and pid_scope != "ssh"

    def _recover_nonhost_entry(self, entry, unresolved) -> int:
        from terminal_backends.process_registry import _WATCHER_ROUTE_KEYS
        if entry.get("pid_scope") != "ssh":
            logger.info("Skipping recovery for non-host process: %s (pid=%s, scope=%s)",
                        entry.get("command", "unknown")[:60], entry.get("pid"), entry.get("pid_scope"))
            return 0
        try:
            session = self._recover_ssh(entry)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Cannot recover SSH process %s: %s", entry.get("session_id"), exc)
            unresolved.append(entry)
            return 0
        if session.watcher_interval > 0:
            self.pending_watchers.append({
                "session_id": session.id, "check_interval": session.watcher_interval,
                "session_key": session.session_key, "parent_session_id": session.parent_session_id,
                **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                "notify_on_complete": session.notify_on_complete,
            })
        return 1

    def recover_from_checkpoint(self) -> int:
        """On gateway startup, probe PIDs from the checkpoint file; returns how many
        were recovered as detached sessions."""
        survivor_pollers_stopped = getattr(self, "_survivor_pollers_stopped", None)
        if survivor_pollers_stopped is not None:
            survivor_pollers_stopped.clear()
        from terminal_backends.process_registry import (
            ProcessSession, _CHECKPOINT_FIELDS, _checkpoint_path,
            _CHECKPOINT_DEFAULTS, _WATCHER_ROUTE_KEYS,
        )
        from terminal_backends.process_registry_output_log import adoptable_log

        self._prune_delivered_survivor_runs()
        # This host adopts what a crashed predecessor left running, so the jobs it starts must
        # survive its own crash for the next one: they stay out of the owner-death supervisor.
        self._jobs_outlive_host = True

        checkpoint_path = _checkpoint_path()
        if not checkpoint_path.exists():
            return 0
        try:
            entries = json.loads(checkpoint_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return 0
        recovered = 0
        unresolved_scope_entries: list[dict[str, Any]] = []
        for entry in entries:
            pid, pid_scope = entry.get("pid"), entry.get("pid_scope", "host")
            # Exit collection is independent of dispatch, PID identity and delivery.
            restart_safe = is_restart_safe(entry)
            survivor = restart_safe or has_exit_marker(entry)
            # Keep the upstream receipt-aware survivor semantics while allowing
            # named SSH handles, which have no local PID, to recover through the
            # node-bound process registry.
            if self._checkpoint_identity_missing(pid, survivor, pid_scope):
                continue
            # Legacy checkpoints could include another profile's live processes. Never adopt twice.
            with self._lock:
                already_tracked = (entry.get("session_id") in self._running
                                   or entry.get("session_id") in self._finished)
            if already_tracked:
                continue
            if pid_scope != "host":
                recovered += self._recover_nonhost_entry(entry, unresolved_scope_entries)
                continue
            # Alive and still ours: re-attach. A start-time probe that cannot
            # be read is not proof the PID was reused — dropping it would leave
            # a live child unsupervised, and marking it exited would invent a
            # completion. A positive mismatch means the number was recycled:
            # do not adopt it and do not signal it.
            log = adoptable_log(entry.get("output_log"))
            recorded_exit, recorded_termination = self._read_recovery_receipts(entry)
            # A receipt belongs to this job, never to a later owner of its PID.
            # Settling it must not probe/adopt/signal that PID or its old scope.
            fate = ("gone" if recorded_exit is not None or not pid else
                    self._detached_host_fate(pid, entry.get("host_start_time")))
            # A worker spawn's output log and recorded exit outlive both the spawner and the PID,
            # so its reader decides the outcome. A positive start-time mismatch still proves the
            # PID was recycled, so a reused PID is never adopted or signalled.
            if log and fate != "reused":
                fate = "running"
            # A survivor whose PID was recycled is never adopted, supervised, or signalled
            # either. Only a result its wrapper already recorded is reported (once, via the
            # delivery claim); without one the stale entry is discarded like any other.
            if fate == "reused" and not restart_safe:
                logger.info(
                    "Not recovering session %s: pid %d is alive but its "
                    "start time no longer matches — PID was recycled onto "
                    "an unrelated process; refusing to adopt or signal it.",
                    entry.get("session_id", "?"), pid)
                continue
            if fate != "running" and not restart_safe and recorded_exit is None:
                systemd_unit = entry.get("systemd_unit", "")
                if systemd_unit and not _stop_systemd_unit(systemd_unit):
                    logger.warning(
                        "Could not reap persisted scope %s for dead wrapper pid %s; "
                        "retaining checkpoint entry for the next startup",
                        systemd_unit, pid)
                    unresolved_scope_entries.append(entry)
                    continue
            fields = {f: entry.get(f, _CHECKPOINT_DEFAULTS[f]) for f in _CHECKPOINT_FIELDS}
            if restart_safe and fate == "reused" and recorded_exit is None:
                logger.info(
                    "Not recovering survivor %s: pid %d was recycled onto an unrelated "
                    "process and no exit was recorded; discarding the stale entry.",
                    entry.get("session_id", "?"), pid)
                self._remove_survivor_run_dir(ProcessSession(
                    id=entry["session_id"], command="", log_path=fields.get("log_path", "")))
                continue
            fields.update(
                command=entry.get("command", "unknown"),
                owner_task_id=entry.get("owner_task_id", "") or entry.get("task_id", ""),
                started_at=entry.get("started_at", time.time()), sandbox_key=entry.get("sandbox_key", ""))
            # detached: no Popen handle, but can report status + kill; a worker spawn's output log
            # (and recorded exit) outlives its spawner, so tail it from the start.
            fields["output_log"] = log
            session = ProcessSession(id=entry["session_id"], detached=True, **fields)
            # Historical output is a bounded snapshot, never a new live/watch event.
            self._adopt_survivor_log_tail(session, final=recorded_exit is not None or fate == "gone")
            if recorded_exit is not None:
                session.pid = None  # a file-backed result has no signalable PID
                with self._lock:
                    self._running[session.id] = session
            elif session.output_log:
                self._track_started(session, self._log_reader_loop, f"proc-log-reader-{session.id}")
            else:
                with self._lock:
                    self._running[session.id] = session
            recovered += 1
            logger.info("Recovered detached process: %s (pid=%s)", session.command[:60], pid)
            # Restore the delivery route even when only the recorded result remains.
            if session.watcher_interval > 0:
                self.pending_watchers.append({
                    "session_id": session.id,
                    "check_interval": session.watcher_interval,
                    "session_key": session.session_key,
                    **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
                    "notify_on_complete": session.notify_on_complete,
                    "parent_session_id": session.parent_session_id,
                })
            if self._finish_recovered_exit(session, fate, recorded_exit, recorded_termination):
                continue
            if self._file_backed(session):
                from contextvars import copy_context
                poller = threading.Thread(
                    target=copy_context().run,
                    args=(self._survivor_poller_loop, session),
                    daemon=True,
                    name=f"proc-survivor-poller-{session.id}",
                )
                session._reader_thread = poller
                poller.start()
        self._write_checkpoint(extra_entries=unresolved_scope_entries)
        return recovered

    def _read_recovery_receipts(self, entry):
        """Marker capability supplies status; only explicit opt-ins have kill metadata."""
        if not has_exit_marker(entry):
            return None, {}
        recorded_exit = self._recorded_survivor_exit(entry.get("exit_path"))
        termination = self._recorded_survivor_termination(entry.get("exit_path")) if is_restart_safe(entry) else {}
        if recorded_exit is None and termination.get("completion_reason") == "killed":
            recorded_exit = termination.get("exit_code", -15)
            if not isinstance(recorded_exit, int):
                recorded_exit = -15
        return recorded_exit, termination

    def _finish_recovered_exit(self, session, fate, recorded_exit, recorded_termination) -> bool:
        """Settle a dead recovery before scheduling readers for still-live processes."""
        if fate == "gone" and not is_restart_safe(session) and recorded_exit is None and not session.output_log:
            self._prune_uncollected_detached(session)
            return True
        if session.pid and recorded_exit is None:
            return False
        self._finish_exited(
            session, recorded_exit,
            recorded_termination.get("completion_reason", "exited") if recorded_exit is not None else "lost",
            recorded_termination.get("termination_source", "") if recorded_exit is not None else "survivor_lost",
        )
        return True
