"""``hermes sessions reconcile-outboxes`` — settle stale worker retry journals.

A worker keeps every receipt it has not seen acknowledged in ``worker-outboxes/<execution>/pending.json``.
Nothing removes an entry once its worker is gone, so journals of finished workers pile up. Whether an
entry is stale is decided by the canonical store, never by the worker's status alone:

* **delivered**: ``worker_receipts`` holds the entry's (execution, sequence) with the same payload
  digest. The journal is cleared (its ``next_sequence`` is kept).
* **quarantine**: the execution is terminal or unknown and no receipt matches. The canonical owner
  refuses a new receipt for a terminal execution (``stale_generation``), so the entry cannot be
  replayed. The journal is moved, intact, under ``worker-outbox-quarantine/<run>/`` with a report.
* **live_execution**: the execution can still accept receipts. The worker or its adopting successor
  replays the entry through the normal persist path, so it is left alone.
* **in_use**: a process holds the journal's owner lock. Left alone.

Report-only unless ``--apply``. state.db is only ever opened read-only; no journal is deleted. Scope is the
selected profile (``-p`` / ``HERMES_HOME``); ``--all-profiles`` widens it to every profile and the apply prompt
names each one.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

from hermes_cli.sessions_repair_profiles import Store, enumerate_stores

OUTBOX_DIRNAME = "worker-outboxes"
QUARANTINE_DIRNAME = "worker-outbox-quarantine"
_LIVE_STATUSES = ("registered", "running", "unknown")


def _lock_probe(journal: Path, *, create: bool = False):
    """The journal's owner lock held non-blocking.

    Returns the held handle, ``None`` when a live owner holds it (or the lock path is a symlink, which is
    never followed), and ``False`` when no lock file exists and ``create`` is off. A report-only run never
    creates or writes a lock file; ``create`` is for the apply path, which must hold the lock to act.
    """
    from gateway.status import _try_acquire_file_lock
    lock_path = journal.parent / "owner.lock"
    if lock_path.is_symlink():
        return None
    if not create:
        if not lock_path.exists():
            return False
        if os.name == "nt" and lock_path.stat().st_size == 0:
            return False  # the Windows lock helper writes into an empty file, which a dry run must not do
    try:
        fd = os.open(lock_path, os.O_RDWR | (os.O_CREAT if create else 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        return None
    handle = os.fdopen(fd, "a+", encoding="utf-8")
    if _try_acquire_file_lock(handle):
        return handle
    handle.close()
    return None


def _is_symlinked(journal: Path) -> bool:
    """A journal, its execution directory or the outbox root that is a symlink is never read through or
    written through: the target is outside this profile's outbox and its state.db proves nothing about it."""
    return journal.is_symlink() or journal.parent.is_symlink() or journal.parent.parent.is_symlink()


def _entry_proof(conn: sqlite3.Connection, scope: dict, entry: dict) -> bool:
    from hermes_state_keys import admission_fingerprint
    digest = admission_fingerprint(canonical_target=scope["session_id"],
                                   payload={"operation": entry["operation"], "payload": entry["payload"]})
    row = conn.execute("SELECT payload_digest FROM worker_receipts WHERE execution_id=? AND sequence=?",
                       (scope["execution_id"], entry["sequence"])).fetchone()
    return row is not None and row[0] == digest


def _classify(conn: sqlite3.Connection, journal: dict) -> tuple[str, str]:
    scope, pending = journal["scope"], journal["pending"]
    if all(_entry_proof(conn, scope, entry) for entry in pending):
        return "delivered", "every pending entry has a matching receipt"
    row = conn.execute("SELECT status FROM worker_executions WHERE execution_id=?",
                       (scope["execution_id"],)).fetchone()
    if row is None:
        return "quarantine", "execution unknown to state.db and no matching receipt"
    if row[0] in _LIVE_STATUSES:
        return "live_execution", f"execution is {row[0]}; its normal persist path replays the entry"
    return "quarantine", "execution is terminal and no matching receipt (a terminal execution refuses replay)"


