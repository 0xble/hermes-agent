"""An interval /loop tick queued behind a running reply belongs to its own admitted turn: that reply does not
complete it, and a tick whose admission left the queue without running is released."""

import asyncio
from types import SimpleNamespace

import pytest

from gateway.run import GatewayRunner
from gateway.session_automation import route_wake_identity
from hermes_cli.goals import manager as goals
KEY = "agent:main:telegram:dm:1"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / ".hermes").mkdir()
    goals._DB_CACHE.clear()
    goals._get_session_db()
    yield
    goals._DB_CACHE.clear()


def _runner():
    runner = object.__new__(GatewayRunner)
    runner._session_key_for_source = lambda _source: KEY

    async def in_executor(fn, *args):
        return fn(*args)

    runner._run_in_executor_with_context = in_executor
    runner._build_process_event_source = lambda fields: SimpleNamespace(**fields)
    runner._running_agents = {}
    return runner


def _queued_tick(runner, sid, *, queued=False):
    """A Telegram loop whose tick is claimed; returns ``(claim token, the identity its turn is admitted as)``."""
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    mgr = LoopManager(sid)
    dispatch_loop_command(mgr, "1m check CI")
    mgr.state.route = {"platform": "telegram", "chat_id": "1"}
    mgr._save()
    assert mgr.fire_tick(queued=queued)
    token = mgr.state.queued_turn
    return token, route_wake_identity(runner, SimpleNamespace(), "loop-tick", token)  # what admit_route_wake admits


@pytest.mark.parametrize("after_restart", [False, True])
@pytest.mark.parametrize("queued", [False, True])
def test_the_reply_a_tick_queued_behind_does_not_complete_it(home, after_restart, queued):
    from hermes_cli.loops import LoopManager

    runner = _runner()
    turn_id, _identity = _queued_tick(runner, "sid-q", queued=queued)
    if after_restart:
        runner._gateway_started_at = LoopManager("sid-q").state.last_fired_at + 1
    completed = []

    async def manager(*_a, **_k):
        mgr = LoopManager("sid-q")
        real = mgr.complete_tick
        mgr.complete_tick = lambda text: (completed.append(text), real(text))[1]
        return mgr

    runner._post_turn_manager = manager

    async def finish(message_id, text):
        await runner._post_turn_loop_completion(session_entry=None, source=None, final_response=text,
                                                turn_id=message_id)

    asyncio.run(finish("human-message-1", "the busy reply"))
    assert completed == [] and LoopManager("sid-q").state.awaiting_response
    if queued:
        mgr = LoopManager("sid-q")
        assert mgr.bind_queued_tick((mgr.state.created_at, mgr.state.ticks_fired), turn_id, 9)
    asyncio.run(finish(turn_id, "the tick's answer"))
    state = LoopManager("sid-q").state
    assert completed == ["the tick's answer"] and not state.awaiting_response and state.queued_turn == ""


@pytest.mark.parametrize("queued", [False, True])
def test_a_queued_tick_dropped_before_it_ran_is_released(home, monkeypatch, queued):
    from gateway import session_authorities, session_persistence
    from hermes_cli.loops import LoopManager

    runner = _runner()
    _token, identity = _queued_tick(runner, "sid-c", queued=queued)
    pending = [SimpleNamespace(request_id=identity)]
    authority = SimpleNamespace(logical_owner=lambda sid: sid)
    store = SimpleNamespace(admissions=SimpleNamespace(list=lambda session_id: list(pending)),
                            bindings=SimpleNamespace(lineage_owner=lambda sid: sid))
    monkeypatch.setattr(session_authorities, "active_authority", lambda _runner: authority)
    monkeypatch.setattr(session_persistence, "authority_persistence", lambda _authority: store)

    def scan():
        state = LoopManager("sid-c").state
        asyncio.run(runner._loop_wakeup_fire_one("sid-c", state, state.last_fired_at + 60, set()))
        return LoopManager("sid-c").state

    assert scan().awaiting_response  # still queued behind the reply: the claim stays
    pending.clear()  # prompt.cancel made the admission terminal; no post-turn hook will run
    recovered_at = LoopManager("sid-c").state.last_fired_at + 600
    monkeypatch.setattr("hermes_cli.loops.time.time", lambda: recovered_at)
    state = scan()
    assert not state.awaiting_response and state.queued_turn == "" and state.status == "active"
    assert state.ticks_fired == 1 and state.next_due_at == recovered_at + 60


