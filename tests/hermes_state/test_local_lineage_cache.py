"""Regression for #143833: reuse reset projections without stale SQLite snapshots."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from hermes_state import SessionDB
from hermes_state_local import (
    _MULTI_SEGMENT_RECEIPTS_SQL, POLICY_PREFIX, _cached_local_lineage_index, local_lineage_index,
)


@pytest.fixture
def db(tmp_path):
    database = SessionDB(db_path=tmp_path / 'state.db')
    database.create_session('owner', source='cli')
    database.create_session('head', source='cli')
    assert database._conn is not None
    database._conn.execute("UPDATE sessions SET end_reason='session_reset' WHERE id='owner'")
    database._conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', (
        POLICY_PREFIX + 'owner', json.dumps({'session_id': 'owner', 'lineage': ['owner', 'head']})))
    database._conn.commit()
    yield database
    database.close()


def _receipt_scans(statements):
    return [sql for sql in statements if 'FROM state_meta' in sql and 'GLOB' in sql and POLICY_PREFIX in sql]


def test_unchanged_session_lists_and_counts_scan_receipts_once(db):
    statements = []
    with db._read_ctx() as conn:
        conn.set_trace_callback(statements.append)
    for _ in range(5):
        rows = db.list_sessions_rich(limit=10)
        assert [row['id'] for row in rows] == ['head']
        assert set(rows[0]['_lineage_ids']) == {'owner', 'head'}
        assert db.session_count(exclude_children=True) == 1
        assert db.session_count_by_source(exclude_children=True) == {'cli': 1}
    assert len(_receipt_scans(statements)) == 1


@pytest.mark.parametrize('mutation', ['extend', 'retire', 'end_reason', 'delete_head'])
def test_committed_writer_changes_refresh_the_pooled_reader(db, mutation):
    assert [row['id'] for row in db.list_sessions_rich()] == ['head']
    assert db._conn is not None
    if mutation == 'extend':
        db.create_session('tail', source='cli')
        db._conn.execute("UPDATE sessions SET end_reason='session_reset' WHERE id='head'")
        db._conn.execute('UPDATE state_meta SET value=? WHERE key=?', (
            json.dumps({'session_id': 'owner', 'lineage': ['owner', 'head', 'tail']}), POLICY_PREFIX + 'owner'))
        expected = {'tail'}
    elif mutation == 'retire':
        db._conn.execute('DELETE FROM state_meta WHERE key=?', (POLICY_PREFIX + 'owner',))
        expected = {'owner', 'head'}
    elif mutation == 'end_reason':
        db._conn.execute("UPDATE sessions SET end_reason='compression' WHERE id='owner'")
        expected = {'owner', 'head'}
    else:
        db._conn.execute("DELETE FROM sessions WHERE id='head'")
        expected = set()
    db._conn.commit()
    assert {row['id'] for row in db.list_sessions_rich()} == expected
    assert db.session_count(exclude_children=True) == len(expected)


@pytest.mark.parametrize('finish', ['commit', 'rollback'])
def test_same_connection_transactions_do_not_publish_intermediate_results(db, finish):
    conn = db._conn
    assert conn is not None
    before = _cached_local_lineage_index(db, conn)
    conn.execute('BEGIN')
    conn.execute('DELETE FROM state_meta WHERE key=?', (POLICY_PREFIX + 'owner',))
    assert _cached_local_lineage_index(db, conn) == (set(), {})
    getattr(conn, finish)()
    expected = (set(), {}) if finish == 'commit' else before
    assert _cached_local_lineage_index(db, conn) == expected
    # Same-connection autocommit writes must invalidate too (data_version alone cannot see them).
    conn.execute('INSERT OR REPLACE INTO state_meta(key,value) VALUES(?,?)', (
        POLICY_PREFIX + 'owner', json.dumps({'session_id': 'owner', 'lineage': ['owner', 'head']})))
    conn.commit()
    assert _cached_local_lineage_index(db, conn) == before


def test_read_snapshot_does_not_outlive_its_transaction(db):
    with db._read_ctx() as reader:
        before = _cached_local_lineage_index(db, reader)
        reader.execute('BEGIN')
        assert _cached_local_lineage_index(db, reader) == before
        assert db._conn is not None
        db._conn.execute('DELETE FROM state_meta WHERE key=?', (POLICY_PREFIX + 'owner',))
        db._conn.commit()
        assert _cached_local_lineage_index(db, reader) == before
        reader.rollback()
        assert _cached_local_lineage_index(db, reader) == (set(), {})


def test_commit_during_projection_is_not_cached_as_a_stable_result(db):
    statements = []
    changed = False
    with db._read_ctx() as reader:
        def trace(sql):
            nonlocal changed
            statements.append(sql)
            if not changed and 'SELECT id,end_reason' in sql:
                changed = True
                assert db._conn is not None
                db._conn.execute('DELETE FROM state_meta WHERE key=?', (POLICY_PREFIX + 'owner',))
                db._conn.commit()
        reader.set_trace_callback(trace)
        try:
            _cached_local_lineage_index(db, reader)
            assert changed
            assert _cached_local_lineage_index(db, reader) == (set(), {})
            assert _cached_local_lineage_index(db, reader) == (set(), {})
        finally:
            reader.set_trace_callback(None)
    assert len(_receipt_scans(statements)) == 2


def test_callers_cannot_mutate_the_cached_projection(db):
    with db._read_ctx() as reader:
        superseded, heads = _cached_local_lineage_index(db, reader)
        superseded.clear()
        heads['head'][1].append('foreign-session')
        heads.clear()
        assert _cached_local_lineage_index(db, reader) == ({'owner'}, {'head': ('owner', ['owner', 'head'])})


def test_connection_churn_is_bounded_and_other_databases_stay_isolated(db, tmp_path):
    # Real handles can churn independently of the pool without retaining an unbounded cache.
    conns = [sqlite3.connect(f'file:{db.db_path}?mode=ro', uri=True) for _ in range(12)]
    try:
        for conn in conns:
            assert _cached_local_lineage_index(db, conn)[0] == {'owner'}
        cache, _lock = db._local_lineage_cache
        assert len(cache) <= 8
        other = SessionDB(db_path=tmp_path / 'other.db')
        try:
            with other._read_ctx() as conn:
                assert _cached_local_lineage_index(other, conn) == (set(), {})
        finally:
            other.close()
    finally:
        for conn in conns:
            conn.close()


def test_concurrent_lists_keep_the_same_projection(db):
    barrier = Barrier(6)
    def read(_):
        barrier.wait(timeout=10)
        return [{row['id'] for row in db.list_sessions_rich()} for _ in range(5)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for result in pool.map(read, range(6)):
            assert result == [{'head'}] * 5


def test_read_only_legacy_database_needs_no_schema_change(tmp_path):
    path = tmp_path / 'legacy.db'
    conn = sqlite3.connect(path)
    conn.executescript('CREATE TABLE sessions(id TEXT PRIMARY KEY,end_reason TEXT);'
                       'CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT);')
    conn.executemany('INSERT INTO sessions VALUES(?,?)', [('old', 'session_reset'), ('new', None)])
    conn.execute('INSERT INTO state_meta VALUES(?,?)', (
        POLICY_PREFIX + 'old', json.dumps({'session_id': 'old', 'lineage': ['old', 'new']})))
    conn.commit()
    conn.close()
    before = path.read_bytes()
    db = SessionDB(db_path=path, read_only=True)
    try:
        with db._read_ctx() as reader:
            expected = ({'old'}, {'new': ('old', ['old', 'new'])})
            assert _cached_local_lineage_index(db, reader) == expected
            assert _cached_local_lineage_index(db, reader) == expected
    finally:
        db.close()
    assert path.read_bytes() == before


_OLD_RECEIPT_SCAN = ("SELECT key FROM state_meta NOT INDEXED WHERE key GLOB ? AND json_valid(value) "
                     "AND json_array_length(value, '$.lineage') > 1")


def _receipt(sid, lineage=None, entry=None, **extra):
    body = {'session_id': sid, 'entry': {'session_id': entry or (lineage or [sid])[-1]}, **extra}
    if lineage is not None:
        body['lineage'] = lineage
    return json.dumps(body)


def test_lookup_reads_the_route_index_not_every_receipt(db):
    """A session list or count must not JSON-parse every receipt's frozen config to find resets."""
    conn = db._conn
    plan = ' | '.join(row[-1] for row in conn.execute(f'EXPLAIN QUERY PLAN {_MULTI_SEGMENT_RECEIPTS_SQL}'))
    assert 'idx_state_meta_local_policy_route' in plan, plan


