"""Every local-receipt writer stores the frozen config once, and old inline rows still read.

The shared form (``policy.config_ref``) is what stops ``gateway.local_policy.v1:*`` growing by a
whole profile config per session. These tests drive the real writers, not ``encode_receipt``
alone: creation, policy commit, lineage advance and branch.
"""
from dataclasses import asdict
import json


from persistence.core.canonical import canonical_json
from persistence.sqlite._state.local_receipt import CONFIG_PREFIX
from persistence.sqlite.authority._local import commit_local_session, local_receipt
from persistence.sqlite.conversation._store.local import POLICY_PREFIX
from persistence_assembly import open_persistence, profile_scope
from tests.fakes.runtime_owner import begin_runtime_epoch as _begin_owned_runtime_epoch
from tests.fixtures.storage_holder import raw_holder


def _open(tmp_path):
    from contextlib import contextmanager

    @contextmanager
    def opened():
        with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
            yield raw_holder(store)
    return opened()


def _create(db, epoch, request_id):
    from gateway.config import Platform
    from gateway.session import SessionEntry, SessionSource
    from gateway.session_lifecycle import _now
    from persistence.authority.bindings import local_session_id as local_identity
    from gateway.session_policy import build_policy

    sid = local_identity('profile', 'human', request_id)
    source = SessionSource(platform=Platform.LOCAL, chat_id=sid, user_id='human', chat_type='dm')
    now = _now()
    entry = SessionEntry('local:' + sid, sid, now, now, origin=source, platform=Platform.LOCAL)
    policy = build_policy({'source': 'cli', 'cwd': '/tmp', 'model': 'm', 'toolsets': []},
                          {'platform_toolsets': {'cli': []}}, private_secrets={})
    commit_local_session(db, epoch=epoch, receipt={
        'profile_id': 'profile', 'principal_id': 'human', 'request_id': request_id, 'session_id': sid,
        'route': entry.session_key, 'entry': entry.to_dict(), 'policy': asdict(policy)},
        client_request=None, created_source=None)
    # The stored receipt is JSON: tuples come back as lists, so compare against the JSON form.
    return sid, json.loads(canonical_json(asdict(policy)))


def _raw_policy(db, sid):
    with db._read_ctx() as conn:
        row = conn.execute('SELECT value FROM state_meta WHERE key=?', (POLICY_PREFIX + sid,)).fetchone()
    return json.loads(row[0])['policy']


def _config_rows(db):
    with db._read_ctx() as conn:
        return conn.execute('SELECT COUNT(*) FROM state_meta WHERE key GLOB ?', (CONFIG_PREFIX + '*',)).fetchone()[0]


def test_create_stores_a_config_ref_and_decodes_inline(tmp_path):
    with _open(tmp_path) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        sid, policy = _create(db, epoch, 'r1')

        stored = _raw_policy(db, sid)
        assert 'config_json' not in stored
        assert len(stored['config_ref']) == 64
        assert local_receipt(db, sid)['policy'] == policy


def test_two_sessions_with_the_same_config_share_one_config_row(tmp_path):
    with _open(tmp_path) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        first, policy = _create(db, epoch, 'r1')
        second, _ = _create(db, epoch, 'r2')

        assert _config_rows(db) == 1
        assert local_receipt(db, second)['policy'] == policy
        assert _raw_policy(db, first)['config_ref'] == _raw_policy(db, second)['config_ref']


def test_policy_commit_keeps_the_shared_form(tmp_path):
    from persistence.sqlite.authority._runtime_picks import _commit_policy
    from persistence.sqlite.authority._runtime_picks import local_snapshot

    with _open(tmp_path) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        sid, _ = _create(db, epoch, 'r1')
        with db._read_ctx() as conn:
            snapshot = local_snapshot(db, conn, sid)
        changed = {**snapshot['receipt']['policy'], 'model': 'other'}
        prepared = {'snapshot': snapshot, 'policy': changed}
        db._execute_write(lambda conn: _commit_policy(db, conn, sid, prepared), session_ids=(sid,))

        stored = _raw_policy(db, sid)
        assert 'config_json' not in stored and len(stored['config_ref']) == 64
        assert _config_rows(db) == 1
        assert local_receipt(db, sid)['policy'] == changed


def test_lineage_commit_of_a_legacy_inline_receipt_stores_the_shared_form(tmp_path):
    from persistence.sqlite.conversation._store.local_lineage import _commit_local_target

    _json = canonical_json

    with _open(tmp_path) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        sid, policy = _create(db, epoch, 'r1')
        # A receipt written before the shared form: inline config, no ref.
        legacy = local_receipt(db, sid)
        db._execute_write(lambda conn: conn.execute(
            'UPDATE state_meta SET value=? WHERE key=?', (_json(legacy), POLICY_PREFIX + sid)), session_ids=(sid,))
        assert 'config_json' in _raw_policy(db, sid)

        db._execute_write(lambda conn: _commit_local_target(conn, legacy, legacy['entry']),
                          session_ids=(sid,))

        stored = _raw_policy(db, sid)
        assert 'config_json' not in stored and len(stored['config_ref']) == 64
        assert local_receipt(db, sid)['policy'] == policy


def test_branch_copies_the_shared_config_instead_of_a_second_inline_copy(tmp_path):
    from persistence.sqlite.authority._mutation_publish import branch_in_transaction

    with _open(tmp_path) as db:
        epoch = _begin_owned_runtime_epoch(db, instance_id='owner')
        sid, policy = _create(db, epoch, 'r1')
        _, result = db._execute_write(lambda conn: branch_in_transaction(db, conn, sid, {}), session_ids=(sid,))
        child = result['branched_session_id']

        stored = _raw_policy(db, child)
        assert 'config_json' not in stored and len(stored['config_ref']) == 64
        assert _config_rows(db) == 1
        branched = local_receipt(db, child)['policy']
        assert branched['config_json'] == policy['config_json']
        assert branched['edit_approval_policy'] == 'ask'