def test_the_tick_claim_and_its_turn_are_one_write(home):
    """P1-b: no window in which the tick is claimed but its turn is unnamed (any reply could complete it)."""
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    dispatch_loop_command(LoopManager("sid-w"), "1m check CI")
    mgr = LoopManager("sid-w")
    assert mgr.fire_tick()
    stored = LoopManager("sid-w").state  # a reader right after the claim, from the store
    assert stored.awaiting_response and stored.queued_turn and stored.queued_turn == mgr.state.queued_turn


def test_only_a_queued_claim_can_bind_once_when_it_reaches_the_front(home):
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    mgr = LoopManager("pending")
    dispatch_loop_command(mgr, "1m check CI")
    assert mgr.fire_tick(queued=True)
    tick = mgr.state.created_at, mgr.state.ticks_fired
    claim = mgr.state.queued_turn
    assert not mgr.bind_queued_tick(tick, "wrong", 2)
    assert not mgr.bind_queued_tick((tick[0], tick[1] + 1), claim, 2)
    assert mgr.bind_queued_tick(tick, claim, 3)
    assert not mgr.bind_queued_tick(tick, claim, 4)
    assert LoopManager("pending").state.run_generation == 3

    # A direct owner can legitimately have generation zero. It is already bound.
    direct = LoopManager("direct")
    dispatch_loop_command(direct, "1m check CI")
    assert direct.fire_tick(0)
    assert not direct.bind_queued_tick(
        (direct.state.created_at, direct.state.ticks_fired), direct.state.queued_turn, 1)
    assert LoopManager("direct").state.run_generation == 0


def test_compression_between_route_lookup_and_binding_follows_exact_claim(home, monkeypatch):
    from hermes_cli.loops import LoopManager
    from persistence.sqlite.workers._compression import _migrate_worker_automation

    runner = _runner()
    entry = SimpleNamespace(session_id="parent")
    runner.session_store = SimpleNamespace(lookup_by_session_key=lambda key: entry)
    claim, _ = _queued_tick(runner, "parent", queued=True)
    state = LoopManager("parent").state
    tick = state.created_at, state.ticks_fired
    original = LoopManager.bind_queued_tick
    def move(mgr, *args):
        if mgr.session_id == "parent":
            holder = goals._get_session_db()._store.holder()
            with holder._lock:
                _migrate_worker_automation(holder, holder._conn, "parent", "child")
                holder._conn.commit()
            entry.session_id = "child"
        return original(mgr, *args)
    monkeypatch.setattr(LoopManager, "bind_queued_tick", move)
    monkeypatch.setattr("hermes_cli.session_controls.compression_successor", lambda sid: "child")
    current = asyncio.run(runner._loop_wake_execution_current(
        "parent", tick, SimpleNamespace(), run_generation=4, queued_claim=claim))
    assert current == ("child", state.control_generation)
    assert LoopManager("child").state.run_generation == 4


def test_a_command_never_queues_behind_an_authority_turn(home):
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    mgr = LoopManager("command")
    dispatch_loop_command(mgr, "1m /status")
    assert mgr.fire_tick(queued=True) is None
    saved = LoopManager("command").state
    assert not saved.awaiting_response and saved.ticks_fired == 0


