"""Compaction publishes despite unrelated writes or an unavailable optimistic reader."""

import sqlite3
import threading

import pytest

from persistence.sqlite.conversation._store.compaction_prepare import UNRESOLVED_SNAPSHOT_THRESHOLD
from persistence.sqlite.conversation._store import coverage
from persistence.sqlite.conversation._store.messages import (
    append_message,
    append_messages_batch,
    archive_and_compact,
    get_active_message_watermark,
    get_messages,
    get_messages_as_conversation,
)
from persistence.sqlite.conversation._store.sessions import create_session
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


@pytest.fixture
def store(tmp_path):
    handle = open_persistence(profile_scope(home=tmp_path))
    try:
        yield handle
    finally:
        handle.close()


@pytest.fixture
def compaction_db(store):
    db = raw_holder(store)
    create_session(db, 'topic', source='test')
    create_session(db, 'other', source='test')
    append_messages_batch(db, 'topic', [
        {'role': 'user', 'content': 'question'}, {'role': 'assistant', 'content': 'answer'}])
    return db


def compact(db):
    held = get_messages_as_conversation(db, 'topic', include_row_ids=True)
    return archive_and_compact(db, 'topic', [{'role': 'user', 'content': 'summary'}],
        watermark=get_active_message_watermark(db, 'topic'),
        covered_ids=[m['_row_id'] for m in held], held_messages=held, held_for_cas=held)


@pytest.mark.parametrize('target', ['other', 'topic'])
def test_compaction_publishes_during_concurrent_appends(compaction_db, monkeypatch, target):
    db = compaction_db
    original = coverage._proved_coverage
    preparations = []
    errors = []

    def prepare(*args):
        result = original(*args)
        locked = db._conn.in_transaction
        preparations.append(locked)
        if not locked:
            def append():
                try:
                    append_message(db, target, 'user', f'concurrent {len(preparations)}')
                except Exception as exc:
                    errors.append(exc)
            writer = threading.Thread(target=append)
            writer.start()
            writer.join(10)
            assert not writer.is_alive(), 'preparation held the writer lock'
            assert not errors
        return result

    monkeypatch.setattr(coverage, '_proved_coverage', prepare)
    count = compact(db)
    expected_tail = [] if target == 'other' else ['concurrent 1', 'concurrent 2']
    assert count == 1 + len(expected_tail)
    assert [m['content'] for m in get_messages(db, 'topic')] == ['summary', *expected_tail]
    assert preparations == ([False] if target == 'other' else [False, False, True])


def test_compaction_prepares_in_lock_without_reader(compaction_db, monkeypatch):
    db = compaction_db
    checkout = db._checkout_read_conn
    original = coverage._proved_coverage
    preparations = []

    def prepare(*args):
        preparations.append(db._conn.in_transaction)
        return original(*args)

    monkeypatch.setattr(db, '_checkout_read_conn',
                        lambda **kw: None if kw.get('independent') else checkout(**kw))
    monkeypatch.setattr(coverage, '_proved_coverage', prepare)
    assert compact(db) == 1
    assert preparations == [True]
    assert [m['content'] for m in get_messages(db, 'topic')] == ['summary']


@pytest.mark.parametrize('persistent', [False, True])
def test_compaction_retries_read_ioerr_then_falls_back(compaction_db, monkeypatch, persistent):
    from persistence.sqlite import _holder
    from persistence.sqlite._holder import _READ_ONLY_IOERR_RETRY_ATTEMPTS

    db = compaction_db
    original = coverage._proved_coverage
    preparations = []
    readers = []
    classified = []
    note_error = _holder.note_storage_error

    def classify(path, exc):
        classified.append(exc)
        return note_error(path, exc)

    def prepare(*args):
        locked = db._conn.in_transaction
        preparations.append(locked)
        if not locked:
            readers.append(args[1])
        if not locked and (persistent or len(preparations) == 1):
            raise sqlite3.OperationalError('disk I/O error')
        return original(*args)

    monkeypatch.setattr(coverage, '_proved_coverage', prepare)
    monkeypatch.setattr(_holder, 'note_storage_error', classify)  # the holder's own binding
    assert compact(db) == 1
    expected = [False] * (_READ_ONLY_IOERR_RETRY_ATTEMPTS + 1) + [True] if persistent else [False, False]
    assert preparations == expected
    assert len(set(readers)) == 1, 'IOERR retries reopened the pooled reader'
    assert len(classified) == int(persistent)
    assert [m['content'] for m in get_messages(db, 'topic')] == ['summary']


def test_coverage_null_role_matches_sql_semantics(compaction_db):
    db = compaction_db
    # Legacy stores may have nullable roles. The indexed proof must agree with role = NULL.
    with sqlite3.connect(':memory:') as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT, content TEXT, active INTEGER)')
        conn.execute("INSERT INTO messages VALUES (1, 'topic', NULL, 'legacy', 1)")
        unresolved = {'role': None, 'content': 'legacy'}
        assert coverage._matching_active_ids(db, conn, 'topic', unresolved) == []
        assert coverage._proved_coverage(db, conn, 'topic', [], [unresolved]) == ([], set())


@pytest.mark.parametrize('unresolved_count', [
    0, 1, UNRESOLVED_SNAPSHOT_THRESHOLD, UNRESOLVED_SNAPSHOT_THRESHOLD + 1])
def test_lease_preparation_only_snapshots_expensive_coverage(compaction_db, store, monkeypatch, unresolved_count):
    db = compaction_db
    assert store.coordination.try_acquire_compression_lock(session_id='topic', holder='holder')
    original = coverage._proved_coverage
    preparations = []

    def prepare(*args):
        preparations.append(db._conn.in_transaction)
        return original(*args)

    monkeypatch.setattr(coverage, '_proved_coverage', prepare)
    assert archive_and_compact(db, 'topic', [{'role': 'user', 'content': 'summary'}],
        lock_holder='holder', covered_ids=[], unresolved_held=[
            {'role': 'user', 'content': 'never persisted'} for _ in range(unresolved_count)]) == 3
    assert preparations == [unresolved_count <= UNRESOLVED_SNAPSHOT_THRESHOLD]
    assert [m['content'] for m in get_messages(db, 'topic')] == ['summary', 'question', 'answer']
