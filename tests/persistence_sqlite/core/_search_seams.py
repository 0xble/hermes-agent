"""Seams the recall tests share: the session_search tool reading through a holder the test holds, and a hook on
every statement the holder's read path runs."""

import json

from tests.persistence_sqlite.core._lent_store import lent_store
from tools.session_search_tool import session_search


def recall(db, **kwargs):
    """The session_search tool's JSON answer, reading through ``db`` itself."""
    return json.loads(session_search(db=db, persistence=lent_store(db), **kwargs))


class _HookedConnection:
    """A read connection whose statements matching ``when(sql)`` call ``action(sql)`` first."""

    def __init__(self, conn, when, action):
        self._conn, self._when, self._action = conn, when, action

    def execute(self, sql, *args):
        if self._when(sql):
            self._action(sql)
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def intercept_reads(monkeypatch, db, when, action):
    """Hook every statement the holder's read path runs (``_read_one`` / ``_read_all`` / MATCH reads)."""
    original = db._read_retrying_ioerr

    def wrapped(fn, **kwargs):
        return original(lambda conn: fn(_HookedConnection(conn, when, action)), **kwargs)

    monkeypatch.setattr(db, "_read_retrying_ioerr", wrapped)


def raising(exc_type, message):
    """An ``intercept_reads`` action raising ``exc_type(message)``."""
    def action(_sql):
        raise exc_type(message)
    return action
