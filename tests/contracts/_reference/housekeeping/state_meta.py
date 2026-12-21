"""In-memory reference implementation of ``StateMetaRepository`` (test fixture).

Registered onto the assembled backend as the ``state_meta`` attribute per the append-only extension contract in ``backend.py``. Keys live under the ``"state_meta"`` key of the owning scope's namespace, so cross-scope isolation is structural. The sessions reference reads the same table for the retag gate (``retag_worker_sessions``), which is why the table name is shared through :func:`state_meta_table` instead of duplicated.
"""

from __future__ import annotations

import string
from typing import Any, Callable, Dict, Optional

from persistence import ProfileScope
from persistence.housekeeping.state_meta import StateMetaEntry

from ..backend import InMemoryBackend, register_repository

__all__ = ["InMemoryStateMetaRepository", "state_meta_table"]

_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _fold(text: str) -> str:
    """ASCII letters lowered, every other character kept: the case rule of SQLite's built-in ``LIKE``."""
    return text.translate(_ASCII_LOWER)


def state_meta_table(backend: InMemoryBackend, scope: ProfileScope) -> dict[str, str]:
    """The scope's meta table, created on first touch; shared with the sessions reference's retag gate."""
    table: dict[str, str] = backend.scope_store(scope).setdefault("state_meta", {})
    return table


def require_key(key: str) -> None:
    """The boundary's input-shape check: an empty key is a caller error, never a store row."""
    if not key:
        raise ValueError("state_meta key must be non-empty")


class InMemoryStateMetaRepository:
    """See module docstring; semantics follow persistence/housekeeping/state_meta.py exactly."""

    def __init__(self, backend: InMemoryBackend) -> None:
        self._backend = backend

    def get(self, key: str) -> Optional[str]:
        scope = self._backend.scope
        require_key(key)
        return state_meta_table(self._backend, scope).get(key)

    def set(self, key: str, value: str) -> None:
        scope = self._backend.scope
        require_key(key)
        state_meta_table(self._backend, scope)[key] = value

    def update(self, key: str, mutate: Callable[[Optional[str]], tuple[Optional[str], Any]]) -> Any:
        scope = self._backend.scope
        require_key(key)
        table = state_meta_table(self._backend, scope)
        new, result = mutate(table.get(key))
        if new is None:
            table.pop(key, None)
        else:
            table[key] = new
        return result

    def _latest_admission_seq(self) -> int:
        from .._authority import authority_state
        state = authority_state(self._backend, self._backend.scope)
        with state.guarded():
            return state.snapshot["meta"].get("admissions_seq", 0)

    def transaction(self, fn: Callable[[Any], Any]) -> Any:
        import copy
        table = state_meta_table(self._backend, self._backend.scope)
        staged = copy.deepcopy(table)

        seq = self._latest_admission_seq()

        class _Cursor:
            def latest_admission_seq(self):
                return seq

            def get(self, key):
                require_key(key)
                return staged.get(key)

            def set(self, key, value):
                require_key(key)
                staged[key] = value

            def delete(self, key):
                staged.pop(key, None)

            def execute(self, sql, params=()):
                raise NotImplementedError("the in-memory reference has no SQL")

            executemany = execute

        result = fn(_Cursor())
        table.clear()
        table.update(staged)
        return result

    def read(self, fn: Callable[[Any], Any]) -> Any:
        table = state_meta_table(self._backend, self._backend.scope)

        seq = self._latest_admission_seq()

        class _ReadCursor:
            def latest_admission_seq(self):
                return seq

            def get(self, key):
                require_key(key)
                return table.get(key)

            def execute(self, sql, params=()):
                raise NotImplementedError("the in-memory reference has no SQL")

            def set(self, *_args):
                raise TypeError("a state_meta read snapshot does not write; use transaction()")

            delete = executemany = set

        return fn(_ReadCursor())

    def replace(self, key: str, expected: str, value: str) -> bool:
        scope = self._backend.scope
        require_key(key)
        table = state_meta_table(self._backend, scope)
        if table.get(key) != expected:
            return False
        table[key] = value
        return True

    def set_at_admission_boundary(self, key: str, encode: Callable[[int], str], *, expected: str | None = None) -> bool:
        from .._authority import authority_state

        require_key(key)
        state = authority_state(self._backend, self._backend.scope)
        with state.guarded():
            if expected is not None and self.get(key) != expected:
                return False
            self.set(key, encode(state.snapshot["meta"].get("admissions_seq", 0)))
            return True

    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
        scope = self._backend.scope
        require_key(prefix)
        table = state_meta_table(self._backend, scope)
        folded = _fold(prefix)
        # Insertion order (``set`` on a stored key keeps its place), as the SQLite table scan reads.
        return tuple(StateMetaEntry(key=key, value=value) for key, value in table.items() if _fold(key[:len(prefix)]) == folded)


register_repository("state_meta", InMemoryStateMetaRepository)
