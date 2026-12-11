"""``hermes sessions reconcile-outboxes``: a stale worker journal entry is removed only when the
canonical store proves its receipt, and is otherwise moved (never deleted) out of the outbox."""
import contextlib
import io
import json
from argparse import Namespace
from pathlib import Path

import pytest

from agent.managed_worker import outbox_dir
from agent.runtime_session_store import RuntimeSessionStore
from hermes_cli.sessions_repair_profiles import Store
from hermes_state import SessionDB
from hermes_state_runtime import mutate_worker_execution, register_worker_execution
from tests.fakes.runtime_owner import begin_runtime_epoch


def _owner(db):
    return lambda method, **params: mutate_worker_execution(db, **params)


def _lost_ack(db):
    def lost(method, **params):
        mutate_worker_execution(db, **params)  # commits for real; only the reply is lost
        raise TimeoutError('lost_ack')
    return lost


def _refused(method, **params):
    raise TimeoutError('never_reached_the_owner')


class Fleet:
    """One state.db and one worker outbox per scenario, each left with a pending journal entry."""

    def __init__(self, home):
        self.home = home
        self.db = SessionDB(home / 'state.db')
        self.epoch = begin_runtime_epoch(self.db, instance_id='boot')

    def worker(self, name, rpc, *, terminal=True):
        session = f's-{name}'
        self.db.create_session(session, 'cli')
        register_worker_execution(self.db, epoch=self.epoch, execution_id=name, session_id=session,
                                  generation=0, kind='compute', adoption_secret='private')
        scope = {'epoch': self.epoch, 'execution_id': name, 'session_id': session, 'generation': 0}
        store = RuntimeSessionStore(rpc(self.db), scope, outbox_dir(self.home, name))
        with pytest.raises(TimeoutError):
            store.queue_token_counts(session, input_tokens=10)
        store._outbox_owner.close()  # the worker exited with its durable pending journal
        if terminal:
            self.finish(name)
        return outbox_dir(self.home, name) / 'pending.json'

    def finish(self, name):
        self.db._execute_write(lambda c: c.execute(
            "UPDATE worker_executions SET status='terminal' WHERE execution_id=?", (name,)))


def _run(home, monkeypatch, **options):
    from hermes_cli import sessions_reconcile_outboxes as mod
    from hermes_cli.sessions_cmd import cmd_sessions
    monkeypatch.setattr(mod, 'enumerate_stores', lambda: [Store('default', home, routing=True)])
    args = Namespace(**{'sessions_action': 'reconcile-outboxes', 'apply': False, 'json': True, 'yes': True,
                        'delivered_only': False, **options})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cmd_sessions(args) in (0, None)
    return json.loads(buf.getvalue())


def _verdicts(report):
    return {Path(f['path']).parent.name: f['verdict'] for f in report['findings']}


@pytest.fixture
def fleet(tmp_path):
    f = Fleet(tmp_path)
    paths = {
        'delivered': f.worker('delivered', _lost_ack),
        'undelivered': f.worker('undelivered', lambda db: _refused),
        'live': f.worker('live', lambda db: _refused, terminal=False),
    }
    # A receipt for the same sequence with different content is a conflict, not a delivery.
    paths['conflict'] = f.worker('conflict', lambda db: _refused, terminal=False)
    mutate_worker_execution(f.db, epoch=f.epoch, execution_id='conflict', session_id='s-conflict',
                            generation=0, sequence=1, operation='usage.main', payload={'input_tokens': 99})
    f.finish('conflict')
    yield f, paths
    f.db.close()


def test_dry_run_classifies_every_stale_entry_and_changes_nothing(fleet, tmp_path, monkeypatch):
    _, paths = fleet
    before = {name: path.read_bytes() for name, path in paths.items()}
    report = _run(tmp_path, monkeypatch)
    assert _verdicts(report) == {'delivered': 'delivered', 'undelivered': 'quarantine',
                                 'live': 'live_execution', 'conflict': 'quarantine'}
    assert report['totals'] == {'delivered': 1, 'quarantine': 2, 'live_execution': 1}
    assert {name: path.read_bytes() for name, path in paths.items()} == before
    assert not (tmp_path / 'worker-outbox-quarantine').exists()


def test_apply_removes_only_proven_entries_and_moves_the_rest(fleet, tmp_path, monkeypatch):
    f, paths = fleet
    receipts = f.db._read_one('SELECT COUNT(*) FROM worker_receipts')[0]
    undelivered_bytes = paths['undelivered'].read_bytes()
    report = _run(tmp_path, monkeypatch, apply=True)
    assert report['applied'] == {'delivered': 1, 'quarantine': 2}

    cleared = json.loads(paths['delivered'].read_text())
    assert cleared['pending'] == [] and cleared['next_sequence'] == 2
    assert not paths['undelivered'].exists() and not paths['conflict'].exists()
    assert paths['live'].exists() and json.loads(paths['live'].read_text())['pending']

    moved = list((tmp_path / 'worker-outbox-quarantine').glob('*/undelivered/pending.json'))
    assert [p.read_bytes() for p in moved] == [undelivered_bytes]  # moved intact, not rewritten
    assert (moved[0].stat().st_mode & 0o777) == 0o600
    assert f.db._read_one('SELECT COUNT(*) FROM worker_receipts')[0] == receipts  # state.db untouched

    again = _run(tmp_path, monkeypatch, apply=True)  # idempotent
    assert again['totals'] == {'live_execution': 1}


