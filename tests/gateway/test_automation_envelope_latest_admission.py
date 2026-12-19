"""An automation wake finds the route's envelope with the newest-first admission read, off the owner loop.

Every wake (loops, Kanban notifier, cron) looks up the route's last committed native envelope.
It used to load and decode the session's whole admission history on the gateway loop.
"""
import threading
from types import SimpleNamespace

import pytest

from tests.gateway.test_automation_rebound_route import _wake
from tests.gateway.test_synthetic_native_admission import native_chat as _native_chat_fixture
native_chat = _native_chat_fixture

HUMAN_A = {'source': {'user_id': 'a'}, 'provenance': {'connector': 'x'}}
HUMAN_B = {'source': {'user_id': 'b'}, 'provenance': {'connector': 'x'}}
UNPROVEN_A = {'source': {'user_id': 'a'}}
AUTOMATION_A = {'source': {'user_id': 'a'}, 'provenance': {'connector': 'x'}, 'automation': {'owner': 's'}}

# Oldest first. Each history ends in a different newest row, so the scenarios cover a match on
# the newest row, a skip past automation and other senders, and a newest match without provenance.
HISTORIES = {
    'empty': [],
    'plain_text_only': [None, None],
    'newest_human': [HUMAN_B, AUTOMATION_A, HUMAN_A],
    'newest_automation': [HUMAN_A, HUMAN_B, AUTOMATION_A],
    'newest_unproven': [HUMAN_A, AUTOMATION_A, UNPROVEN_A, HUMAN_B],
    'unproven_behind_automation': [UNPROVEN_A, HUMAN_A, AUTOMATION_A],
}


def _reference(rows, *, human_only, user_id):
    """The pre-change scan: the whole history, newest first."""
    for row in reversed(rows):
        envelope = row['payload'].get('native_text_v1')
        if not envelope or (human_only and 'automation' in envelope):
            continue
        if user_id is not None and str((envelope.get('source') or {}).get('user_id') or '') != str(user_id):
            continue
        return envelope if 'provenance' in envelope else None
    return None


@pytest.fixture
def store(tmp_path):
    from persistence_assembly import open_persistence, profile_scope
    from tests.fakes.runtime_owner import begin_runtime_epoch
    from tests.fixtures.storage_seed import seed_session
    handle = open_persistence(profile_scope(home=tmp_path), eager=True)
    seed_session(handle, 's', 'cron')
    yield handle, begin_runtime_epoch(handle, instance_id='t')
    handle.close()


def _admit_history(handle, epoch, envelopes):
    from tests.fixtures.storage_seed import settle_claim
    for n, envelope in enumerate(envelopes):
        payload = {'text': f'm{n}'} if envelope is None else {'text': f'm{n}', 'native_text_v1': envelope}
        handle.admissions.admit(epoch=epoch, principal_id='u', session_id='s', request_id=f'r{n}', payload=payload)
    # Settle the older half so the newest-first read has to merge the per-status streams by seq.
    for _ in range(len(envelopes) // 2):
        settle_claim(handle, handle.admissions.claim(epoch=epoch, session_id='s'))


@pytest.mark.parametrize('history', sorted(HISTORIES))
@pytest.mark.parametrize('human_only', [False, True])
@pytest.mark.parametrize('user_id', [None, 'a', 'b', 'c'])
def test_latest_envelope_matches_the_full_history_scan(store, monkeypatch, history, human_only, user_id):
    from gateway.session_automation import committed_route_envelope
    from persistence.sqlite.authority import _admission_store as admissions
    handle, epoch = store
    _admit_history(handle, epoch, HISTORIES[history])
    rows = [{'payload': row.payload} for row in handle.admissions.list(session_id='s', pending_only=False)]
    expected = _reference(rows, human_only=human_only, user_id=user_id)

    def full_history(*args, **kwargs):
        raise AssertionError('the wake loaded the whole admission history')
    monkeypatch.setattr(admissions, 'list_session_admissions', full_history)
    authority = SimpleNamespace(persistence=handle, logical_owner=lambda sid: sid)
    got = committed_route_envelope(authority, SimpleNamespace(session_id='s'), human_only=human_only, user_id=user_id)
    assert got == expected


def test_newest_match_without_provenance_refuses_instead_of_searching_on(store):
    from gateway.session_automation import committed_route_envelope
    handle, epoch = store
    _admit_history(handle, epoch, [HUMAN_A, UNPROVEN_A])
    authority = SimpleNamespace(persistence=handle, logical_owner=lambda sid: sid)
    assert committed_route_envelope(authority, SimpleNamespace(session_id='s')) is None
    assert committed_route_envelope(authority, SimpleNamespace(session_id='s'), user_id='b') is None


@pytest.mark.asyncio
async def test_automation_wake_reads_its_envelope_off_the_owner_loop(native_chat, monkeypatch):
    from persistence.sqlite.authority import _admission_store as rt
    runner, adapter, authority, source, _sent, _turns = native_chat
    entry = runner.session_store.lookup_by_session_key(runner._session_key_for_source(source))
    loop_thread, reads = threading.get_ident(), []
    real = rt.latest_session_admission

    def recorded(*args, **kwargs):
        if kwargs['accept'].__qualname__.startswith('committed_route_envelope.'):
            reads.append(threading.get_ident())
        return real(*args, **kwargs)
    monkeypatch.setattr(rt, 'latest_session_admission', recorded)
    receipt = await authority.admit_automation(adapter, _wake(runner, entry, runner._restored_source(entry)),
                                               'deleg-off-loop')
    assert receipt.status in {'queued', 'started', 'terminal'}
    assert reads and loop_thread not in reads, reads
