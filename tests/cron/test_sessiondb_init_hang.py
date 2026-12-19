"""Regression test for a hung SessionDB() init permanently wedging a cron job.

Real-world incident: a cron job's ``SessionDB()`` construction inside
``run_job`` blocked forever (a wedged sqlite3.connect against state.db, no
other process holding a competing lock by the time it was diagnosed). Because
that call had no timeout of its own — unlike the agent's run_conversation,
which is already bounded by HERMES_CRON_TIMEOUT — the worker thread submitted
by ``_submit_with_guard`` never returned. Its ``finally`` block, which is the
only thing that discards the job ID from ``_running_job_ids``, never ran.
Every later tick logged "already running — skipping" and the job never fired
again until the whole gateway process was restarted days later.

These tests prove ``run_job`` now bounds the SessionDB init with its own
timeout (HERMES_CRON_SESSION_DB_TIMEOUT, default 10s per attempt) so a hang there can
never again wedge the job past that bound, and — end to end — that the
dispatch guard is released and the job becomes dispatchable again afterward.

Assertions capture the timeout passed to ``Future.result(timeout=...)`` (and
optionally force an immediate ``TimeoutError``) — no wall-clock waits, so the
suite stays free of timing flakes under parallel load.
"""

import concurrent.futures
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from cron.scheduler import run_job

# Hold the real class: patching cron.scheduler.concurrent.futures.ThreadPoolExecutor
# also replaces concurrent.futures.ThreadPoolExecutor (same module object).
_REAL_TPE = concurrent.futures.ThreadPoolExecutor

_RUNTIME = {
    "api_key": "test-key",
    "base_url": "https://example.invalid/v1",
    "provider": "openrouter",
    "api_mode": "chat_completions",
}


def _run_owned_job(job, home, db, *, execution_id=None, persistence=None, **kwargs):
    """Exercise run_job under the production owner-execution binding, not its RPC client.

    ``persistence`` is the owner's own storage handle (the canonical store cron's borrow must
    serve); by default a stand-in on ``home`` that serves the same store as every borrow."""
    from types import SimpleNamespace
    from gateway import session_cron
    from persistence_assembly import profile_scope

    if persistence is None:
        persistence = MagicMock(scope=profile_scope(home=home))
    token = session_cron.bind_execution(
        SimpleNamespace(db=db, persistence=persistence), "canonical-cron-session", job["id"], execution_id)
    try:
        return run_job(job, execution_id=execution_id, **kwargs)
    finally:
        session_cron._execution.reset(token)


def _session_db_executor(timeouts: list, *, instant_timeout: bool = True):
    """Wrap ``ThreadPoolExecutor`` so SessionDB's ``result(timeout=...)`` is observable.

    ``run_job`` is the only caller that passes a timeout to ``Future.result`` on
    this path (``submit(SessionDB).result(timeout=...)``). Other pools used by
    ``tick`` / the agent inactivity watchdog call ``result()`` with no timeout
    and are left alone. When ``instant_timeout`` is True, the timed wait raises
    immediately instead of sleeping — the production hang path without a clock.
    """

    def factory(max_workers=1, *args, **kwargs):
        real = _REAL_TPE(max_workers=max_workers)
        orig_submit = real.submit

        def submit(fn, *a, **k):
            fut = orig_submit(fn, *a, **k)
            orig_result = fut.result

            def result(*ra, **rk):
                timeout = ra[0] if ra else rk.get("timeout")
                if timeout is not None:
                    timeouts.append(timeout)
                    if instant_timeout:
                        raise concurrent.futures.TimeoutError()
                return orig_result(*ra, **rk)

            fut.result = result
            return fut

        real.submit = submit
        return real

    return factory