def _scan_store(store, conn: sqlite3.Connection) -> list[dict[str, Any]]:
    from agent.runtime_session_journal import read_journal
    from agent.runtime_session_store import WorkerPersistenceError
    findings = []
    root = store.home / OUTBOX_DIRNAME
    if root.is_symlink() or not root.is_dir():
        return findings
    for journal_path in sorted(root.glob("*/pending.json")):
        if _is_symlinked(journal_path):
            continue
        try:
            journal = read_journal(journal_path, 4 * 1024 * 1024)
            pending = journal["pending"]
            scope = journal["scope"]
        except (WorkerPersistenceError, KeyError, TypeError, OSError):
            findings.append({"profile": store.profile, "path": str(journal_path), "verdict": "unreadable",
                             "reason": "journal cannot be parsed; left untouched"})
            continue
        if not pending:
            continue
        finding = {"profile": store.profile, "path": str(journal_path), "execution_id": scope.get("execution_id"),
                   "session_id": scope.get("session_id"),
                   "entries": [{"sequence": e.get("sequence"), "operation": e.get("operation")} for e in pending]}
        try:
            verdict, reason = _classify(conn, journal)
        except (KeyError, TypeError):
            verdict, reason = "unreadable", "journal entries are malformed; left untouched"
        finding.update(verdict=verdict, reason=reason)
        findings.append(finding)
    return findings


def _open_state(store) -> sqlite3.Connection:
    from hermes_cli.sqlite_safe_read import connect_tracked
    from hermes_state_holders import read_only_db_uri
    conn = connect_tracked(read_only_db_uri(store.db_path), uri=True, timeout=5.0, tracking_path=store.db_path)
    conn.execute("SELECT 1 FROM worker_receipts LIMIT 1")
    return conn


