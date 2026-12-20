"""A submit the owner refuses for a busy state.db neither fails nor drops its occurrence.

Live (2026-12-17 8-9 PM PT): the hourly settled-result compaction held state.db's writer for
88-111s, the owner answered ``cron.submit`` with ``storage_unavailable`` (5001), and five
scheduled fires were booked as failed runs although no job body had started.
"""
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from cron import executions, jobs, scheduler, scheduler_authority
from hermes_cli import gateway_client


def _owner(monkeypatch, refusals, reason='storage_unavailable'):
    """An owner that refuses the first *refusals* submits with *reason*, then admits."""
    calls, sleeps = [], []

    class Peer:
        async def rpc(self, method, **_params):
            calls.append(method)
            if method == 'cron.submit':
                if calls.count('cron.submit') <= refusals:
                    raise gateway_client.GatewayRPCError(reason, code=5001)
                return {'session_id': 'cron-session', 'admission_id': 'adm-1'}
            if method == 'cron.recover':
                return {'status': 'missing'}
            if method == 'cron.status':
                return {'status': 'terminal', 'result': [True, 'out', 'answer', None], 'job_flags': {}}
            raise AssertionError(method)

    @asynccontextmanager
    async def connected():
        yield Peer()

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)
    monkeypatch.setattr(scheduler_authority.asyncio, 'sleep', sleep)
    return calls, sleeps


def _claimed_due_fire(job_id):
    instant = jobs._hermes_now() - timedelta(minutes=1)
    jobs.update_job(job_id, {'next_run_at': instant.isoformat()})
    claimed = jobs.claim_job_for_fire(job_id, return_job=True)
    assert claimed and claimed['_scheduled_instant']
    fire = executions.create_execution(job_id, source='test',
                                       scheduled_instant=claimed['_scheduled_instant'])['id']
    return dict(claimed, execution_id=fire), fire


def test_transient_storage_refusal_is_resubmitted(tmp_path, monkeypatch):
    calls, sleeps = _owner(monkeypatch, refusals=2)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        result = scheduler_authority.run_canonical_job(job, execution_id='fire')
    assert result == (True, 'out', 'answer', None)
    assert calls.count('cron.submit') == 3 and 'cron.recover' not in calls
    assert sleeps[:2] == list(scheduler_authority.STORAGE_RETRY_DELAYS[:2])


def test_other_refusals_are_not_resubmitted(tmp_path, monkeypatch):
    calls, _sleeps = _owner(monkeypatch, refusals=99, reason='not_found')
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        result = scheduler_authority.run_canonical_job(job, execution_id='fire')
    assert result[0] is False and 'not_found' in result[3]
    assert calls.count('cron.submit') == 1
    assert scheduler_authority.NOT_STARTED_FLAG not in job


def test_persistent_storage_refusal_defers_the_occurrence(tmp_path, monkeypatch):
    calls, _sleeps = _owner(monkeypatch, refusals=99)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        claimed, fire = _claimed_due_fire(job['id'])
        assert scheduler._run_one_job_body(claimed) is True

        assert calls.count('cron.submit') == len(scheduler_authority.STORAGE_RETRY_DELAYS) + 1
        current = jobs.get_job(job['id'])
        assert current['state'] == 'scheduled' and not current.get('paused_at')
        assert current.get('last_status') != 'error' and not current.get('failure_streak')
        assert current['fire_claim'] is None
        assert current['pending_slot']['scheduled_at'] == claimed['_scheduled_instant']
        row = executions.get_execution(fire)
        assert row['delivery_outcome'] == 'deferred'
        assert 'Not started; occurrence deferred' in row['error']
        assert [due['id'] for due in jobs.get_due_jobs()] == [job['id']]
        # Receipt recovery retires the refused journal instead of booking a failure later.
        scheduler_authority.reconcile_pending(allow_connect=False)
        assert not scheduler_authority.journal_path(job['id'], fire).exists()
        assert jobs.get_job(job['id']).get('last_status') != 'error'


def _firer_died(fire):
    """The firing process exits after the durable refusal, before the scheduler's own tail."""
    with executions._transaction() as conn:
        conn.execute('UPDATE executions SET process_id=?, pid=?, process_started_at=? WHERE id=?',
                     ('dead-owner', 999999, '0', fire))


