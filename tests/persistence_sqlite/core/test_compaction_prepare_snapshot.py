"""Common-case preparation releases the writer, and stale snapshots cannot publish."""

from contextlib import closing
from types import SimpleNamespace
import sqlite3
import threading
import time

import pytest

from persistence.sqlite.conversation._store.transcript_repair import _OWNED_COLUMNS
from hermes_state_publication import publication_metrics
from persistence.sqlite import _holder
from persistence.sqlite.conversation._store import coverage, prune_rewrite
from persistence.sqlite.conversation._store import messages as transcript
from persistence.sqlite.conversation._store.sessions import create_session
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def _open(tmp_path):
    """``(store, holder)`` on the store under *tmp_path*."""
    store = open_persistence(profile_scope(home=tmp_path))
    return store, raw_holder(store)


def test_large_compaction_excludes_preparation_from_write_hold(tmp_path, monkeypatch):
    store, db = _open(tmp_path)
    try:
        create_session(db, 'topic', source='test')
        transcript.append_messages_batch(db, 'topic', [
            {'role': 'user' if i % 2 == 0 else 'assistant', 'content': f'original {i}'}
            for i in range(5000)])
        held = transcript.get_messages_as_conversation(db, 'topic', include_row_ids=True)
        now = [100.0]
        clock = SimpleNamespace(**{key: getattr(time, key) for key in dir(time) if not key.startswith('_')})
        clock.monotonic = lambda: now[0]
        monkeypatch.setattr(_holder, 'time', clock)  # the write-hold clock
        real_coverage = coverage._proved_coverage
        preparations = []
        content_read_counts = []
        writer_available = []
        checks = []
        for module, method in ((coverage, '_raise_if_unheld_summary'), (prune_rewrite, 'held_row_mismatches')):
            original_check = getattr(module, method)
            def check(*args, original_check=original_check):
                checks.append(db._conn.in_transaction)
                return original_check(*args)
            monkeypatch.setattr(module, method, check)

        def prepare(holder, *args):
            preparations.append(db._conn.in_transaction)
            def probe_writer():
                acquired = db._lock.acquire(blocking=False)
                writer_available.append(acquired)
                if acquired:
                    db._lock.release()
            probe = threading.Thread(target=probe_writer)
            probe.start()
            probe.join(10)
            assert not probe.is_alive()
            now[0] += 7.0  # Deterministic CPU cost, independent of machine load.
            statements = []
            args[0].set_trace_callback(statements.append)
            try:
                result = real_coverage(holder, *args)
            finally:
                args[0].set_trace_callback(None)
            content_reads = [sql for sql in statements if sql.startswith('SELECT id') and 'FROM messages' in sql]
            content_read_counts.append(len(content_reads))
            return result

        monkeypatch.setattr(coverage, '_proved_coverage', prepare)
        with publication_metrics(30) as metrics:
            transcript.archive_and_compact(db, 'topic', [{'role': 'user', 'content': 'summary'}],
                covered_ids=[], unresolved_held=[{k: v for k, v in m.items() if k != '_row_id'} for m in held],
                held_messages=held, held_for_cas=held)
        assert metrics['publish_hold_ms'] == 0, 'preparation time was charged to the write lock'
        assert checks == [False, False], 'held-history or CAS comparison owned the write lock'
        assert preparations == [False], 'preparation ran inside BEGIN IMMEDIATE'
        assert writer_available == [True], 'preparation blocked same-process writers'
        assert content_read_counts == [1], 'coverage repeatedly scanned active content'
        assert [m['content'] for m in transcript.get_messages(db, 'topic')] == ['summary']
    finally:
        store.close()