def test_a_stale_manager_never_restores_a_replaced_loop(home):
    """P1-b: the tick lifecycle writes are compare-and-set against the row the manager read."""
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    dispatch_loop_command(LoopManager("sid-r"), "1m old loop")
    old = LoopManager("sid-r")
    assert old.fire_tick()
    dispatch_loop_command(LoopManager("sid-r"), "5m new loop")  # the user replaces the loop mid-tick
    outcome = old.complete_tick("old tick's answer")
    assert outcome["error_code"] == "state_changed" and not outcome["stopped"] and not outcome["message"]
    old.abandon_tick()
    state = LoopManager("sid-r").state
    assert state.prompt == "new loop" and not state.awaiting_response and state.ticks_fired == 0
    # And a second driver racing the same due tick: only one claim lands.
    first, second = LoopManager("sid-r"), LoopManager("sid-r")
    first.state.next_due_at = second.state.next_due_at = 0
    assert first.fire_tick() and second.fire_tick() is None
    assert LoopManager("sid-r").state.queued_turn == first.state.queued_turn


def test_a_stopped_or_replaced_loop_drops_its_unstarted_tick_turn(home):
    """P1-a: the turn a tick was admitted as runs only while its loop still holds that claim."""
    from gateway.run_loop_acceptance import loop_tick_is_current
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    runner = _runner()

    def current(turn_id, sid):
        event = SimpleNamespace(message_id=turn_id, metadata={"gateway_session_id": sid})
        return asyncio.run(loop_tick_is_current(runner, event, sid))

    _token, stop_turn = _queued_tick(runner, "sid-s")
    assert current(stop_turn, "sid-s")
    dispatch_loop_command(LoopManager("sid-s"), "stop")
    assert not current(stop_turn, "sid-s")

    _token, old_turn = _queued_tick(runner, "sid-x")
    dispatch_loop_command(LoopManager("sid-x"), "1m new loop")
    assert not current(old_turn, "sid-x")
    assert asyncio.run(loop_tick_is_current(runner, SimpleNamespace(message_id="human-1", metadata={}), "sid-x"))


def test_a_slash_command_ticks_turn_is_not_dropped_by_its_own_completion(home):
    """``/loop 1m /<skill>``: the watcher completes the tick right after ``handle_message`` only spawned the
    command's turn; that turn must still run when it reaches the claim guard (``--times 1`` ran nothing)."""
    from gateway.config import Platform
    from gateway.run_loop_acceptance import loop_tick_is_current
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    runner = _runner()
    source = SimpleNamespace(platform=Platform.TELEGRAM, chat_id="1", thread_id=None, message_id=None)
    spawned = []

    async def handle_message(event):  # the adapter only starts the turn in the background
        event._gateway_accepted = True
        spawned.append(event)

    runner.session_store = SimpleNamespace(_entries={})
    runner._loop_route_source = lambda _route, _profile: (source, KEY)
    runner._delivery_adapter_for = lambda _source: SimpleNamespace(handle_message=handle_message)
    runner._prime_revived_route = lambda _adapter, _source: None
    runner._revived_sender_authorized = lambda *_a: True
    dispatch_loop_command(LoopManager("sid-slash"), "1m /my-skill check CI --times 1")
    mgr = LoopManager("sid-slash")
    mgr.state.route, mgr.state.next_due_at = {"platform": "telegram", "chat_id": "1"}, 0
    mgr._save()

    state = LoopManager("sid-slash").state
    asyncio.run(runner._loop_wakeup_fire_one("sid-slash", state, state.next_due_at + 1, set()))
    assert [e.text for e in spawned] == ["/my-skill check CI"]
    assert asyncio.run(loop_tick_is_current(runner, spawned[0], "sid-slash"))


