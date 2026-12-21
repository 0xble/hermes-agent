"""``StateMetaRepository`` on SQLite: the ``state_meta`` key/value rows, read and written through the store holder's
own ``get_meta``, ``set_meta`` and ``list_meta_prefix``."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, Optional

from persistence.housekeeping.state_meta import StateMetaEntry

from .._backend import SQLiteStore, register_repository, translated

__all__ = ["SQLiteStateMetaRepository"]


class SQLiteStateMetaRepository:
    """Core-owned bookkeeping keys of the bound profile's ``state.db``."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    def get(self, key: str) -> Optional[str]:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            return self._store.holder().get_meta(key)

    def set(self, key: str, value: str) -> None:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            self._store.holder().set_meta(key, value)

    def update(self, key: str, mutate: Callable[[Optional[str]], tuple[Optional[str], Any]]) -> Any:
        if not key:
            raise ValueError("state_meta key must be non-empty")

        def write(conn):
            row = conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()
            value, result = mutate(row[0] if row else None)
            if value is None:
                conn.execute("DELETE FROM state_meta WHERE key=?", (key,))
            else:
                conn.execute("INSERT INTO state_meta(key,value) VALUES(?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            return result

        with translated():
            return self._store.holder()._execute_write(write)

    def transaction(self, fn: Callable[[Any], Any]) -> Any:
        holder = self._store.holder()
        with translated():
            return holder._execute_write(lambda conn: fn(_Cursor(holder, conn)))

    def read(self, fn: Callable[[Any], Any]) -> Any:
        holder = self._store.holder()

        @contextmanager
        def independent_reader():
            # A pooled read-only connection of its own: never the writer connection under the write lock.
            conn = holder._checkout_read_conn(independent=True)
            if conn is None:  # the read pool is at its ceiling: the ordinary read path
                with holder._read_ctx() as fallback:
                    yield fallback
                return
            try:
                yield conn
            finally:
                holder._return_read_conn(conn)

        def snapshot(conn):
            began = not conn.in_transaction
            if began:
                conn.execute("BEGIN")  # one snapshot for every statement fn runs
            try:
                return fn(_ReadCursor(conn))
            finally:
                if began and conn.in_transaction:
                    conn.execute("ROLLBACK")

        with translated():
            return holder._read_retrying_ioerr(snapshot, read_context=independent_reader)

    def replace(self, key: str, expected: str, value: str) -> bool:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            return self._store.holder().replace_meta(key, expected, value)

    def set_at_admission_boundary(self, key: str, encode: Callable[[int], str], *, expected: str | None = None) -> bool:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        with translated():
            holder = self._store.holder()

            def write(conn):
                # BEGIN IMMEDIATE orders the marker and the pause together with every admit.
                seq = _latest_admission_seq(conn)
                if expected is None:
                    holder.set_meta(key, encode(seq), cursor=conn.cursor())
                    return True
                return conn.execute("UPDATE state_meta SET value = ? WHERE key = ? AND value = ?",
                                    (encode(seq), key, expected)).rowcount == 1

            return holder._execute_write(write)

    def list_prefix(self, prefix: str) -> tuple[StateMetaEntry, ...]:
        if not prefix:
            raise ValueError("state_meta prefix must be non-empty")
        with translated():
            rows = self._store.holder().list_meta_prefix(prefix)
        # The store's LIKE folds ASCII case and returns stored (rowid) order.
        return tuple(StateMetaEntry(key, value) for key, value in rows)


def _latest_admission_seq(conn) -> int:
    return conn.execute("SELECT COALESCE(MAX(seq), 0) FROM session_admissions").fetchone()[0]


class _Cursor:
    """``StateMetaCursor`` over the open write's connection."""

    def __init__(self, holder: Any, conn: Any) -> None:
        self._holder, self._conn = holder, conn

    def get(self, key: str) -> Optional[str]:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        row = self._conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        self._holder.set_meta(key, value, cursor=self._conn)

    def delete(self, key: str) -> None:
        self._conn.execute("DELETE FROM state_meta WHERE key=?", (key,))

    def latest_admission_seq(self) -> int:
        return _latest_admission_seq(self._conn)

    def execute(self, sql: str, params: Any = ()) -> Any:
        return self._conn.execute(sql, params)

    def executemany(self, sql: str, rows: Any) -> Any:
        return self._conn.executemany(sql, rows)


class _ReadCursor:
    """``StateMetaCursor`` over a read snapshot: reads only."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def get(self, key: str) -> Optional[str]:
        if not key:
            raise ValueError("state_meta key must be non-empty")
        row = self._conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def latest_admission_seq(self) -> int:
        return _latest_admission_seq(self._conn)

    def execute(self, sql: str, params: Any = ()) -> Any:
        return self._conn.execute(sql, params)

    def _refuse(self, *_args: Any) -> None:
        raise TypeError("a state_meta read snapshot does not write; use transaction()")

    set = delete = executemany = _refuse


register_repository("state_meta", SQLiteStateMetaRepository)