def test_indexed_lookup_returns_the_rows_of_the_full_receipt_parse(db):
    conn = db._conn
    rows = {
        'two': _receipt('two', ['two', 'three']),
        'three': _receipt('three', ['three', 'four', 'five']),
        'one': _receipt('one', ['one']),
        'no-lineage': _receipt('no-lineage'),
        'legacy': _receipt('legacy', entry='legacy'),
        'broken': '{not json',
        'no-entry': json.dumps({'session_id': 'no-entry', 'lineage': ['no-entry', 'next']}),
    }
    conn.executemany('INSERT INTO state_meta(key, value) VALUES(?, ?)',
                     ((POLICY_PREFIX + name, body) for name, body in rows.items()))
    conn.execute('INSERT INTO state_meta(key, value) VALUES(?, ?)',
                 ('gateway.api.binding.v1:x', json.dumps({'lineage': ['a', 'b'], 'entry': {'session_id': 'b'}})))
    conn.commit()
    indexed = sorted(json.loads(value)['session_id'] for (value,) in conn.execute(_MULTI_SEGMENT_RECEIPTS_SQL))
    scanned = sorted(key[len(POLICY_PREFIX):] for (key,) in conn.execute(_OLD_RECEIPT_SCAN, (POLICY_PREFIX + '*',)))
    assert indexed == scanned == ['no-entry', 'owner', 'three', 'two']


def test_lookup_parses_only_receipts_that_left_their_own_session(db):
    """Unrelated receipts' frozen configs are never parsed: count the JSON parses the lookup runs."""
    conn = db._conn
    conn.executemany('INSERT INTO state_meta(key, value) VALUES(?, ?)', (
        (POLICY_PREFIX + f'ordinary-{i}', _receipt(f'ordinary-{i}', [f'ordinary-{i}'], policy={'config_json': 'x' * 4096}))
        for i in range(400)))
    conn.commit()
    parses = 0

    def counting_json_valid(value):
        nonlocal parses
        parses += 1
        try:
            json.loads(value)
        except (TypeError, ValueError):
            return 0
        return 1

    # Shadows the built-in for statements prepared on this connection only; index entries keep
    # their stored values, so any call is a receipt the query read and parsed.
    conn.create_function('json_valid', 1, counting_json_valid, deterministic=True)
    try:
        assert local_lineage_index(conn) == ({'owner'}, {'head': ('owner', ['owner', 'head'])})
    finally:
        conn.create_function('json_valid', 1, None)
    assert parses <= 2, parses


def test_store_without_the_route_index_falls_back_to_the_full_parse(db):
    conn = db._conn
    conn.execute('DROP INDEX idx_state_meta_local_policy_route')
    conn.commit()
    assert local_lineage_index(conn) == ({'owner'}, {'head': ('owner', ['owner', 'head'])})