class TestSessionDbInitTimeout:
    def test_sessiondb_init_preserves_multiplex_profile_context(
        self, tmp_path, monkeypatch
    ):
        """The timeout worker must construct SessionDB under the active profile."""
        from hermes_constants import (
            get_hermes_home,
            reset_hermes_home_override,
            set_hermes_home_override,
        )

        default_home = tmp_path / "default"
        profile_home = tmp_path / "profiles" / "jobsearch"
        monkeypatch.setenv("HERMES_HOME", str(default_home))
        observed_homes = []
        fake_db = MagicMock()

        fake_db.lineage.tip.return_value = None

        def make_session_db(_scope, *, eager=False):
            observed_homes.append(get_hermes_home())
            return fake_db

        job = {"id": "profile-sessiondb", "name": "test", "prompt": "hello"}
        profile_token = set_hermes_home_override(profile_home)
        try:
            with patch("cron.scheduler._hermes_home", None), \
                 patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
                 patch("hermes_cli.env_loader.load_hermes_dotenv"), \
                 patch("hermes_cli.env_loader.reset_secret_source_cache"), \
                 patch("persistence_assembly.open_persistence", side_effect=make_session_db), \
                 patch(
                     "hermes_cli.runtime_provider.resolve_runtime_provider",
                     return_value=_RUNTIME,
                 ), \
                 patch("run_agent.AIAgent") as mock_agent_cls:
                mock_agent = MagicMock()
                mock_agent.run_conversation.return_value = {"final_response": "ok"}
                mock_agent_cls.return_value = mock_agent

                success, _output, final_response, error = _run_owned_job(job, profile_home, fake_db)
        finally:
            reset_hermes_home_override(profile_token)

        assert success is True
        assert error is None
        assert final_response == "ok"
        assert observed_homes == [profile_home]
        assert mock_agent_cls.call_args.kwargs["session_db"] is fake_db
        assert mock_agent_cls.call_args.kwargs["persistence"] is fake_db

    def test_run_job_does_not_hang_when_sessiondb_init_wedges(self, tmp_path, monkeypatch):
        """run_job fails before agent construction after 3 bounded init attempts."""
        monkeypatch.setenv("HERMES_CRON_SESSION_DB_TIMEOUT", "0.2")
        job = {"id": "wedged-sessiondb", "name": "test", "prompt": "hello"}
        timeouts: list = []

        with patch("cron.scheduler._hermes_home", tmp_path), \
             patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
             patch("hermes_cli.env_loader.load_hermes_dotenv"), \
             patch("hermes_cli.env_loader.reset_secret_source_cache"), \
             patch("persistence_assembly.open_persistence") as acquire_store, \
             patch(
                 "hermes_cli.runtime_provider.resolve_runtime_provider",
                 return_value=_RUNTIME,
             ), \
             patch("run_agent.AIAgent") as mock_agent_cls, \
             patch(
                 "cron.scheduler.concurrent.futures.ThreadPoolExecutor",
                 side_effect=_session_db_executor(timeouts),
             ):
            mock_agent = MagicMock()
            mock_agent.run_conversation.return_value = {"final_response": "ok"}
            mock_agent_cls.return_value = mock_agent

            success, _output, final_response, error = _run_owned_job(job, tmp_path, acquire_store.return_value)

        # Env-resolved bound was passed to Future.result — not the 10s default,
        # and not an unbounded call.
        assert timeouts == [0.2] * 3
        assert success is False
        assert final_response == ""
        assert "session store unavailable; run not started" in error
        mock_agent_cls.assert_not_called()


    def test_timeout_resolved_from_config_yaml(self, tmp_path, monkeypatch):
        """cron.session_db_timeout_seconds in config.yaml is respected when
        the env var is not set — the canonical config-first resolution path."""
        import hermes_yaml as yaml

        monkeypatch.delenv("HERMES_CRON_SESSION_DB_TIMEOUT", raising=False)
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump({"cron": {"session_db_timeout_seconds": 0.2}})
        )
        job = {"id": "config-timeout", "name": "test", "prompt": "hello"}
        timeouts: list = []

        with patch("cron.scheduler._hermes_home", tmp_path), \
             patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
             patch("hermes_cli.env_loader.load_hermes_dotenv"), \
             patch("hermes_cli.env_loader.reset_secret_source_cache"), \
             patch("persistence_assembly.open_persistence") as acquire_store, \
             patch(
                 "hermes_cli.runtime_provider.resolve_runtime_provider",
                 return_value=_RUNTIME,
             ), \
             patch("run_agent.AIAgent") as mock_agent_cls, \
             patch(
                 "cron.scheduler.concurrent.futures.ThreadPoolExecutor",
                 side_effect=_session_db_executor(timeouts),
             ):
            mock_agent = MagicMock()
            mock_agent.run_conversation.return_value = {"final_response": "ok"}
            mock_agent_cls.return_value = mock_agent

            success, _output, _final_response, error = _run_owned_job(job, tmp_path, acquire_store.return_value)
        assert timeouts == [0.2] * 3
        assert success is False
        assert "session store unavailable; run not started" in error
        mock_agent_cls.assert_not_called()


