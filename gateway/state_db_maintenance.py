"""The gateway's state.db maintenance chore: per-profile auto-archive and nightly auto-prune,
run on its own thread by the housekeeping loop (``gateway.run._start_gateway_housekeeping``)."""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def housekeeping_state_db_maintenance(launch: Optional[tuple[Path, Path]] = None, *, startup=False) -> None:
    """Stale-session auto-archive plus auto-prune/VACUUM for ONE profile's state.db; both are gated
    by sessions.min_interval_hours (VACUUM additionally by its own throttles). Opens its own
    handle on the profile's store and closes it when done.

    Compacted history retention runs only on the scheduled active gateway pass, never on startup.
    Profile-scoped by its caller: ``profile_scope()``, ``get_hermes_home()`` and ``load_config()`` all
    resolve through the active scope, so an unscoped run swept only the LAUNCH profile's store with
    the LAUNCH profile's retention settings and a multiplexed secondary was never archived, pruned
    or vacuumed by anyone — the dashboard/serve trigger defers to the gateway for every profile a
    gateway owns (``web_server_sessions``). *launch* carries the launch home's configured transcript
    dir (:func:`_launch_sessions_dir`) so its override still governs its own profile."""
    from gateway.run import _profile_sessions_dir
    from gateway.session_ingress_media import native_inputs_root
    from hermes_state_maintenance import cron_retention_days
    from hermes_cli.config import load_config as _load_full_config
    from persistence.core.admin import AdminUnsupported
    from persistence_assembly import open_persistence, open_store_admin, profile_scope
    from session_retention import run_auto_archive, run_auto_prune_and_vacuum
    _sess_cfg = (_load_full_config().get("sessions") or {})
    archive = _sess_cfg.get("auto_archive", False)
    prune = _sess_cfg.get("auto_prune", False)
    receipt_path = _sess_cfg.get("compacted_history_backup_receipt")
    receipt = Path(receipt_path).expanduser() if isinstance(receipt_path, str) and receipt_path else None
    if receipt is not None and not receipt.is_absolute():
        logger.warning("Compacted history retention requires an absolute backup receipt path")
        receipt = None
    if receipt is not None:
        from gateway.runtime_ownership import held_by_this_process, process_ownership
        from gateway.zero_cut_standby import is_standby
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
        if startup or is_standby() or not (process_ownership.owns(home) and held_by_this_process(home)):
            receipt = None
    window_open = False
    if prune or receipt is not None:
        from hermes_cli.maintenance_window import deletion_window_open
        window_open = deletion_window_open()
    if not (archive or (window_open and (prune or receipt is not None))):
        return
    scope = profile_scope()
    store = open_persistence(scope, eager=True)
    try:
        if archive:
            run_auto_archive(store,
                idle_days=float(_sess_cfg.get("auto_archive_days", 3)),
                min_interval_hours=int(_sess_cfg.get("min_interval_hours", 24)))
        if window_open and receipt is not None:
            admin = open_store_admin(scope, read_only=False)
            if isinstance(admin, AdminUnsupported):
                logger.info("Compacted history retention skipped: the store has no physical admin capability")
            else:
                try:
                    admin.run_compacted_history_retention(receipt)
                except Exception:
                    logger.exception("Compacted history retention failed")
        if prune:
            # Keep the 24-hour throttle unspent until the configured low-I/O window.  This
            # maintenance path can delete a large FTS cascade and must never do so during the day.
            from hermes_cli.maintenance_window import deletion_window_open
            if not deletion_window_open():
                return
            run_auto_prune_and_vacuum(
                store, open_store_admin(scope, read_only=False), store_home=scope.profile_dir,
                media_root=str(native_inputs_root()),
                retention_days=int(_sess_cfg.get("retention_days", 90)),
                min_interval_hours=int(_sess_cfg.get("min_interval_hours", 24)),
                min_vacuum_interval_days=int(_sess_cfg.get("min_vacuum_interval_days", 30)),
                vacuum=bool(_sess_cfg.get("vacuum_after_prune", True)),
                sessions_dir=_profile_sessions_dir(launch),
                cron_retention_days=cron_retention_days(_sess_cfg))
    finally:
        store.close()


class StateDbMaintenancePass:
    """The state.db maintenance chore on its own thread, so a pass that uses the whole deletion
    window never holds the housekeeping tick. A tick that finds the previous pass running skips it.

    *cancel* is the housekeeping stop event: the moment shutdown sets it, a running prune stops
    between (or inside) transactions as its window deadline would, whatever the housekeeping loop
    is doing, so ownership release never waits out the window. The pass records itself as partial
    and the next window resumes it."""

    def __init__(self, label: str, fn, cancel: threading.Event) -> None:
        self.label, self.fn = label, fn
        self.thread: Optional[threading.Thread] = None
        self._stop = cancel

    def __call__(self) -> None:
        # Shutdown already began (a tick still finishing): start nothing that could write after it.
        if self._stop.is_set() or (self.thread is not None and self.thread.is_alive()):
            return
        from agent.memory_provider import spawn_context_thread
        from gateway.runtime_ownership import process_ownership
        self.thread = spawn_context_thread(self._run, name=f"housekeeping: {self.label}")
        # A registered writer: the profile lock stays held while a pass may still write.
        process_ownership.start_writer(self.thread)

    def _run(self) -> None:
        from gateway.run import _housekeeping_chore
        from persistence.sqlite.admin.prune_budget import prune_cancel
        if self._stop.is_set():
            return
        with prune_cancel(self._stop):
            _housekeeping_chore(self.label, self.fn)

    def join(self, timeout: Optional[float] = None) -> None:
        """Wait for a running pass; the loop calls this after shutdown set *cancel*."""
        if self.thread is not None:
            self.thread.join(timeout)