@pytest.mark.parametrize('mutation', ['append', 'external_append', 'rewrite', 'lease_loss'])
def test_compaction_reprepares_or_refuses_changed_snapshot(tmp_path, monkeypatch, mutation):
    from persistence.sqlite._state.errors import CompressionLeaseLostError, HeldRowRewrittenError

    store, db = _open(tmp_path)
    try:
        create_session(db, 'topic', source='test')
        transcript.append_messages_batch(db, 'topic', [
            {'role': 'user', 'content': 'question'}, {'role': 'assistant', 'content': 'answer'}])
        held = transcript.get_messages_as_conversation(db, 'topic', include_row_ids=True)
        watermark = transcript.get_active_message_watermark(db, 'topic')
        original = coverage._proved_coverage
        attempts = []
        fold_selections = []
        original_fold = transcript._begin_display_fold
        def begin_fold(holder, conn, plan):
            result = original_fold(holder, conn, plan)
            fold_selections.append(type(result).__name__)
            return result
        monkeypatch.setattr(transcript, '_begin_display_fold', begin_fold)
        if mutation == 'lease_loss':
            assert store.coordination.try_acquire_compression_lock(session_id='topic', holder='holder')

        def prepare(*args):
            result = original(*args)
            attempts.append(True)
            assert not db._conn.in_transaction, 'concurrent writes are blocked during preparation'
            if len(attempts) == 1:
                if mutation == 'lease_loss':
                    store.coordination.release_compression_lock(session_id='topic', holder='holder')
                elif mutation == 'external_append':
                    with closing(sqlite3.connect(db.db_path)) as other, other:
                        other.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                                      ('topic', 'user', 'concurrent 1', 1700000000))
                elif mutation == 'rewrite':
                    transcript.set_user_message_content(db, 'topic', held[0]['_row_id'], 'edited question')
                else:
                    transcript.append_message(db, 'topic', 'user', f'concurrent {len(attempts)}')
            return result

        monkeypatch.setattr(coverage, '_proved_coverage', prepare)
        summary = {'role': 'user', 'content': 'summary'}
        def compact():
            return transcript.archive_and_compact(db, 'topic', [summary], watermark=watermark,
                lock_holder='holder' if mutation == 'lease_loss' else None,
                covered_ids=[m['_row_id'] for m in held], held_messages=held, held_for_cas=held)

        if mutation == 'lease_loss':
            with pytest.raises(CompressionLeaseLostError):
                compact()
            assert len(attempts) == 1
        elif mutation == 'rewrite':
            with pytest.raises(HeldRowRewrittenError):
                compact()
            assert transcript.get_messages(db, 'topic')[0]['content'] == 'edited question'
        else:
            assert compact() == 2
            assert len(attempts) == 2
            assert fold_selections == ['_AffectedFold'], 'retry reused stale display preparation'
            assert [m['content'] for m in transcript.get_messages(db, 'topic')] == ['summary', 'concurrent 1']
    finally:
        store.close()


@pytest.mark.parametrize('column', list(dict.fromkeys(
    (*_OWNED_COLUMNS, 'role', 'timestamp', 'message_uid', 'tool_call_uid', 'active'))))
def test_snapshot_fences_every_proof_column_without_retaining_payload(tmp_path, column):
    from persistence.sqlite.conversation._store.compaction_prepare import CompactionSnapshotChanged, snapshot_compaction

    with closing(open_persistence(profile_scope(home=tmp_path))) as store:
        db = raw_holder(store)
        create_session(db, 'topic', source='test')
        transcript.append_message(db, 'topic', 'user', 'body ' * 5000)
        held = transcript.get_messages_as_conversation(db, 'topic', include_row_ids=True)
        prepared = snapshot_compaction(db, 'topic', dict(covered_ids=[held[0]['_row_id']],
            unresolved_held=[], watermark=None, held_messages=held, held_for_cas=held))
        assert len(repr(prepared.freshness)) < 200
        value = {'role': 'assistant', 'active': 0, 'timestamp': 123.0, 'token_count': 123,
                 'observed': 1, '_compressed_summary': 1}.get(column, '[]')
        with closing(sqlite3.connect(db.db_path)) as writer, writer:
            writer.execute(f'UPDATE messages SET {column} = ? WHERE session_id = ?', (value, 'topic'))
        with pytest.raises(CompactionSnapshotChanged):
            prepared.validate(db._conn)
        if column == 'content':
            from persistence.sqlite._state.errors import HeldRowRewrittenError

            rejected = snapshot_compaction(db, 'topic', dict(covered_ids=[held[0]['_row_id']],
                unresolved_held=[], watermark=None, held_messages=held, held_for_cas=held))
            assert isinstance(rejected.error, HeldRowRewrittenError)
            assert rejected.error.__traceback__ is None
            assert rejected.error.__context__ is None
            assert rejected.error.__cause__ is None
