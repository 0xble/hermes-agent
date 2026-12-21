"""Latency-critical authority storage runs on the store's own pool, never on asyncio.to_thread's shared one.

Slow background work (MCP rescans, media staging, config and model discovery, shell and git calls) shares the
loop's default executor. A session attach, admission read or worker persist queued behind it stalled the session
it served. Event-based, no sleeps: the default executor is saturated by workers parked on a ``threading.Event``,
and every storage step below must still finish while they stay parked.
"""
import asyncio
import contextlib
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

import pytest

from gateway import session_worker
from gateway.platforms.api_server_drain import DrainGate, wrap_store_aio
from gateway.session_authority import LiveSession, SessionAuthority
from persistence.core.aio import AwaitableStore

_STORE_POOL = "authority-store"
_REAL_STORE_POOL = "hermes-sqlite-store"  # the SQLite store's own executor


@contextlib.asynccontextmanager
async def _saturated_default_pool():
    """The running loop's default executor with every worker parked until the block exits. Yields a probe
    ``to_thread`` call queued behind them: still pending at the end of the block proves the pool stayed full."""
    loop = asyncio.get_running_loop()
    default = ThreadPoolExecutor(max_workers=2, thread_name_prefix="default-pool")
    loop.set_default_executor(default)
    release = threading.Event()
    started = [threading.Event() for _ in range(2)]

    def park(event):
        event.set()
        release.wait(30)

    parked = [asyncio.ensure_future(asyncio.to_thread(park, event)) for event in started]
    with ThreadPoolExecutor(max_workers=1) as watcher:
        assert await loop.run_in_executor(watcher, lambda: all(event.wait(10) for event in started))
    probe = asyncio.ensure_future(asyncio.to_thread(lambda: None))
    try:
        yield probe
        assert not probe.done(), "the default pool was not saturated"
    finally:
        release.set()
        await asyncio.gather(*parked, probe)
        default.shutdown(wait=True)


def _store(**repositories):
    store = types.SimpleNamespace(executor=ThreadPoolExecutor(max_workers=2, thread_name_prefix=_STORE_POOL),
                                  **repositories)
    store.aio = AwaitableStore(store)
    return store


def _on_store_pool(threads):
    return bool(threads) and all(name.startswith(_STORE_POOL) for name in threads)


@pytest.fixture
def sqlite_store():
    from hermes_constants import get_hermes_home
    from persistence import ProfileScope
    from persistence.sqlite import SQLiteBackend, _registry
    home = get_hermes_home() / "profiles" / "pool"
    home.mkdir(parents=True, exist_ok=True)
    scope = ProfileScope(profile_dir=home, name="pool")
    backend = SQLiteBackend({scope.hermes_home_key: home / "state.db"})
    try:
        yield backend.open(scope)
    finally:
        backend.close()
        _registry.close_all()


def test_real_store_reads_finish_while_the_default_pool_is_saturated(sqlite_store):
    async def scenario():
        async with _saturated_default_pool():
            got = await asyncio.wait_for(sqlite_store.aio.admissions.get(admission_id="missing"), 10)
            listed = await asyncio.wait_for(sqlite_store.aio.call(sqlite_store.admissions.list, session_id="s"), 10)
            thread = await asyncio.wait_for(sqlite_store.aio.call(lambda: threading.current_thread().name), 10)
        return got, listed, thread

    got, listed, thread = asyncio.run(scenario())
    assert got is None and listed == []
    assert not thread.startswith(("default-pool", "asyncio")), thread


