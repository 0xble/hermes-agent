"""State-file guards the holder applies before it opens a connection: the pytest live-database isolation check, 0600 tightening of the database and its sidecars, and the close-time checkpoint capability probe. Split out of _holder, which re-imports every name."""

from __future__ import annotations

from pathlib import Path
from persistence.sqlite._state.dbfile import _chmod_pinned_inode, _is_operator_store_link
from persistence.sqlite._state.guard import _STATE_DB_GUARD_BYPASS_ENV, _in_test_context, _is_production_state_db, _real_platform_state_root
import errno
import os
import sqlite3
import stat
import struct


# Live-DB guard knobs live HERE (not in ``_state.guard``): the hermetic conftest monkeypatches
# ``_STATE_DB_GUARD_BYPASS`` (``@pytest.mark.live_system_guard_bypass`` escape hatch)
# and ``_EXTRA_DENY_ROOTS`` (the pre-sandbox root, so custom-HERMES_HOME deployments are covered).
_STATE_DB_GUARD_BYPASS = False


_STATE_DB_GUARD_EXTRA_DENY_ROOTS: tuple[Path, ...] = ()


def _wal_header_damage(db_path: Path) -> str | None:
    """Why the -wal header is not one SQLite wrote, or None (absent or empty WAL is fine).

    A handle that never read the damage still trusts its -shm index, so a checkpoint copies whatever
    now sits at those -wal offsets over the main file (#146297 scenario B). O(1): magic, version,
    page size and header checksum. SQLite holds no POSIX locks on -wal (they live on the main file
    and -shm), so this plain open/close cancels none of the process's locks."""
    wal_path = os.fspath(db_path) + "-wal"
    try:
        with open(wal_path, "rb") as fh:
            head = fh.read(32)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"an unreadable WAL header ({exc})"
    if not head:
        return None
    if len(head) < 32:
        return f"a truncated WAL header ({len(head)} bytes)"
    magic, version, page_size = struct.unpack(">III", head[:12])
    if (magic not in (0x377F0682, 0x377F0683) or version != 3007000
            or page_size & (page_size - 1) or not 512 <= page_size <= 65536):
        return "a WAL header SQLite did not write"
    words = struct.unpack(("<", ">")[magic & 1] + "6I", head[:24])
    s0 = s1 = 0
    for i in range(0, 6, 2):
        s0 = (s0 + words[i] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[i + 1] + s0) & 0xFFFFFFFF
    if (s0, s1) != struct.unpack(">II", head[24:32]):
        return "a WAL header with a bad checksum"
    return None


def _ensure_test_isolation(db_path: Path) -> None:
    """Raise before any connection/mkdir/pragma/byte probe when a pytest-context process
    (env OR ancestry) resolves a production DB.

    Env alone is not enough: a child spawned with a rebuilt environment loses ``PYTEST_*`` and
    ``HERMES_HOME`` together, which is precisely the state in which it writes to production (#82770).
    """
    if _STATE_DB_GUARD_BYPASS or os.environ.get(_STATE_DB_GUARD_BYPASS_ENV) or not _in_test_context():
        return
    try:
        resolved = Path(db_path).expanduser().resolve()
    except Exception:  # health: allow BLE001 -- the guard checks only a path that resolves
        return
    roots = [r for r in (_real_platform_state_root(),) if r is not None]
    for extra in _STATE_DB_GUARD_EXTRA_DENY_ROOTS:
        try:
            roots.append(Path(extra).expanduser().resolve())
        except Exception:  # health: allow BLE001 -- a deny root that does not resolve is skipped
            continue
    for root in roots:
        if _is_production_state_db(resolved, root):
            raise RuntimeError(
                "live-system guard: test attempted to open production "
                f"state.db at {resolved} (under real Hermes root {root}). "
                "Tests must run against a temporary HERMES_HOME — pass an "
                "explicit tmp db_path or let the hermetic conftest redirect "
                "HERMES_HOME. If this test genuinely needs the live database, mark it with "
                "@pytest.mark.live_system_guard_bypass — or, for a spawned "
                f"child process, export {_STATE_DB_GUARD_BYPASS_ENV}=1 in "
                "its environment."
            )


def _secure_state_db_files(db_path: Path, *, create_main: bool = False) -> None:
    """Create/tighten a writable state database and its sidecars to 0600.

    SQLite otherwise creates ``state.db``, ``-wal``, and ``-shm`` according to
    the process umask (commonly 0644 under 0022). Read-only holders
    never call this helper and remain observational.

    Existing files are tightened without ever (re)opening them: opening the
    file and closing that descriptor would drop every POSIX ``fcntl`` lock the
    process holds on its inode — including the locks of an already-open SQLite
    connection to the same database. A lock-losing close in one process lets a
    sibling's connection take the shared-memory DMS exclusively at its own
    close, checkpoint, and unlink the sidecars while long-lived holders
    (gateway, desktop ``hermes serve``) keep using the deleted inodes.
    Symlinked state paths fail closed with ``ELOOP`` before the caller's
    ``sqlite3.connect()`` can follow them (#109857), except a ``state.db``
    link the operator made to a store of their own (#145075).
    """
    if os.name == "nt":
        return

    main_path = db_path
    if create_main:
        # O_EXCL: only a brand-new inode gets a descriptor. Opening an existing
        # file here and closing it would drop this process's POSIX locks on it.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            fd = os.open(main_path, flags, 0o600)
        except FileExistsError:
            pass
        except IsADirectoryError:
            # Not a database file at all; sqlite3.connect() raises the
            # canonical error for this, and a directory leaks no row data.
            return
        else:
            os.close(fd)

    for path in (
        main_path,
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    ):
        # fchmod on an ordinary fd of a pre-existing file cannot be used here:
        # close(fd) would release this process's POSIX locks on that inode,
        # stripping the locks of any live SQLite connection to the same database.
        # _chmod_pinned_inode never takes a lock-bearing descriptor.
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            if path == main_path and _is_operator_store_link(path, st):
                # A store moved to other storage and linked back (#145075): SQLite follows the link as
                # before, and the target keeps the mode its owner gave it.
                continue
            # Fail closed exactly like the O_NOFOLLOW create above: silently
            # skipping the link lets the caller's sqlite3.connect() follow it
            # and operate on whatever it points at (#109857).
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
        if not stat.S_ISREG(st.st_mode):
            continue
        _chmod_pinned_inode(path, 0o600)


def _close_time_checkpoint_configurable() -> bool:
    """Whether this runtime can switch off SQLite's close-time checkpoint (Python 3.12+ ``setconfig``)."""
    return (getattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE", None) is not None
            and hasattr(sqlite3.Connection, "setconfig"))
