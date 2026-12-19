"""Behavior tests for the per-session turn lease (#64934).

The lease serializes the [load history → run → flush] region per RESOLVED
session_id, closing the alias-key overlap route: two routing keys mapped to
one session_id via switch_session() run turns on two different agent objects,
invisible to every routing-key guard.

Covers:
- alias-key turn waits until the first turn's flush, and flush order is
  preserved (the second turn loads history AFTER the first turn's release)
- distinct sessions do not contend
- generation-scoped, idempotent release: a stale unwind can never free a
  newer turn's lease; double-release is a no-op
- timeout fail-closed: a timed-out waiter never enters the transcript region,
  and outer dispatch returns a visible rejection/resend notice without invoking
  goal continuation
- registry stays bounded; live and pending leases are never evicted
- timed-out and cancelled acquire attempts do not pin idle registry entries
- GatewayRunner._release_turn_lease wiring (bare-runner safe, token-scoped)
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.turn_lease import (
    SessionTurnLeaseRegistry,
    TurnLeaseTimeoutError,
)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Serialization behavior
# ---------------------------------------------------------------------------


def test_alias_key_turn_waits_and_order_is_preserved():
    """Second routing key on the same session_id waits for the first turn's
    release; events interleave in strict [load1, flush1, load2, flush2] order."""

    async def scenario():
        registry = SessionTurnLeaseRegistry()
        events = []

        async def turn(owner_key, generation, hold):
            token = await registry.acquire(
                "sess-1", owner_key=owner_key, generation=generation, timeout=5
            )
            assert token is not None
            events.append(f"load:{owner_key}")
            await asyncio.sleep(hold)  # simulate run + flush
            events.append(f"flush:{owner_key}")
            registry.release(token)

        t1 = asyncio.create_task(turn("key-a", 1, hold=0.05))
        await asyncio.sleep(0.01)  # let turn 1 take the lease
        t2 = asyncio.create_task(turn("key-b", 1, hold=0))
        await asyncio.gather(t1, t2)
        return events

    events = _run(scenario())
    assert events == ["load:key-a", "flush:key-a", "load:key-b", "flush:key-b"]


def test_distinct_sessions_do_not_contend():
    async def scenario():
        registry = SessionTurnLeaseRegistry()
        order = []

        async def turn(session_id, owner_key):
            token = await registry.acquire(
                session_id, owner_key=owner_key, generation=1, timeout=5
            )
            order.append(f"start:{session_id}")
            await asyncio.sleep(0.05)
            order.append(f"end:{session_id}")
            registry.release(token)

        await asyncio.gather(turn("sess-a", "key-a"), turn("sess-b", "key-b"))
        return order

    order = _run(scenario())
    # Both started before either finished — no serialization across sessions.
    assert order[:2] == ["start:sess-a", "start:sess-b"]


# ---------------------------------------------------------------------------
# Release semantics
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Timeout safety
# ---------------------------------------------------------------------------




def test_timeout_fails_closed_instead_of_authorizing_an_unserialized_turn():
    """A timed-out waiter must never run against the still-live holder.

    Returning a degraded token used to authorize exactly that unsafe path.
    The two turns could then load the same history base and interleave their
    transcript writes, defeating the serialization invariant this lease owns.
    """

    async def scenario():
        registry = SessionTurnLeaseRegistry()
        holder = await registry.acquire(
            "sess-timeout", owner_key="key-a", generation=1, timeout=1
        )
        assert holder is not None

        with pytest.raises(TurnLeaseTimeoutError):
            await registry.acquire(
                "sess-timeout", owner_key="key-b", generation=1, timeout=0.02
            )

        # The timeout neither steals nor releases the live holder's lease.
        assert registry._leases["sess-timeout"].holder is holder
        assert registry.release(holder) is True

        # Once the holder releases, a later turn can acquire normally.
        successor = await registry.acquire(
            "sess-timeout", owner_key="key-b", generation=2, timeout=1
        )
        assert successor is not None
        assert registry.release(successor) is True

    _run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("full_dispatch", [False, True])
async def test_lease_wait_preserves_input_without_loading_transcript_or_goal_hook(
    monkeypatch, tmp_path, full_dispatch
):
    from tests.gateway.test_duplicate_user_message import _bootstrap, _event, _source

    runner = _bootstrap(monkeypatch, tmp_path)
    runner._turn_leases = SessionTurnLeaseRegistry()
    holder = await runner._turn_leases.acquire("sess-dedup", owner_key="holder-key", generation=1)
    monkeypatch.setenv("HERMES_TURN_LEASE_TIMEOUT", "0.02")
    monkeypatch.setattr("gateway.shutdown_flush._get_flush_dir", lambda: tmp_path)
    # The real preparation path must reach the lease; synchronize on its durable preservation.
    from gateway.run_turn_lease_wait import preserve_lease_wait
    spooled = asyncio.Event()
    loop = asyncio.get_running_loop()

    def preserve(*args):
        preserve_lease_wait(*args)
        loop.call_soon_threadsafe(spooled.set)

    monkeypatch.setattr("gateway.run_turn_lease_wait.preserve_lease_wait", preserve)
    runner.session_store.load_transcript.side_effect = AssertionError("lease is still held")
    tokens = object()
    runner._set_session_env = MagicMock(return_value=tokens)
    runner._clear_session_env = MagicMock()
    runner._run_agent = pytest.fail
    runner._post_turn_goal_continuation = AsyncMock()
    event = _event()
    operation = (runner._handle_message(event) if full_dispatch else
                 runner._handle_message_with_agent(event, _source(), "agent:main:telegram:group:-1001:12345", 1))
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(spooled.wait(), 5)
        assert not task.done()
        runner.session_store.load_transcript.assert_not_called()
    finally:
        # This probe models process shutdown. User cancellation deliberately retires
        # the spool instead, exercised by the inbound exit-intent coverage.
        runner._draining = True
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert runner._turn_leases.release(holder)
    runner._clear_session_env.assert_called_once_with(tokens)
    runner._post_turn_goal_continuation.assert_not_awaited()
    assert event._gateway_lease_wait_spool.exists()


# ---------------------------------------------------------------------------
# Bounded registry
# ---------------------------------------------------------------------------


class _ObservedLock:
    """Forwarding lock that signals when an acquire has to wait."""

    def __init__(self, lock):
        self._lock = lock
        self.blocked = asyncio.Queue()

    async def acquire(self):
        if self._lock.locked():
            self.blocked.put_nowait(None)
        return await self._lock.acquire()

    def locked(self):
        return self._lock.locked()

    def release(self):
        self._lock.release()


class _GatedLock:
    """Forwarding lock that pauses an otherwise-uncontended acquire."""

    def __init__(self, lock):
        self._lock = lock
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()

    async def acquire(self):
        self.started.set()
        await self.proceed.wait()
        return await self._lock.acquire()

    def locked(self):
        return self._lock.locked()

    def release(self):
        self._lock.release()


def test_registry_does_not_evict_lease_during_waiter_handoff():
    """A woken waiter must stay in the original serialization domain.

    ``asyncio.Lock.release()`` unlocks before the selected waiter resumes.
    Capacity eviction in that handoff window must not orphan the old lock and
    let a later acquire for the same session take a second lock concurrently.
    """

    async def scenario():
        registry = SessionTurnLeaseRegistry(max_entries=1)
        first = await registry.acquire(
            "shared", owner_key="first", generation=1, timeout=1
        )
        lease = registry._leases["shared"]
        observed = _ObservedLock(lease.lock)
        lease.lock = observed

        waking_task = asyncio.create_task(
            registry.acquire("shared", owner_key="waking", generation=1, timeout=1)
        )
        await asyncio.wait_for(observed.blocked.get(), timeout=1)

        assert registry.release(first) is True
        # _get_or_create("other") runs before this acquire first yields, in
        # the unlocked handoff window before waking_task resumes.
        other = await registry.acquire(
            "other", owner_key="other", generation=1, timeout=1
        )
        waking = await waking_task

        assert registry._leases.get("shared") is lease

        successor_task = asyncio.create_task(
            registry.acquire("shared", owner_key="successor", generation=2, timeout=1)
        )
        await asyncio.wait_for(observed.blocked.get(), timeout=1)
        assert not successor_task.done()

        assert registry.release(waking) is True
        successor = await successor_task
        assert registry.release(successor) is True
        assert registry.release(other) is True

    _run(scenario())


def test_registry_does_not_evict_an_uncontended_acquire_before_it_locks():
    """Every pending acquire is protected, even if the lock looked free."""

    async def scenario():
        registry = SessionTurnLeaseRegistry(max_entries=1)
        seed = await registry.acquire(
            "shared", owner_key="seed", generation=1, timeout=1
        )
        assert registry.release(seed) is True

        lease = registry._leases["shared"]
        gated = _GatedLock(lease.lock)
        lease.lock = gated
        pending_task = asyncio.create_task(
            registry.acquire("shared", owner_key="pending", generation=2, timeout=1)
        )
        await asyncio.wait_for(gated.started.wait(), timeout=1)

        other = await registry.acquire(
            "other", owner_key="other", generation=1, timeout=1
        )
        assert registry._leases.get("shared") is lease

        gated.proceed.set()
        pending = await pending_task
        assert registry.release(pending) is True
        assert registry.release(other) is True

    _run(scenario())


def test_timed_out_acquire_does_not_pin_idle_registry_entry():
    async def scenario():
        registry = SessionTurnLeaseRegistry(max_entries=1)
        holder = await registry.acquire(
            "shared", owner_key="holder", generation=1, timeout=1
        )

        with pytest.raises(TurnLeaseTimeoutError):
            await registry.acquire(
                "shared", owner_key="timeout", generation=2, timeout=0.02
            )

        assert registry.release(holder) is True
        other = await registry.acquire(
            "other", owner_key="other", generation=1, timeout=1
        )
        assert set(registry._leases) == {"other"}
        assert registry.release(other) is True

    _run(scenario())


def test_cancelled_acquire_does_not_pin_idle_registry_entry():
    async def scenario():
        registry = SessionTurnLeaseRegistry(max_entries=1)
        holder = await registry.acquire(
            "shared", owner_key="holder", generation=1, timeout=1
        )
        lease = registry._leases["shared"]
        observed = _ObservedLock(lease.lock)
        lease.lock = observed

        cancelled_task = asyncio.create_task(
            registry.acquire("shared", owner_key="cancelled", generation=2, timeout=1)
        )
        await asyncio.wait_for(observed.blocked.get(), timeout=1)
        cancelled_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled_task

        assert registry.release(holder) is True
        other = await registry.acquire(
            "other", owner_key="other", generation=1, timeout=1
        )
        assert set(registry._leases) == {"other"}
        assert registry.release(other) is True

    _run(scenario())


# ---------------------------------------------------------------------------
# Mid-turn rotation rebind
# ---------------------------------------------------------------------------


def test_rebind_moves_serialization_to_new_session_id():
    """After a mid-turn compression rotation, an alias key acquiring the NEW
    id must wait behind the holder; release under the new id frees it."""

    async def scenario():
        registry = SessionTurnLeaseRegistry()
        token = await registry.acquire("parent", owner_key="key-a", generation=1, timeout=5)
        assert registry.rebind(token, "child") is True
        assert token is not None and token.session_id == "child"

        # Alias key resolving the fresh child id serializes behind the holder.
        waiter = asyncio.create_task(
            registry.acquire("child", owner_key="key-b", generation=1, timeout=5)
        )
        await asyncio.sleep(0.02)
        assert not waiter.done()

        assert registry.release(token) is True
        t2 = await waiter
        assert t2 is not None
        registry.release(t2)

    _run(scenario())


def test_rebind_does_not_replace_target_during_waiter_handoff():
    """A target with a waking waiter is still a live lease domain."""

    async def scenario():
        registry = SessionTurnLeaseRegistry()
        target_holder = await registry.acquire(
            "target", owner_key="target-holder", generation=1, timeout=1
        )
        target_lease = registry._leases["target"]
        observed = _ObservedLock(target_lease.lock)
        target_lease.lock = observed
        target_waiter_task = asyncio.create_task(
            registry.acquire(
                "target", owner_key="target-waiter", generation=2, timeout=1
            )
        )
        await asyncio.wait_for(observed.blocked.get(), timeout=1)

        source_holder = await registry.acquire(
            "source", owner_key="source-holder", generation=1, timeout=1
        )
        assert registry.release(target_holder) is True

        # The target lock is briefly unlocked, but its selected waiter has
        # not resumed. Rebind must not replace that serialization domain.
        assert registry.rebind(source_holder, "target") is False
        target_waiter = await target_waiter_task
        assert registry._leases["target"] is target_lease

        assert registry.release(target_waiter) is True
        assert registry.release(source_holder) is True

    _run(scenario())


# ---------------------------------------------------------------------------
# GatewayRunner wiring
# ---------------------------------------------------------------------------


def test_runner_release_turn_lease_is_token_scoped_and_bare_safe():
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    # Bare runner without __init__: must be a safe no-op (pitfall #17).
    assert runner._release_turn_lease("key-a", 1) is False

    async def scenario():
        runner._turn_leases = SessionTurnLeaseRegistry()
        token = await runner._turn_leases.acquire(
            "sess-r", owner_key="key-a", generation=1, timeout=5
        )
        runner._session_state("key-a").turn.lease_tokens[1] = token
        # Wrong generation: pops nothing, releases nothing.
        assert runner._release_turn_lease("key-a", 2) is False
        assert runner._turn_leases._leases["sess-r"].holder is token
        # Right (key, generation): releases.
        assert runner._release_turn_lease("key-a", 1) is True
        # Idempotent.
        assert runner._release_turn_lease("key-a", 1) is False
        # Empty key guard.
        assert runner._release_turn_lease("", 1) is False

    _run(scenario())




# ---------------------------------------------------------------------------
# Cancellation while the contention callback is still running
# ---------------------------------------------------------------------------


async def _yield(times=10):
    for _ in range(times):
        await asyncio.sleep(0)


def test_cancel_after_lock_won_while_contention_callback_runs_releases_lock():
    """Won the lock, callback still in flight, task cancelled: the lock must not stay held."""

    async def scenario():
        registry = SessionTurnLeaseRegistry()
        holder = await registry.acquire("s", owner_key="machine", generation=1)
        released_seen = asyncio.Event()

        async def ack_still_sending(token):
            await token.released_event.wait()
            released_seen.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(registry.acquire(
            "s", owner_key="user", generation=2, timeout=60, on_contended=ack_still_sending,
        ))
        await _yield()
        registry.release(holder)
        await asyncio.wait_for(released_seen.wait(), 30)
        lease = registry._leases["s"]
        while not lease.lock.locked():
            await asyncio.sleep(0)
        await _yield()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert not lease.lock.locked() and lease.holder is None
        assert lease.pending_acquires == 0
        successor = await asyncio.wait_for(
            registry.acquire("s", owner_key="next", generation=3, timeout=1), 30)
        assert successor is not None
        registry.release(successor)

    _run(scenario())


def test_second_cancel_while_cancelled_callback_unwinds_never_leaks_the_waiter():
    """A second cancel during the callback's slow unwind must not detach the lock waiter."""

    async def scenario():
        registry = SessionTurnLeaseRegistry()
        holder = await registry.acquire("s", owner_key="machine", generation=1)
        started, gate = asyncio.Event(), asyncio.Event()

        async def slow_unwind(_token):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await gate.wait()
                raise

        task = asyncio.create_task(registry.acquire(
            "s", owner_key="user", generation=2, timeout=60, on_contended=slow_unwind,
        ))
        await asyncio.wait_for(started.wait(), 30)
        task.cancel()
        await _yield()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        registry.release(holder)
        await _yield()
        gate.set()
        await _yield()
        lease = registry._leases["s"]
        assert not lease.lock.locked() and lease.holder is None
        assert lease.pending_acquires == 0
        successor = await asyncio.wait_for(
            registry.acquire("s", owner_key="next", generation=3, timeout=1), 30)
        assert successor is not None
        registry.release(successor)

    _run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["active_marker", "wait_spool"])
