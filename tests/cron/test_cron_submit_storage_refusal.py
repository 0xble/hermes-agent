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