def test_firer_death_after_storage_refusal_defers_instead_of_failing(tmp_path, monkeypatch):
    _owner(monkeypatch, refusals=99)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        claimed, fire = _claimed_due_fire(job['id'])
        result = scheduler_authority.run_canonical_job(claimed, execution_id=fire)
        assert result[0] is False and claimed[scheduler_authority.NOT_STARTED_FLAG]
        _firer_died(fire)

        scheduler_authority.reconcile_pending(allow_connect=False)

        current = jobs.get_job(job['id'])
        assert current.get('last_status') != 'error' and not current.get('failure_streak')
        assert current['fire_claim'] is None
        assert current['pending_slot']['scheduled_at'] == claimed['_scheduled_instant']
        row = executions.get_execution(fire)
        assert row['delivery_outcome'] == 'deferred'
        assert not scheduler_authority.journal_path(job['id'], fire).exists()
        # A second pass finds nothing left to book.
        scheduler_authority.reconcile_pending(allow_connect=False)
        assert jobs.get_job(job['id']).get('last_status') != 'error'


def test_firer_death_after_storage_refusal_with_lost_claim_fails_visibly(tmp_path, monkeypatch):
    """No occurrence can be restored once another owner took the claim: keep the visible failure."""
    _owner(monkeypatch, refusals=99)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        claimed, fire = _claimed_due_fire(job['id'])
        scheduler_authority.run_canonical_job(claimed, execution_id=fire)
        _firer_died(fire)
        jobs.update_job(job['id'], {'fire_claim': {'by': 'someone-else', 'at': claimed['fire_claim']['at']}})

        scheduler_authority.reconcile_pending(allow_connect=False)

        assert executions.get_execution(fire)['status'] == 'failed'
        assert executions.get_execution(fire)['delivery_outcome'] != 'deferred'
        assert not scheduler_authority.journal_path(job['id'], fire).exists()


def test_firer_death_after_other_refusal_still_books_failure(tmp_path, monkeypatch):
    _owner(monkeypatch, refusals=99, reason='invalid_workdir')
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        claimed, fire = _claimed_due_fire(job['id'])
        scheduler_authority.run_canonical_job(claimed, execution_id=fire)
        _firer_died(fire)
        scheduler_authority.reconcile_pending(allow_connect=False)
        assert executions.get_execution(fire)['status'] == 'failed'
        assert not jobs.get_job(job['id']).get('pending_slot')


def test_cancel_during_backoff_stops_resubmitting(tmp_path, monkeypatch):
    calls, sleeps = _owner(monkeypatch, refusals=99)

    class Cancel:
        def __init__(self):
            self.flag = False

        def is_set(self):
            return self.flag

    cancel = Cancel()
    real_sleep = scheduler_authority.asyncio.sleep

    async def sleep(delay):
        sleeps.append(delay)
        cancel.flag = True  # the operator cancels while the firer waits out the busy store
        await real_sleep(0)

    monkeypatch.setattr(scheduler_authority.asyncio, 'sleep', sleep)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        result = scheduler_authority.run_canonical_job(job, execution_id='fire', cancel_event=cancel)
    assert calls.count('cron.submit') == 1, calls
    assert 'cron.status' not in calls and 'cron.cancel' not in calls
    assert result[0] is False and 'storage_unavailable' in result[3]


def test_firer_death_after_refusal_and_cancel_is_not_restored(tmp_path, monkeypatch):
    from cron import cancellation
    _owner(monkeypatch, refusals=99)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        claimed, fire = _claimed_due_fire(job['id'])
        scheduler_authority.run_canonical_job(claimed, execution_id=fire)
        cancellation.request_cancel(fire, reason='operator stop')
        _firer_died(fire)
        scheduler_authority.reconcile_pending(allow_connect=False)
        assert executions.get_execution(fire)['delivery_outcome'] != 'deferred'
        assert not jobs.get_job(job['id']).get('pending_slot')