async def test_cleanup_cancellation_releases_turn_ownership(monkeypatch, tmp_path, cleanup):
    """Cancelling either cleanup await must not leave the next message behind a finished turn."""
    import threading
    from types import SimpleNamespace
    from gateway import active_lease_io, run_turn_lease_wait
    from tests.gateway.test_duplicate_user_message import _bootstrap, _event

    runner = _bootstrap(monkeypatch, tmp_path)
    runner._turn_leases = SessionTurnLeaseRegistry()
    event = _event()
    key = runner._session_key_for_source(event.source)
    lease = MagicMock()
    release_soon = MagicMock()
    monkeypatch.setattr(active_lease_io, "release_soon", release_soon)
    runner._claim_active_session_slot = lambda *_: (lease, None)
    runner._run_post_turn_hooks = AsyncMock()
    clearing = asyncio.Event()
    finish_spool = threading.Event()
    loop = asyncio.get_running_loop()

    async def clear_marker(session_key, token):
        clearing.set()
        await asyncio.Event().wait()

    def retire_spool(runner, event, *, discard):
        loop.call_soon_threadsafe(clearing.set)
        finish_spool.wait(10)

    if cleanup == "wait_spool":
        monkeypatch.setattr(event, "_gateway_lease_wait_spool", tmp_path / "spooled.json", raising=False)
        monkeypatch.setattr(run_turn_lease_wait, "retire_lease_wait", retire_spool)
    runner._async_session_store = SimpleNamespace(
        _store=runner.session_store, clear_turn_active=clear_marker)

    async def run_turn(event, source, session_key, generation):
        token = await runner._turn_leases.acquire(
            "sess-dedup", owner_key=session_key, generation=generation, timeout=5)
        runner._session_state(session_key).turn.lease_tokens[generation] = token
        event._gateway_active_turn_session_key = session_key
        event._gateway_active_turn_token = "marker-token"
        return "completed reply"

    runner._handle_message_with_agent = run_turn
    task = asyncio.create_task(runner._handle_message(event))
    try:
        await asyncio.wait_for(clearing.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        finish_spool.set()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    state = runner._session_state(key)
    assert (state.turn.agent, state.turn.lease_tokens) == (None, {})
    release_soon.assert_called_once_with(lease)
    successor = await runner._turn_leases.acquire(
        "sess-dedup", owner_key=key, generation=2, timeout=5)
    assert successor is not None
    assert runner._turn_leases.release(successor)


def _finished_turn_runner(monkeypatch, tmp_path):
    """A runner whose turns take the real session lease and finish with a reply."""
    from gateway import active_lease_io
    from tests.gateway.test_duplicate_user_message import _bootstrap, _event

    runner = _bootstrap(monkeypatch, tmp_path)
    runner._turn_leases = SessionTurnLeaseRegistry()
    monkeypatch.setattr(active_lease_io, "release_soon", MagicMock())
    runner._claim_active_session_slot = lambda *_: (MagicMock(), None)
    runner._run_post_turn_hooks = AsyncMock()
    generations = iter(range(1, 100))
    current = {}

    def begin(key):
        current[key] = next(generations)
        return current[key]

    runner._begin_session_run_generation = begin
    runner._is_session_run_current = lambda key, gen: current.get(key) == gen
    runs = []

    async def run_turn(event, source, session_key, generation):
        token = await runner._turn_leases.acquire(
            "sess-dedup", owner_key=session_key, generation=generation, timeout=1)
        runner._session_state(session_key).turn.lease_tokens[generation] = token
        runs.append(generation)
        return f"reply {generation}"

    runner._handle_message_with_agent = run_turn
    return runner, runs, _event


@pytest.mark.asyncio
async def test_failed_work_count_does_not_hold_the_session_after_a_finished_turn(monkeypatch, tmp_path):
    """Regression for #8065: the turn-boundary count raised inside the slot release, so the
    finished turn kept its running slot and lease and every later message waited it out."""
    runner, runs, event = _finished_turn_runner(monkeypatch, tmp_path)
    key = runner._session_key_for_source(event().source)
    counts = []

    def count():
        counts.append(1)
        if len(counts) == 2:  # the release boundary of the first turn
            raise RuntimeError("dictionary changed size during iteration")
        return 0

    runner._active_work_count = count
    assert await runner._handle_message(event()) == "reply 1"
    state = runner._session_state(key)
    assert (state.turn.agent, state.turn.lease_tokens) == (None, {})
    assert not runner._is_session_running(key)

    assert await asyncio.wait_for(runner._handle_message(event()), 5) == "reply 2"
    assert runs == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["_restore_pending_one_turn_model_override", "_release_running_agent_state"])