class TestDispatchGuardReleasedAfterHang:
    """End-to-end: the real bug symptom was every later tick silently
    skipping the job forever. Confirm the fix actually clears that path."""

    def test_guard_is_released_and_job_refires_after_sessiondb_hang(self, tmp_path, monkeypatch):
        import cron.scheduler as sched

        monkeypatch.setenv("HERMES_CRON_SESSION_DB_TIMEOUT", "0.2")
        sched._parallel_pools.clear()
        sched._parallel_pool_max_workers.clear()
        sched._running_job_ids.clear()

        job = {
            "id": "guard-sessiondb-hang",
            "name": "guard-sessiondb-hang",
            "prompt": "hello",
            "schedule": {"kind": "interval", "minutes": 5},
            "enabled": True,
            "next_run_at": "2020-01-01T00:00:00",
            "deliver": "local",
        }
        timeouts: list = []
        owner_db = MagicMock()

        def admitted(fired, **kwargs):
            return _run_owned_job(fired, tmp_path, owner_db, **kwargs)

        try:
            with patch("cron.scheduler._hermes_home", tmp_path), \
                 patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
                 patch("hermes_cli.env_loader.load_hermes_dotenv"), \
                 patch("hermes_cli.env_loader.reset_secret_source_cache"), \
                 patch("persistence_assembly.open_persistence", return_value=owner_db), \
                 patch("cron.scheduler_authority.run_canonical_job", side_effect=admitted), \
                 patch("cron.scheduler_authority.reconcile_pending"), \
                 patch(
                     "hermes_cli.runtime_provider.resolve_runtime_provider",
                     return_value=_RUNTIME,
                 ), \
                 patch("run_agent.AIAgent") as mock_agent_cls, \
                 patch(
                     "cron.scheduler.concurrent.futures.ThreadPoolExecutor",
                     side_effect=_session_db_executor(timeouts),
                 ), \
                 patch.object(sched, "get_due_jobs", return_value=[job]), \
                 patch.object(sched, "claim_job_for_fire", return_value=True), \
                 patch.object(sched, "save_job_output", return_value="/tmp/out"), \
                 patch.object(sched, "mark_job_run"), \
                 patch.object(sched, "_deliver_result", return_value=None):
                mock_agent = MagicMock()
                mock_agent.run_conversation.return_value = {"final_response": "ok"}
                mock_agent_cls.return_value = mock_agent

                n = sched.tick(verbose=False)  # sync=True by default: waits for the job
                assert n == 1
                assert timeouts == [0.2] * 3

                # Without the fix this would still contain the job ID forever.
                assert "guard-sessiondb-hang" not in sched.get_running_job_ids()

                # A second tick can dispatch the same job again — before the
                # fix this would log "already running — skipping" and
                # return 0.
                n2 = sched.tick(verbose=False)
                assert n2 == 1
        finally:
            sched._running_job_ids.discard(sched._inflight_key("guard-sessiondb-hang"))
            sched._shutdown_parallel_pool()


# ===========================================================================
# Bug #72782: late SessionDB result leaks FDs after timeout abandonment
# ===========================================================================



class TestLateSessionDbClosedAfterTimeout:
    """End-to-end: when SessionDB init times out but later completes inside the
    abandoned worker, the orphaned result must be closed (#72782)."""

    def test_late_session_db_result_is_closed(self, tmp_path, monkeypatch):
        """Each timed-out borrow is returned, without closing the owner's live store."""
        import persistence_assembly
        from persistence_assembly import open_persistence, profile_scope
        from tests.fixtures.storage_seed import seed_session

        monkeypatch.setenv("HERMES_CRON_SESSION_DB_TIMEOUT", "0.02")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        release = threading.Event()
        late_db_holder = []
        same_store = []
        returned = []
        owner_db = open_persistence(profile_scope(home=tmp_path), eager=True)
        key = owner_db.scope.hermes_home_key
        refs_before = persistence_assembly._shared[key][1]

        def hanging_borrow(scope, *, eager=False):
            assert release.wait(timeout=10)
            db = open_persistence(scope, eager=eager)
            late_db_holder.append(db)
            same_store.append(db.serves_same_store(owner_db))
            close = db.close

            def tracked_close():
                returned.append(db)
                close()

            db.close = tracked_close
            return db

        job = {"id": "late-close-test", "name": "test", "prompt": "hello"}
        try:
            with patch("cron.scheduler._hermes_home", tmp_path), \
                 patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
                 patch("hermes_cli.env_loader.load_hermes_dotenv"), \
                 patch("hermes_cli.env_loader.reset_secret_source_cache"), \
                 patch("persistence_assembly.open_persistence", side_effect=hanging_borrow), \
                 patch("run_agent.AIAgent") as agent_cls:
                success, _, response, error = _run_owned_job(job, tmp_path, owner_db, persistence=owner_db)
                assert not success and response == ""
                assert "session store unavailable; run not started" in error
                agent_cls.assert_not_called()
                assert late_db_holder == []
                release.set()
                from tests.waiting import wait_until
                wait_until(
                    lambda: len(returned) == 3 and persistence_assembly._shared[key][1] == refs_before,
                    timeout=5, what="timed-out store borrows to return",
                )
                assert len(late_db_holder) == 3
                assert all(same_store), "each late borrow is a reference on the owner's store"
                assert len(returned) == 3
                assert all(db is not owner_db for db in returned)
                assert persistence_assembly._shared[key][1] == refs_before
                seed_session(owner_db, "owner-still-open", "cron")
                assert owner_db.sessions.get("owner-still-open") is not None
        finally:
            release.set()
            owner_db.close()