def test_a_slash_command_ticks_turn_never_completes_a_later_ticks_claim(home):
    """The slash tick was completed at dispatch; when its spawned skill turn finishes, a tick claimed
    meanwhile (another driver, or a replacing loop's tick queued behind that turn) keeps its claim."""
    from unittest.mock import AsyncMock

    from gateway.config import Platform
    from hermes_cli.loops import LoopManager, dispatch_loop_command

    runner = _runner()
    source = SimpleNamespace(platform=Platform.TELEGRAM, chat_id="1", thread_id=None, message_id=None)
    spawned = []

    async def handle_message(event):
        event._gateway_accepted = True
        spawned.append(event)

    runner.session_store = SimpleNamespace(_entries={})
    runner._loop_route_source = lambda _route, _profile: (source, KEY)
    runner._delivery_adapter_for = lambda _source: SimpleNamespace(handle_message=handle_message)
    runner._prime_revived_route = lambda _adapter, _source: None
    runner._revived_sender_authorized = lambda *_a: True
    dispatch_loop_command(LoopManager("sid-sh"), "1m /my-skill check CI")
    mgr = LoopManager("sid-sh")
    mgr.state.route, mgr.state.next_due_at = {"platform": "telegram", "chat_id": "1"}, 0
    mgr._save()
    state = LoopManager("sid-sh").state
    asyncio.run(runner._loop_wakeup_fire_one("sid-sh", state, state.next_due_at + 1, set()))
    slash_turn = spawned[0]

    token, _identity = _queued_tick(runner, "sid-sh")  # a later tick claimed while the skill turn runs
    runner.session_store = object()
    runner._async_session_store = SimpleNamespace(
        _store=runner.session_store, get_or_create_session=AsyncMock(return_value=SimpleNamespace(session_id="sid-sh")))
    runner._post_turn_manager = AsyncMock(side_effect=lambda *_a, **_k: LoopManager("sid-sh"))
    runner._post_turn_goal_continuation = AsyncMock()
    asyncio.run(runner._run_post_turn_hooks(agent_result="skill reply", source=source, is_internal=True,
                                            event=slash_turn))
    assert LoopManager("sid-sh").owns_tick(token)


def test_a_queued_tick_reaching_its_turn_while_paused_is_dropped_and_stays_due(home):
    """A tick queued behind a reply, then ``hermes pause``: its internal turn skips the inbound estop gate,
    so the claim guard holds it back and releases the claim without spending a run."""
    from agent.estop import disengage, engage
    from gateway.run_loop_acceptance import loop_tick_is_current
    from hermes_cli.loops import LoopManager

    runner = _runner()
    _token, identity = _queued_tick(runner, "sid-p")
    event = SimpleNamespace(message_id=identity, metadata={"gateway_session_id": "sid-p"})
    engage("test")
    try:
        assert not asyncio.run(loop_tick_is_current(runner, event, "sid-p"))
    finally:
        disengage()
    state = LoopManager("sid-p").state
    assert state.status == "active" and not state.awaiting_response and state.ticks_fired == 0
    assert LoopManager("sid-p").is_due()  # fires as soon as the pause lifts, not one interval later
    # A human turn is not this guard's to hold: the inbound estop gate already answered it.
    engage("test")
    try:
        assert asyncio.run(loop_tick_is_current(runner, SimpleNamespace(message_id="human-1", metadata={}), "sid-p"))
    finally:
        disengage()


@pytest.mark.parametrize("queued", [False, True])
def test_worker_compression_keeps_the_tick_claim(home, queued):
    """P1-c: the compression migration's codec round-trips the claim (and the heartbeat form's quiet flag)."""
    from hermes_cli.loops import LoopManager, dispatch_loop_command
    from persistence.sqlite.workers._compression import _migrate_worker_automation

    dispatch_loop_command(LoopManager("parent-1"), "1m check CI --later --forever")
    mgr = LoopManager("parent-1")
    mgr.state.next_due_at = 0
    assert mgr.fire_tick(7, queued=queued)
    token = mgr.state.queued_turn
    holder = goals._get_session_db()._store.holder()
    with holder._lock:
        _migrate_worker_automation(holder, holder._conn, "parent-1", "child-1")
        holder._conn.commit()
    child = LoopManager("child-1").state
    assert child.awaiting_response and child.queued_turn == token and child.quiet
    assert child.claim_phase == ("queued" if queued else "started")
    assert child.run_generation == (0 if queued else 7)
    assert child.tick_id == mgr.state.tick_id and child.control_generation == mgr.state.control_generation
    assert LoopManager("child-1").owns_tick(token)
