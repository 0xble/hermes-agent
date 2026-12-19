"""Snapshot preparation and optimistic publication for in-place session compaction.

An expensive coverage proof (held history, a CAS held set, or many unresolved held dicts) is computed on an
independent read snapshot before the writer transaction opens, with a freshness token over the session's
revision columns and active-row identities. The writer transaction revalidates the token and, when it still
matches, commits on the prepared proof instead of recomputing it under the write lock; a changed session
releases the transaction and prepares again."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import sqlite3
import time
from typing import Any

from persistence.sqlite._holder import StoreHolder

# Below this width the original SQL content matches cost less than building an index
# and fencing a second read. Held-history/CAS proofs always use the snapshot.
UNRESOLVED_SNAPSHOT_THRESHOLD = 8


class CompactionSnapshotChanged(RuntimeError):
    """Retry preparation after releasing the writer transaction."""


def _session_freshness(conn: sqlite3.Connection, session_id: str) -> tuple:
    from persistence.sqlite.conversation._store.transcript_repair import _OWNED_COLUMNS

    session = conn.execute(
        'SELECT transcript_revision, runtime_revision, runtime_generation FROM sessions WHERE id = ?',
        (session_id,)).fetchone()
    # messages_transcript_revision_update fences UPDATEs to the large transcript bodies. Inserts and
    # deletes change the id set: supported writers never replace an existing id. Fence only the
    # remaining CAS/identity columns here, streamed into a digest so no payload copy rides across the commit.
    revision_columns = {'role', 'content', 'api_content', 'tool_calls', 'tool_call_id',
                        'tool_name', 'reasoning', 'reasoning_content', 'reasoning_details'}
    columns = ', '.join(dict.fromkeys(('id', 'timestamp', 'message_uid', 'tool_call_uid',
                                      *(c for c in _OWNED_COLUMNS if c not in revision_columns))))
    digest = hashlib.blake2b(digest_size=16)
    for row in conn.execute(
            f'SELECT {columns} FROM messages WHERE session_id = ? AND active = 1 ORDER BY +id', (session_id,)):
        digest.update(repr(tuple(row)).encode('utf-8', 'surrogatepass'))
    return (tuple(session) if session is not None else None, digest.digest())


@dataclass
class PreparedCompaction:
    session_id: str
    freshness: tuple
    coverage: tuple[list[int], set[int]] | None
    elapsed_s: float
    error: Exception | None = None

    def validate(self, conn: sqlite3.Connection) -> None:
        if self.freshness != _session_freshness(conn, self.session_id):
            raise CompactionSnapshotChanged('session changed after compaction preparation')


def prepare_compaction(holder: StoreHolder, conn, session_id, covered_ids, unresolved_held, watermark,
                       held_messages, held_for_cas):
    """The held-history and CAS gates, then the coverage proof, on ``conn`` (writer or snapshot reader)."""
    from persistence.sqlite.conversation._store.coverage import _proved_coverage, _raise_if_unheld_summary
    from persistence.sqlite.conversation._store.prune_rewrite import held_row_mismatches
    if held_messages is not None:
        _raise_if_unheld_summary(holder, conn, session_id, held_messages)
    # The in-transaction half of the lease-less staleness gate (#124102): the caller's precheck runs
    # outside the write lock, so re-verify on the connection the proof reads, before any row moves.
    if held_for_cas and held_row_mismatches(holder, conn, session_id, held_for_cas):
        from persistence.sqlite._state.errors import HeldRowRewrittenError
        raise HeldRowRewrittenError(
            f"a held row of session {session_id} was rewritten in place before the commit")
    return _proved_coverage(holder, conn, session_id, covered_ids, unresolved_held, watermark)


@contextmanager
def _compaction_reader(holder: StoreHolder):
    conn = holder._checkout_read_conn(independent=True)
    if conn is None:
        raise sqlite3.OperationalError('compaction independent reader unavailable')
    try:
        yield conn
    finally:
        holder._return_read_conn(conn)


def snapshot_compaction(holder: StoreHolder, session_id: str, options: dict) -> PreparedCompaction | None:
    """The freshness token and proof read on one independent snapshot, or None to prove in the writer."""
    from agent.context_compressor import StaleHeldHistory
    from persistence.sqlite._state.errors import HeldRowRewrittenError

    def read(conn):
        started = time.monotonic()
        error = None
        conn.execute('BEGIN')
        try:
            # The token and proof must describe the same SQLite snapshot.
            freshness = _session_freshness(conn, session_id)
            try:
                coverage = prepare_compaction(holder, conn, session_id, options['covered_ids'],
                    options['unresolved_held'], options['watermark'], options['held_messages'],
                    options['held_for_cas'])
            except (StaleHeldHistory, HeldRowRewrittenError) as exc:
                # Preserve lease error precedence, and revalidate before trusting a rejection.
                # A traceback would retain the proof's fetched payload rows across publication.
                coverage, error = None, exc.with_traceback(None)
        finally:
            conn.rollback()
        return PreparedCompaction(session_id, freshness, coverage, time.monotonic() - started, error)

    try:
        return holder._read_retrying_ioerr(read, read_context=lambda: _compaction_reader(holder))
    except sqlite3.Error:
        # Reader failures have already used the pool's retry/classification policy. The writer
        # transaction is the authoritative fallback and still surfaces a real storage failure.
        return None


def execute_prepared_compaction(holder: StoreHolder, write, session_id: str, options: dict):
    """Run ``write(prepared)`` (the writer transaction), preparing an expensive proof on a snapshot first;
    a session that changed in between is prepared again, the last attempt proving in the writer."""
    expensive = (options['held_messages'] is not None or options['held_for_cas'] is not None
                 or (options['covered_ids'] is not None
                     and len(options['unresolved_held'] or ()) > UNRESOLVED_SNAPSHOT_THRESHOLD))
    for attempt in range(3):
        prepared = snapshot_compaction(holder, session_id, options) if expensive and attempt < 2 else None
        try:
            return write(prepared)
        except CompactionSnapshotChanged:
            if attempt == 2:
                raise
    raise AssertionError('unreachable')


def compaction_proof(holder: StoreHolder, conn, session_id: str, prepared: Any, covered_ids, unresolved_held,
                     watermark, held_messages, held_for_cas):
    """The writer transaction's proof: the prepared one after revalidation, else computed on ``conn``."""
    if prepared is None:
        return prepare_compaction(holder, conn, session_id, covered_ids, unresolved_held, watermark,
                                  held_messages, held_for_cas)
    prepared.validate(conn)
    if prepared.error is not None:
        raise prepared.error
    return prepared.coverage