def test_drained_store_proxy_forwards_and_counts_aio_call():
    from gateway.platforms import api_server_drain

    store = _store()
    gate = DrainGate()
    entered, release = threading.Event(), threading.Event()
    observed = {}

    def work():
        observed["live"] = gate.live_count()
        observed["global"] = api_server_drain.live_count()
        entered.set()
        release.wait(10)
        return "ok"

    async def scenario():
        drained = wrap_store_aio(store, gate)
        task = asyncio.create_task(drained.aio.call(work))
        with ThreadPoolExecutor(max_workers=1) as watcher:
            assert await asyncio.get_running_loop().run_in_executor(watcher, entered.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Even after caller cancellation, the worker thread is still parked: both gates must stay held.
        observed["after_cancel_live"] = gate.live_count()
        observed["after_cancel_global"] = api_server_drain.live_count()
        release.set()
        assert gate.wait_idle(5.0)
        return await drained.aio.call(lambda: "ok")

    try:
        assert asyncio.run(scenario()) == "ok"
        assert observed["live"] == 1 and observed["global"] >= 1
        assert observed["after_cancel_live"] == 1 and observed["after_cancel_global"] >= 1
        assert gate.live_count() == 0
    finally:
        release.set()
        store.executor.shutdown(wait=True)


def test_receipt_reads_its_admission_on_the_store_pool(monkeypatch):
    from gateway.session_contract import SessionRef
    from gateway.session_controls import AuthorityConnection

    threads = {}

    class _Admissions:
        def get(self, *, admission_id):
            threads["admission"] = threading.current_thread().name
            return {"target_session_id": "s1", "principal_id": "p1", "status": "terminal", "outcome": "done",
                    "seq": 1, "owner_epoch": 1, "generation": 1, "admission_id": admission_id}

        def settled_result(self, *, admission_id):
            threads["result"] = threading.current_thread().name
            return types.SimpleNamespace(result={"result": admission_id})

    store = _store(admissions=_Admissions())
    authority = types.SimpleNamespace(profile_id="default", persistence=store, authorize=lambda *args: None,
                                      sessions={"s1": LiveSession(source=None, route="s1")})
    authority._receipt = SessionAuthority._receipt.__get__(authority)
    authority.receipt = SessionAuthority.receipt.__get__(authority)
    actor = types.SimpleNamespace(subject="p1", capabilities={"session:control"})
    viewer = types.SimpleNamespace(authority=authority, actor=actor)

    async def scenario():
        async with _saturated_default_pool():
            request = AuthorityConnection.receipt(cast(Any, viewer), SessionRef("default", "s1"),
                                                  {"admission_id": "adm-1", "include_result": True})
            return await asyncio.wait_for(request, 10)

    monkeypatch.setattr("gateway.session_authority.admission_row", lambda record: record)
    monkeypatch.setattr("gateway.session_retirement.restore_retired", lambda *args: None)
    try:
        receipt = asyncio.run(scenario())
    finally:
        store.executor.shutdown(wait=True)
    assert receipt["status"] == "terminal" and receipt["result"] == "adm-1"
    assert set(threads) == {"admission", "result"} and _on_store_pool(threads.values()), threads


def test_worker_persist_claims_verifies_and_writes_on_the_store_pool(monkeypatch):
    threads = {}

    def record(name, value=None):
        def step(*args, **kwargs):
            threads.setdefault(name, []).append(threading.current_thread().name)
            return value
        return step

    store = _store(worker_executions=types.SimpleNamespace(persist_operation=record("persist", {"value": 1})))
    authority = types.SimpleNamespace(profile_id="p", epoch=7, retired=False, sessions={}, worker_persist_flights={},
                                      wake_after_worker=lambda session_id: None)
    connection = types.SimpleNamespace(authority=authority, actor=types.SimpleNamespace(
        profile_id="p", subject="w", capabilities=frozenset({"worker:adopt"})))
    params = {"profile_id": "p", "session_id": "s", "execution_id": "e", "generation": 1, "pid": 4242,
              "birth": 1.0, "secret": "s" * 32, "epoch": 7, "sequence": 1, "operation": "execution.step",
              "payload": {}}
    monkeypatch.setattr(session_worker, "authority_persistence", lambda authority: store)
    monkeypatch.setattr(session_worker, "worker_identity_claim", record("claim", "claim"))
    monkeypatch.setattr(session_worker, "verify_worker_identity_claim", record("verify"))

    async def scenario():
        async with _saturated_default_pool():
            return await asyncio.wait_for(
                session_worker.worker_request(connection, "ref", params, operation="persist"), 10)

    try:
        assert asyncio.run(scenario()) == {"value": 1}
    finally:
        store.executor.shutdown(wait=True)
    assert set(threads) == {"claim", "verify", "persist"}
    assert all(_on_store_pool(names) for names in threads.values()), threads


def test_claim_next_lists_and_claims_on_the_store_pool_while_default_is_saturated():
    from gateway.config import Platform

    threads = []

    class _Admissions:
        def list(self, *, session_id):
            threads.append(("list", threading.current_thread().name))
            return [{"admission_id": "adm-1", "request_id": "req-1", "status": "queued", "payload": {"text": "x"}}]

        def queue_hold(self, *, session_id):
            threads.append(("hold", threading.current_thread().name))
            return frozenset()

        def claim(self, **kwargs):
            threads.append(("claim", threading.current_thread().name))
            assert kwargs["head"] == "adm-1"
            return types.SimpleNamespace(admission_id="adm-1", request_id="req-1", status="started")

    store = _store(admissions=_Admissions())
    stamped = []

    authority = SessionAuthority(types.SimpleNamespace(_draining=False), profile_id="p", instance_id="test",
                                 epoch=1, persistence=store)
    authority._stamp_claim = lambda ref, live, row: stamped.append(row) or row
    ref = types.SimpleNamespace(session_id="s1")

    async def scenario():
        live = LiveSession(source=types.SimpleNamespace(platform=Platform.TELEGRAM), route="r1")
        async with _saturated_default_pool():
            return await asyncio.wait_for(SessionAuthority._claim_next(cast(Any, authority), ref, live), 10)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("gateway.session_authority.admission_row", lambda record: record)
            row, first = asyncio.run(scenario())
    finally:
        store.executor.shutdown(wait=True)
    assert first["admission_id"] == row.admission_id == "adm-1" and stamped == [row]
    assert [step for step, _ in threads] == ["list", "hold", "claim"]
    assert _on_store_pool([name for _, name in threads]), threads


def _record_threads(patch, cls, name, threads):
    """Wrap *cls*.*name* so each call records ``(name, thread)``; the real verb still runs."""
    real = getattr(cls, name)

    def recorded(self, *args, **kwargs):
        threads.append((name, threading.current_thread().name))
        return real(self, *args, **kwargs)
    patch.setattr(cls, name, recorded)


async def _real_local_session(tmp_path, monkeypatch):
    """A real SessionStore, SessionAuthority and local (desktop/TUI) session on a SQLite state.db."""
    from gateway import run, session_local
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from tests.fakes.runtime_owner import initialize_session_authority
    from gateway.session_contract import SessionActor
    monkeypatch.setattr(run, "_load_gateway_config", dict)
    monkeypatch.setattr(session_local, "local_session_info", lambda *a: {})
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    runner = types.SimpleNamespace(session_store=store, _session_db=store.persistence, adapters={}, _draining=False,
                                   _cached_agent_for=lambda *a, **k: None, _evict_cached_agent=lambda *a, **k: None)
    runner._adapter_for_source = lambda source: runner.adapters.get(source.platform)
    authority = await initialize_session_authority(runner, profile_id="fixture", instance_id="first")
    actor = SessionActor("owner", "fixture", frozenset({"session:create", "session:read", "session:control"}), "sock")
    ref = session_local.create_local_session(authority, actor, dict(
        request_id="pool", source="gui", cwd=str(tmp_path), model="frozen", toolsets=[]))
    return authority, actor, ref


@pytest.mark.usefixtures("authority_cwd_in_tmp")
def test_attach_with_history_reads_on_the_store_pool_while_default_is_saturated(tmp_path, monkeypatch):
    """F1 (#169185 review): ``SessionAuthority.attach`` end to end, history requested: the lineage prepare,
    the locked read and the deferred-pick re-ask read all finish on the store pool while the default
    executor stays full."""
    from persistence.sqlite.authority.runtime import SQLiteSessionRuntimeRepository
    from persistence.sqlite.conversation.messages import SQLiteMessageRepository
    from tests.fixtures.storage_seed import seed_messages
    threads = []

    async def scenario():
        authority, actor, ref = await _real_local_session(tmp_path, monkeypatch)
        physical = authority.persistence.bindings.receipt(ref.session_id).entry["session_id"]
        seed_messages(authority.persistence, physical, {"role": "user", "content": "hello"},
                      {"role": "assistant", "content": "hi"})
        authority.events[actor.transport_id] = object()
        with pytest.MonkeyPatch.context() as patch:
            _record_threads(patch, SQLiteMessageRepository, "read_conversation", threads)
            _record_threads(patch, SQLiteSessionRuntimeRepository, "deferred_pick", threads)
            async with _saturated_default_pool():
                return await asyncio.wait_for(authority.attach(actor, ref, history=True), 10)

    snapshot = asyncio.run(scenario())
    assert [row["content"] for row in snapshot.history] == ["hello", "hi"]
    steps = [step for step, _ in threads]
    assert "read_conversation" in steps and "deferred_pick" in steps, steps
    assert all(name.startswith(_REAL_STORE_POOL) for _, name in threads), threads


@pytest.mark.usefixtures("authority_cwd_in_tmp")
def test_local_queued_turn_claims_on_the_store_pool_while_default_is_saturated(tmp_path, monkeypatch):
    """F2 (#169185 review): a real local (desktop/TUI) queued turn through ``SessionAuthority._claim_next``:
    the deferred-pick read, the finalized row's reopen (a tracked write) and the claim all run on the
    store pool while the default executor stays full, and the turn is claimed with its row live again."""
    from gateway import session_operator
    from persistence.sqlite.authority.admissions import SQLiteAdmissionRepository
    from persistence.sqlite.authority.runtime import SQLiteSessionRuntimeRepository
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
    threads = []

    async def scenario():
        authority, actor, ref = await _real_local_session(tmp_path, monkeypatch)
        db = authority.persistence
        physical = db.bindings.receipt(ref.session_id).current_target
        db.sessions.end(physical, "tui_shutdown")  # a finalized local row: the first turn reopens it
        queued, _ = db.admissions.admit(epoch=authority.epoch, principal_id=actor.subject, session_id=ref.session_id,
                                        request_id="turn-1", payload={"text": "again"})
        live = authority.sessions[ref.session_id]
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(session_operator, "check_local_input", lambda *a, **k: None)
            for cls, name in ((SQLiteSessionRuntimeRepository, "deferred_pick"), (SQLiteSessionRepository, "reopen"),
                              (SQLiteAdmissionRepository, "claim")):
                _record_threads(patch, cls, name, threads)
            async with _saturated_default_pool():
                claimed, first = await asyncio.wait_for(authority._claim_next(ref, live), 10)
        return queued, claimed, first, db.sessions.get(physical)

    queued, claimed, first, row = asyncio.run(scenario())
    assert first["admission_id"] == queued.admission_id
    assert claimed and claimed["admission_id"] == queued.admission_id and claimed["status"] == "started"
    assert row.end_reason is None  # reopened by the claim's tracked write
    assert [step for step, _ in threads] == ["deferred_pick", "reopen", "claim"], threads
    assert all(name.startswith(_REAL_STORE_POOL) for _, name in threads), threads


def test_api_turn_reopens_on_the_store_pool_while_default_is_saturated():
    """F2 (#169185 review): an API-server head's reopen is a tracked write on the store pool, not to_thread."""
    from gateway.config import Platform

    threads = []

    class _Admissions:
        def list(self, *, session_id):
            threads.append(("list", threading.current_thread().name))
            return [{"admission_id": "adm-1", "request_id": "req-1", "status": "queued", "payload": {"text": "x"}}]

        def queue_hold(self, *, session_id):
            threads.append(("queue_hold", threading.current_thread().name))
            return frozenset()

        def claim(self, **kwargs):
            threads.append(("claim", threading.current_thread().name))  # claims nothing: the head moved

    class _Sessions:
        def get(self, session_id):
            threads.append(("get", threading.current_thread().name))
            return types.SimpleNamespace(end_reason="api_closed")

        def reopen(self, session_id):
            threads.append(("reopen", threading.current_thread().name))

    store = _store(admissions=_Admissions(), sessions=_Sessions())

    authority = SessionAuthority(types.SimpleNamespace(_draining=False), profile_id="p", instance_id="test",
                                 epoch=1, persistence=store)
    authority.physical_target = lambda ref: "phys"
    ref = types.SimpleNamespace(session_id="s1")

    async def scenario():
        live = LiveSession(source=types.SimpleNamespace(platform=Platform.API_SERVER), route="r1")
        async with _saturated_default_pool():
            return await asyncio.wait_for(SessionAuthority._claim_next(cast(Any, authority), ref, live), 10)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("gateway.session_authority.admission_row", lambda record: record)
            patch.setattr("gateway.session_api_turn.check_api_turn", lambda *a: None)
            patch.setattr("gateway.session_api.authority_persistence", lambda authority: store)
            asyncio.run(scenario())
    finally:
        store.executor.shutdown(wait=True)
    assert [step for step, _ in threads] == ["list", "queue_hold", "get", "reopen", "claim"], threads
    assert _on_store_pool([name for _, name in threads]), threads


def test_startup_handoff_repair_scans_lanes_off_the_store_pool(monkeypatch):
    """F3 (#169185 review): the boot handoff repair resolves its messaging lanes (a plugin manifest scan) on
    asyncio.to_thread and sends only the bindings write through the store pool."""
    from gateway import session_local_recovery
    threads = {}

    def lanes():
        threads["lanes"] = threading.current_thread().name
        return frozenset({"telegram"})

    class _Bindings:
        def release_handed_off_receipts(self, *, epoch, lanes):
            threads["write"] = threading.current_thread().name
            assert epoch == 3 and lanes == frozenset({"telegram"})
            return {"owner": ("row", "telegram")}

    store = _store(bindings=_Bindings())
    monkeypatch.setattr(session_local_recovery, "_messaging_lanes", lanes)
    try:
        asyncio.run(session_local_recovery.release_handed_off_receipts(store, epoch=3))
    finally:
        store.executor.shutdown(wait=True)
    assert not threads["lanes"].startswith(_STORE_POOL), threads
    assert threads["write"].startswith(_STORE_POOL), threads


def test_worker_child_reserve_writes_on_the_store_pool(monkeypatch):
    """``child.reserve``: the reservation write runs on the store pool, the config-backed limits off it."""
    from gateway import session_worker_child
    threads = {}

    def limits(*args):
        threads["limits"] = threading.current_thread().name
        return 2, 1

    def reserve_child(**kwargs):
        threads["reserve"] = threading.current_thread().name
        assert kwargs["max_concurrent_children"] == 2 and kwargs["refused"] is None
        return types.SimpleNamespace(child=types.SimpleNamespace(session_id="c", execution_id="e/c", generation=1))

    store = _store(worker_executions=types.SimpleNamespace(reserve_child=reserve_child))
    authority = types.SimpleNamespace(_require_admission_open=lambda: None, persistence=store, profile_id="p")
    connection = types.SimpleNamespace(authority=authority, actor=types.SimpleNamespace(
        profile_id="p", subject="w", capabilities=frozenset({"worker:adopt"})))
    params = {key: 1 for key in session_worker._SCOPE} | {
        "epoch": 7, "sequence": 1, "operation": "child.reserve", "payload": {"secret": "x"}}
    params.update(execution_id="e", session_id="s", profile_id="p")
    monkeypatch.setattr(session_worker_child, "delegation_limits", limits)
    monkeypatch.setattr(session_worker_child, "WorkerDelegationPayload", lambda payload: payload)
    monkeypatch.setattr(session_worker, "worker_identity_claim", lambda *a: "claim")
    monkeypatch.setattr(session_worker, "verify_worker_identity_claim", lambda *a: None)
    try:
        got = asyncio.run(session_worker_child.worker_child_request(connection, "ref", params))
    finally:
        store.executor.shutdown(wait=True)
    assert got == {"child": {"session_id": "c", "execution_id": "e/c", "generation": 1}}
    assert threads["reserve"].startswith(_STORE_POOL), threads
    assert not threads["limits"].startswith(_STORE_POOL), threads
