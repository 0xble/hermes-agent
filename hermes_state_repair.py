"""Compatibility exports for legacy raw state.db openers."""

from persistence.sqlite._state.repair import preflight_db_writability
from persistence.sqlite._state.repair import _release_auto_maintenance_lock, _try_acquire_auto_maintenance_lock
from sqlite_support import apply_durability_barriers

__all__ = [
    "_release_auto_maintenance_lock",
    "_try_acquire_auto_maintenance_lock",
    "apply_durability_barriers",
    "preflight_db_writability",
]