def _apply_finding(store, finding: dict, run_dir: Path, delivered_only: bool) -> str | None:
    """Act on one finding under its owner lock; returns the verdict applied, else ``None``.

    The scan verdict is only a plan: a successor may have adopted the journal and appended unsent entries
    since. The journal is therefore re-read and re-proven against state.db while the lock is held, and the
    fresh verdict, not the planned one, decides what happens. A cleared journal never held an unproven entry.
    """
    verdict = finding["verdict"]
    if verdict not in ("delivered", "quarantine") or (delivered_only and verdict != "delivered"):
        return None
    from agent.runtime_session_journal import encode_journal, read_journal
    from agent.runtime_session_store import WorkerPersistenceError
    journal_path = Path(finding["path"])
    if _is_symlinked(journal_path):
        finding["verdict"], finding["reason"] = "unreadable", "journal path is a symlink; left untouched"
        return None
    lock = _lock_probe(journal_path, create=True)
    if lock is None:
        finding["verdict"], finding["reason"] = "in_use", "a live owner holds the journal lock"
        return None
    try:
        try:
            journal = read_journal(journal_path, 4 * 1024 * 1024)
            conn = _open_state(store)
            try:
                verdict, reason = _classify(conn, journal) if journal["pending"] else ("settled", "no pending entries")
            finally:
                conn.close()
        except (WorkerPersistenceError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
            finding["verdict"], finding["reason"] = "unreadable", f"could not re-prove under the lock: {exc}"
            return None
        finding.update(verdict=verdict, reason=reason, entries=[
            {"sequence": e.get("sequence"), "operation": e.get("operation")} for e in journal["pending"]])
        if verdict not in ("delivered", "quarantine") or (delivered_only and verdict != "delivered"):
            return None
        if verdict == "delivered":
            from utils import atomic_write_bytes
            journal["pending"] = []
            atomic_write_bytes(journal_path, encode_journal(journal, 4 * 1024 * 1024),
                               tmp_prefix=".pending-", mode=0o600, fsync_dir=True)
        else:
            _quarantine(journal_path, run_dir)
        return verdict
    finally:
        if lock:
            lock.close()


def _quarantine(journal_path: Path, run_dir: Path) -> Path:
    """Move the journal, byte for byte, to a fresh directory under ``run_dir``; a previous quarantine copy is
    never overwritten, and both directory entries are fsynced so a crash cannot drop the only copy."""
    from utils import fsync_directory
    name = journal_path.parent.name
    target = run_dir / name
    suffix = 0
    while True:
        try:
            target.mkdir(parents=True, mode=0o700)
            break
        except FileExistsError:
            suffix += 1
            target = run_dir / f"{name}.{suffix}"
    os.replace(journal_path, target / "pending.json")
    fsync_directory(target)
    fsync_directory(run_dir)
    fsync_directory(journal_path.parent)
    return target / "pending.json"


def _report_in_use(findings: list[dict]) -> None:
    """Report-only view of the lock: a held journal is reported in_use. Never creates or writes a lock."""
    for finding in findings:
        if finding["verdict"] in ("delivered", "quarantine"):
            lock = _lock_probe(Path(finding["path"]))
            if lock is None:
                finding["verdict"], finding["reason"] = "in_use", "a live owner holds the journal lock"
            elif lock:
                lock.close()


def reconcile(stores, *, apply: bool = False, delivered_only: bool = False) -> dict[str, Any]:
    findings: list[dict] = []
    skipped: list[dict] = []
    applied: dict[str, int] = {}
    run_stamp = time.strftime("%Y%m%dT%H%M%S")
    for store in stores:
        outbox_root = store.home / OUTBOX_DIRNAME
        if outbox_root.is_symlink() or not outbox_root.is_dir():
            continue
        try:
            conn = _open_state(store)
        except sqlite3.Error as exc:
            skipped.append({"profile": store.profile, "verdict": "state_db_unavailable", "reason": str(exc)})
            continue
        try:
            found = _scan_store(store, conn)
        finally:
            conn.close()
        _report_in_use(found)
        run_dir = store.home / QUARANTINE_DIRNAME / run_stamp
        for finding in found:
            if apply:
                done = _apply_finding(store, finding, run_dir, delivered_only)
                if done:
                    applied[done] = applied.get(done, 0) + 1
                    finding["applied"] = True
        if apply and any(f.get("applied") for f in found if f["verdict"] == "quarantine"):
            _write_report(run_dir, [f for f in found if f.get("applied") and f["verdict"] == "quarantine"])
        findings.extend(found)
    totals: dict[str, int] = {}
    for finding in findings:
        totals[finding["verdict"]] = totals.get(finding["verdict"], 0) + 1
    return {"findings": findings, "totals": totals, "applied": applied, "skipped_stores": skipped}


def _write_report(run_dir: Path, moved: list[dict]) -> None:
    from utils import atomic_json_write
    atomic_json_write(run_dir / "report.json", {"moved": moved}, mode=0o600)


def _print_report(report: dict, apply: bool) -> None:
    for skip in report["skipped_stores"]:
        print(f"[{skip['profile']}] skipped: {skip['verdict']} ({skip['reason']})")
    for verdict, count in sorted(report["totals"].items()):
        print(f"{verdict}: {count}")
    if not report["totals"]:
        print("✓ No stale worker journal entries.")
    if apply:
        applied = ", ".join(f"{k}={v}" for k, v in sorted(report["applied"].items()))
        print(f"Applied: {applied or 'nothing'}")
    else:
        print("Dry run. Re-run with --apply to clear delivered journals and quarantine the undelivered ones "
              "(--delivered-only touches proven-delivered journals alone).")


def _selected_store() -> Store:
    """The profile this invocation targets (``-p`` / ``HERMES_HOME``), the scope every other
    ``hermes sessions`` writer uses."""
    from hermes_constants import get_hermes_home
    home = get_hermes_home()
    return Store(home.name if home.parent.name == "profiles" else "default", home)


def cmd_reconcile_outboxes(args) -> int:
    apply = bool(getattr(args, "apply", False))
    as_json = bool(getattr(args, "json", False))
    delivered_only = bool(getattr(args, "delivered_only", False))
    stores = enumerate_stores() if getattr(args, "all_profiles", False) else [_selected_store()]
    if apply and not getattr(args, "yes", False) and not as_json:
        dry = reconcile(stores)
        _print_report(dry, apply=False)
        print("Profiles: " + ", ".join(f"{s.profile} ({s.home})" for s in stores))
        pending = sum(n for v, n in dry["totals"].items() if v in ("delivered", "quarantine"))
        if not pending:
            return 0
        from hermes_cli.sessions_cmd import _confirm_or_exit_code
        refused = _confirm_or_exit_code(f"\nApply to {pending} journal(s)? Undelivered journals are moved, never deleted. [y/N] ",
                                        declined="Aborted — nothing was changed.")
        if refused is not None:
            return refused
    report = reconcile(stores, apply=apply, delivered_only=delivered_only)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        _print_report(report, apply)
    return 0