async def test_raising_turn_cleanup_still_frees_its_generation_lease(monkeypatch, tmp_path, cleanup):
    """A cleanup step that raises stays visible, but never strands the next admission behind its lease.
    The state release raises after clearing the slot, where the turn-boundary count used to raise."""
    runner, runs, event = _finished_turn_runner(monkeypatch, tmp_path)
    key = runner._session_key_for_source(event().source)
    original = getattr(runner, cleanup)

    def broken(*args, **kwargs):
        monkeypatch.setattr(runner, cleanup, original)
        if cleanup == "_release_running_agent_state":
            original(*args, **kwargs)
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(runner, cleanup, broken)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await runner._handle_message(event())
    assert runner._session_state(key).turn.lease_tokens == {}

    assert await asyncio.wait_for(runner._handle_message(event()), 5) == "reply 2"
    assert runs == [1, 2]


@pytest.mark.asyncio
async def test_displaced_finalizer_with_raising_cleanup_keeps_the_successor_lease(monkeypatch, tmp_path):
    """A turn displaced by /stop unwinds after its successor took the lease. Its finalizer, even when a
    cleanup step raises, frees only its own generation: the successor keeps the lease and running slot."""
    runner, runs, event = _finished_turn_runner(monkeypatch, tmp_path)
    key = runner._session_key_for_source(event().source)
    first_turn = runner._handle_message_with_agent
    successor = {}

    async def displaced_turn(ev, source, session_key, generation):
        reply = await first_turn(ev, source, session_key, generation)
        # The successor is admitted on a fresh session id while the displaced turn still holds its own.
        tokens = runner._session_state(session_key).turn.lease_tokens
        next_gen = runner._begin_session_run_generation(session_key)
        successor["token"] = await runner._turn_leases.acquire(
            "sess-successor", owner_key=session_key, generation=next_gen, timeout=1)
        tokens[next_gen] = successor["token"]
        runner._session_state(session_key).turn.agent = "successor-agent"
        return reply

    def broken_restore(*_args, **_kwargs):
        raise RuntimeError("cleanup failed")

    runner._handle_message_with_agent = displaced_turn
    monkeypatch.setattr(runner, "_restore_pending_one_turn_model_override", broken_restore)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await runner._handle_message(event())

    state = runner._session_state(key)
    assert "sess-dedup" not in runner._turn_leases._leases or runner._turn_leases._leases["sess-dedup"].holder is None
    assert runner._turn_leases._leases["sess-successor"].holder is successor["token"]
    assert list(state.turn.lease_tokens) == [2]
    assert state.turn.agent == "successor-agent"
    assert runs == [1]
