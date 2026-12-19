"""Cron fire creation commits its session off the owner loop: a held SQLite writer must not stall
every session, Stop and socket the owner serves while ``cron.submit`` creates the fire's session.
A stall is decided by loop progress while the write waits, not wall time (``tests.loop_progress``)."""
import asyncio
import sqlite3
import threading
from types import SimpleNamespace

from cron import jobs
from gateway import run, session_cron
from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_authority import SessionAuthority
from persistence_assembly import store_location
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle

from tests.fakes.runtime_owner import begin_runtime_epoch
from tests.loop_progress import LoopProgressProbe


def test_cron_submit_creation_commit_waits_off_the_owner_loop(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    with jobs.use_cron_store(tmp_path / 'cron'):
        job = jobs.create_job(prompt='report', schedule='every 1h', deliver='local', model='fixture')
        db = storage_handle(tmp_path)
        runner = SimpleNamespace(_draining=False, session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                                 adapters={})
        authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', persistence=db,
                                     epoch=begin_runtime_epoch(db, instance_id='test'))
        monkeypatch.setattr(authority, '_schedule', lambda ref: None)
        runner.session_authority = authority

        async def probe():
            # Warm the creation path (cold imports are not the write under test).
            await session_cron.operation(authority, 'submit', {'job_id': job['id'], 'request_id': 'warm',
                                                               'extra_prompt': None})
            held, release = threading.Event(), threading.Event()

            def hold_writer():  # another process's writer
                other = sqlite3.connect(store_location(db.scope), timeout=10)
                other.execute('BEGIN IMMEDIATE')
                held.set()
                release.wait(5)
                other.rollback()
                other.close()
            threading.Thread(target=hold_writer, daemon=True).start()
            assert await asyncio.to_thread(held.wait, 5)
            probe = LoopProgressProbe()
            probe.slow_writes(monkeypatch, 'the cron fire creation')
            submit = asyncio.create_task(session_cron.operation(
                authority, 'submit', {'job_id': job['id'], 'request_id': 'fire', 'extra_prompt': None}))
            try:
                await probe.measured('the cron fire creation')
                release.set()
                receipt = await asyncio.wait_for(submit, 30)
            finally:
                release.set()
            assert len(db.admissions.list(session_id=receipt['session_id'], pending_only=False)) == 1
            probe.assert_kept_serving('the cron fire creation')
        try:
            asyncio.run(probe())
        finally:
            db.close()