def test_storage_refusal_after_commit_follows_the_admission(tmp_path, monkeypatch):
    """storage_unavailable is ambiguous when the row committed: recover, not the refusal, decides."""
    calls = []

    class Peer:
        async def rpc(self, method, **_params):
            calls.append(method)
            if method == 'cron.submit':
                raise gateway_client.GatewayRPCError('storage_unavailable', code=5001)
            if method == 'cron.recover':
                return {'status': 'queued', 'session_id': 'cron-session', 'admission_id': 'adm-1'}
            if method == 'cron.status':
                return {'status': 'terminal', 'result': [True, 'out', 'answer', None], 'job_flags': {}}
            raise AssertionError(method)

    @asynccontextmanager
    async def connected():
        yield Peer()

    async def sleep(_delay):
        return None

    monkeypatch.setattr(gateway_client, 'connect_gateway', connected)
    monkeypatch.setattr(scheduler_authority.asyncio, 'sleep', sleep)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        result = scheduler_authority.run_canonical_job(job, execution_id='fire')
    assert result == (True, 'out', 'answer', None)
    assert scheduler_authority.NOT_STARTED_FLAG not in job


def test_firer_death_between_restore_and_ledger_settles_once(tmp_path, monkeypatch):
    """The firer restored the occurrence (jobs.json) and died before marking its row deferred."""
    from cron import scheduler_control
    _owner(monkeypatch, refusals=99)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        claimed, fire = _claimed_due_fire(job['id'])
        result = scheduler_authority.run_canonical_job(claimed, execution_id=fire)
        assert scheduler_control.defer_unstarted_fire(claimed, result[3], execution_id=fire) == 'deferred'
        slot = jobs.get_job(job['id'])['pending_slot']
        _firer_died(fire)

        scheduler_authority.reconcile_pending(allow_connect=False)

        current = jobs.get_job(job['id'])
        assert current.get('last_status') != 'error' and not current.get('failure_streak')
        assert current['pending_slot'] == slot
        row = executions.get_execution(fire)
        assert row['status'] == 'failed' and row['delivery_outcome'] == 'deferred'
        assert not scheduler_authority.journal_path(job['id'], fire).exists()


@pytest.mark.parametrize('reason, busy', [('storage_unavailable', True), ('not_found', False)])
def test_in_process_authority_refusal_is_classified_by_reason(reason, busy):
    """An in-process owner refuses a deferred maintenance write with AuthorityRefusal itself."""
    from persistence.core.errors import AuthorityRefusal
    assert scheduler_authority._storage_refusal(AuthorityRefusal(reason)) is busy


def test_cancel_before_submit_sends_nothing(tmp_path, monkeypatch):
    calls, _sleeps = _owner(monkeypatch, refusals=0)

    class Cancelled:
        def is_set(self):
            return True

    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        result = scheduler_authority.run_canonical_job(job, execution_id='fire', cancel_event=Cancelled())
        assert not scheduler_authority.journal_path(job['id'], 'fire').exists()
    assert calls == [] and result[0] is False
    assert scheduler_authority.NOT_STARTED_FLAG not in job


def test_cancel_during_journal_save_sends_nothing(tmp_path, monkeypatch):
    """A cancel that lands while the journal is being written still blocks the first send."""
    calls, _sleeps = _owner(monkeypatch, refusals=0)

    class Cancel:
        flag = False

        def is_set(self):
            return self.flag

    cancel = Cancel()
    import utils
    real_save = utils.atomic_json_write

    def save(*args, **kwargs):
        cancel.flag = True
        return real_save(*args, **kwargs)

    monkeypatch.setattr(utils, 'atomic_json_write', save)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        result = scheduler_authority.run_canonical_job(job, execution_id='fire', cancel_event=cancel)
        # Nothing was sent: no journal is left for recovery to book as a failed run.
        assert not scheduler_authority.journal_path(job['id'], 'fire').exists()
    assert calls == [] and result[0] is False and 'cancelled before submit' in result[3]
    assert scheduler_authority.NOT_STARTED_FLAG not in job


def test_cancel_after_a_refused_send_still_asks_recover(tmp_path, monkeypatch):
    """Once a submit was sent, a cancel in the backoff is not proof nothing was admitted."""
    calls, _sleeps = _owner(monkeypatch, refusals=99)

    class Cancel:
        flag = False

        def is_set(self):
            return self.flag

    cancel = Cancel()

    async def sleep(_delay):
        cancel.flag = True

    monkeypatch.setattr(scheduler_authority.asyncio, 'sleep', sleep)
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local')
        result = scheduler_authority.run_canonical_job(job, execution_id='fire', cancel_event=cancel)
    assert calls == ['cron.submit', 'cron.recover']
    assert result[0] is False and 'storage_unavailable' in result[3]
