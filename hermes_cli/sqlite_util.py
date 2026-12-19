"""Shared SQLite primitives for the small per-profile / board stores.

``open_db`` (from ``sqlite_support``) is the one connect + PRAGMA stack; ``transaction`` is the one
commit-and-ALWAYS-close shape. Every hand-rolled ``_connect``/``_transaction`` pair used to re-carry
the #69567 fix (a ``with conn:`` only commits — it never closes, so each call leaked a connection
and its WAL/SHM fds until GC, exhausting ``RLIMIT_NOFILE`` on long-running gateways) and at least
one copy missed it.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from pathlib import Path
from typing import Callable, Iterator

from sqlite_support import add_column_if_missing, open_db

__all__ = ["add_column_if_missing", "open_db", "open_shared_state_db", "transaction", "write_txn"]


def open_shared_state_db(
    path: Path | str,
    *,
    db_label: str,
    initialize: Callable[[sqlite3.Connection], None],
    wal: bool = True,
) -> sqlite3.Connection:
    """Open a raw state.db writer under SessionDB's startup/probe-safety protocol.

    The lock covers empty-file creation through schema commit, not the returned
    connection's lifetime. Only SessionDB recovers invalid stores; other writers
    refuse damaged bytes rather than replacing forensic evidence.
    """
    from hermes_constants import mkdir_under_hermes_home
    from hermes_state import (
        _connect_tracked_db, _secure_state_db_files,
        _has_invalid_sqlite_header_preopen as has_invalid_sqlite_header_preopen,
        _quarantine_cross_process_lock as quarantine_cross_process_lock,
    )

    from hermes_state_repair import preflight_db_writability

    path = Path(path)
    mkdir_under_hermes_home(path.parent)
    preflight_db_writability(path, db_label=db_label, directory_only=True)
    with quarantine_cross_process_lock(path) as acquired:
        if not acquired:
            raise sqlite3.OperationalError(f"state.db startup lock not acquired for {path}")
        # Permission repair can turn an indeterminate header probe into an
        # observed invalid one; validate AFTER repair, still under startup lock.
        preflight_db_writability(path, db_label=db_label)
        if has_invalid_sqlite_header_preopen(path):
            raise sqlite3.DatabaseError(
                f"state.db has invalid SQLite header: {path}; open with SessionDB to recover")
        # O_EXCL proves ownership of this inode, not merely that a prior probe
        # found no path. Keep startup failures retryable without deleting a
        # pre-existing/replaced DB or bytes SQLite has already committed.
        sidecars = [Path(str(path) + suffix) for suffix in ("-wal", "-shm")]
        existing_sidecars = {sidecar for sidecar in sidecars if os.path.lexists(sidecar)}
        created = _create_exclusive(path)
        conn = None
        try:
            _secure_state_db_files(path)
            conn = open_db(path, db_label=db_label, busy_timeout_ms=10_000, wal=wal,
                           row_factory=None, initialize=initialize, connect_fn=_connect_tracked_db)
            conn.commit()
            _secure_state_db_files(path)
            return conn
        except BaseException:
            if conn is not None:
                conn.close()
            if created is not None:
                # All participating openers still wait on the startup lock.
                # Do not let cleanup errors hide the original open failure.
                with contextlib.suppress(OSError):
                    _remove_created_empty(path, created, [sidecar for sidecar in sidecars if sidecar not in existing_sidecars])
            raise


def _create_exclusive(path: Path) -> os.stat_result | None:
    """Create ``path`` with O_EXCL: its identity when this call created it, else None."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def _remove_created_empty(path: Path, created: os.stat_result, new_sidecars: list[Path]) -> None:
    """Remove the still-empty file this opener created, and its empty new sidecars."""
    current = path.lstat()
    if (current.st_dev, current.st_ino) != (created.st_dev, created.st_ino) or current.st_size != 0:
        return
    for sidecar in new_sidecars:
        with contextlib.suppress(OSError):
            if sidecar.lstat().st_size == 0:
                sidecar.unlink()
    path.unlink()


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error, and ALWAYS close ``conn`` (see the module docstring)."""
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        with conn:
            yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def write_txn(conn: sqlite3.Connection):
    """An IMMEDIATE write transaction on a long-lived connection (stays open). The explicit ROLLBACK is
    guarded so a SQLite auto-rollback (no transaction left under EIO / contention / corruption) cannot
    shadow the original error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError:
            pass
        raise
    else:
        conn.execute("COMMIT")