# ===========================================================================
# Gated runs must release the store acquired before their acknowledgement
# ===========================================================================

class TestSessionDbEarlyReturnCleanup:
    """Acquisition before gates is safe because every early return releases its handle."""

    def test_wake_gate_false_releases_session_db(self, tmp_path, monkeypatch):
        monkeypatch.delenv("HERMES_CRON_SESSION_DB_TIMEOUT", raising=False)
        job = {
            "id": "gated-no-db",
            "name": "gated-no-db",
            "prompt": "hello",
            "script": "gate.py",
        }

        with patch("cron.scheduler._hermes_home", tmp_path), \
             patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
             patch("hermes_cli.env_loader.load_hermes_dotenv"), \
             patch("hermes_cli.env_loader.reset_secret_source_cache"), \
             patch("persistence_assembly.open_persistence") as mock_db_cls, \
             patch(
                 "cron.scheduler._run_job_script_with_claim_heartbeat",
                 return_value=(True, '{"wakeAgent": false}'),
             ), \
             patch("run_agent.AIAgent") as mock_agent_cls:
            success, _output, _final_response, _error = _run_owned_job(job, tmp_path, mock_db_cls.return_value)

        assert success is True
        mock_db_cls.assert_called_once()
        mock_db_cls.return_value.close.assert_called_once()
        mock_agent_cls.assert_not_called()



@pytest.mark.parametrize("failure", ["unavailable", "noncanonical", "closed-owner"])
def test_owner_store_failure_never_runs_unpersisted_agent(tmp_path, monkeypatch, failure):
    """An acquisition failure stops before constructing an unpersisted agent."""
    from persistence_assembly import profile_scope

    wrong_store = failure != "unavailable"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    owner_db = MagicMock()
    # The owner's canonical handle: a borrow opened after the owner's store closed, or serving another
    # store generation (its file was replaced), holds a store of its own and is refused.
    owner_persistence = MagicMock(scope=profile_scope(home=tmp_path))
    if failure == "closed-owner":
        owner_persistence.serves_same_store.side_effect = RuntimeError("persistence handle used after close")
    else:
        owner_persistence.serves_same_store.return_value = False
    other_db = MagicMock()
    job = {"id": "owner-db", "name": "test", "prompt": "hello"}
    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("persistence_assembly.open_persistence", return_value=other_db,
               side_effect=None if wrong_store else OSError("store unavailable")) as acquire_store, \
         patch(
             "hermes_cli.runtime_provider.resolve_runtime_provider",
             return_value=_RUNTIME,
         ), \
         patch("run_agent.AIAgent") as mock_agent_cls:
        success, _output, response, error = _run_owned_job(job, tmp_path, owner_db, persistence=owner_persistence)

    assert success is False
    assert response == ""
    assert error and "store unavailable" in error
    mock_agent_cls.assert_not_called()
    assert acquire_store.call_count == 3
    owner_db.close.assert_not_called()
    owner_persistence.close.assert_not_called()
    assert other_db.close.call_count == (3 if wrong_store else 0)


@pytest.mark.parametrize("replaced", [False, True])
def test_a_store_replaced_under_the_owner_refuses_the_run(tmp_path, monkeypatch, replaced):
    """A handle opened after state.db was replaced serves another generation, where the run's writes would miss
    the owner's accepted-work record, so cron refuses it; an unreplaced store serves the run."""
    import os
    from types import SimpleNamespace

    from cron.scheduler_session_store import CronSessionStoreUnavailable, _open_cron_session_db
    from gateway import session_cron
    from persistence.sqlite._holder import StoreHolder
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_holder import raw_holder

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_CRON_SESSION_DB_TIMEOUT", "0")
    job = {"id": "owner-db", "name": "test", "prompt": "hello"}
    with open_persistence(profile_scope(home=tmp_path), eager=True) as persistence:
        owner = SimpleNamespace(db=MagicMock(), persistence=persistence)
        token = session_cron.bind_execution(owner, "owner-session", job["id"], "owner-fire")
        try:
            persistence.state_meta.set("who", "original")
            if replaced:
                donor = StoreHolder(tmp_path / "donor" / "state.db")
                donor.set_meta("who", "replacement")
                donor.close()
                held = raw_holder(persistence)
                with held._lock:
                    held._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                os.replace(tmp_path / "donor" / "state.db", tmp_path / "state.db")
                # The fork retries the borrow, then reports the store unavailable with the refusal as its cause.
                with pytest.raises(CronSessionStoreUnavailable) as refused:
                    _open_cron_session_db(job)
                assert "canonical owner store" in str(refused.value.__cause__)
            else:
                with _open_cron_session_db(job) as store:
                    assert store.state_meta.get("who") == "original"
        finally:
            session_cron._execution.reset(token)