def test_delivered_only_leaves_undelivered_journals_in_place(fleet, tmp_path, monkeypatch):
    _, paths = fleet
    report = _run(tmp_path, monkeypatch, apply=True, delivered_only=True)
    assert report['applied'] == {'delivered': 1}
    assert paths['undelivered'].exists() and paths['conflict'].exists()
    assert not (tmp_path / 'worker-outbox-quarantine').exists()


def test_a_journal_held_by_a_live_owner_is_skipped(tmp_path, monkeypatch):
    from gateway.status import _try_acquire_file_lock
    f = Fleet(tmp_path)
    try:
        path = f.worker('held', _lost_ack)
        journal = json.loads(path.read_text())
        assert journal['pending']
        with (path.parent / 'owner.lock').open('a+') as owner:
            assert _try_acquire_file_lock(owner)
            report = _run(tmp_path, monkeypatch, apply=True)
        assert _verdicts(report) == {'held': 'in_use'}
        assert report['applied'] == {} and json.loads(path.read_text()) == journal
    finally:
        f.db.close()


def test_an_entry_appended_after_the_scan_is_never_cleared_by_a_stale_delivered_verdict(fleet, tmp_path, monkeypatch):
    from hermes_cli import sessions_reconcile_outboxes as mod
    _, paths = fleet
    real_scan = mod._scan_store

    def scan_then_successor_appends(store, conn):
        found = real_scan(store, conn)
        journal = json.loads(paths['delivered'].read_text())  # a successor adopts and queues an unsent entry
        journal['pending'].append({'sequence': journal['next_sequence'], 'operation': 'usage.main',
                                   'payload': {'input_tokens': 7}})
        journal['next_sequence'] += 1
        paths['delivered'].write_text(json.dumps(journal))
        return found

    monkeypatch.setattr(mod, '_scan_store', scan_then_successor_appends)
    report = _run(tmp_path, monkeypatch, apply=True, delivered_only=True)
    assert report['applied'] == {}  # the fresh verdict is quarantine, which delivered-only never touches
    appended = json.loads(paths['delivered'].read_text())
    assert [e['sequence'] for e in appended['pending']] == [1, 2]

    monkeypatch.setattr(mod, '_scan_store', real_scan)
    again = _run(tmp_path, monkeypatch, apply=True)  # a full apply moves it, byte for byte, never wipes it
    moved = list((tmp_path / 'worker-outbox-quarantine').glob('*/delivered/pending.json'))
    assert again['applied'] == {'quarantine': 3} and json.loads(moved[0].read_text()) == appended


def test_dry_run_never_creates_or_writes_a_lock_file(fleet, tmp_path, monkeypatch):
    _, paths = fleet
    lock = paths['delivered'].parent / 'owner.lock'
    lock.unlink()
    _run(tmp_path, monkeypatch)
    assert not lock.exists()
    report = _run(tmp_path, monkeypatch, apply=True, delivered_only=True)
    assert report['applied'] == {'delivered': 1} and lock.exists()  # apply takes the lock it acts under


def test_a_symlinked_owner_lock_is_never_followed_or_acted_on(fleet, tmp_path, monkeypatch):
    _, paths = fleet
    lock = paths['delivered'].parent / 'owner.lock'
    lock.unlink()
    lock.symlink_to(tmp_path / 'elsewhere')
    before = paths['delivered'].read_bytes()
    report = _run(tmp_path, monkeypatch, apply=True)
    assert _verdicts(report)['delivered'] == 'in_use' and paths['delivered'].read_bytes() == before
    assert not (tmp_path / 'elsewhere').exists()


def test_a_missing_state_db_proves_nothing(tmp_path, monkeypatch):
    journal = outbox_dir(tmp_path, 'orphan') / 'pending.json'
    journal.parent.mkdir(parents=True)
    journal.write_text(json.dumps({'scope': {'execution_id': 'orphan', 'session_id': 's', 'generation': 0,
                                             'epoch': 1}, 'next_sequence': 2, 'pending': [
        {'sequence': 1, 'operation': 'usage.main', 'payload': {}}]}))
    report = _run(tmp_path, monkeypatch, apply=True)
    assert [s['verdict'] for s in report['skipped_stores']] == ['state_db_unavailable']
    assert journal.exists()
