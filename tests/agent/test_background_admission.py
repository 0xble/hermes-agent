"""Adaptive background admission: congestion halves a quota domain's limit, sustained success
grows it back, attended turns never wait (Kanban t_bfe65db8, Netflix AIMDLimit, Google SRE
adaptive throttling).

On 2026-12-04 the local proxy sustained 180-409 requests a minute of 429s after a 9:17 AM
overload, and 744 kanban runs ended rate-limited that morning. Background work kept sending into
the wall. The controller shares one state file per host, so every worker process sees the cut.
"""
import multiprocessing
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent import background_admission as ba
from agent.error_classifier import FailoverReason

def _bg(**extra):
    return SimpleNamespace(
        platform="cron", provider="custom", base_url="http://127.0.0.1:8317/v1", model="gpt-6.2-sol", **extra,
    )


_ROUTE, _ACCOUNT = ba._route_domains(_bg())


def _limit(key=_ROUTE):
    with ba._locked_state() as state:
        return ba._limit(state["domains"].get(key))


def _hold(count, key=_ROUTE):
    """``count`` background attempts in flight on ``key``; returns their agents."""
    agents = [_bg() for _ in range(count)]
    for agent in agents:
        assert ba.try_acquire(agent, (key,)) is True
    return agents


def _congest(reason=FailoverReason.overloaded, *, started_at=None):
    agent = _bg(_current_api_request_started_at=started_at if started_at is not None else ba.time.time())
    ba.record_congestion(agent, SimpleNamespace(reason=reason, status_code=503))


# --- the controller ------------------------------------------------------------------------------

def test_the_shared_state_never_names_a_profiles_model_or_endpoint():
    """The file is shared by every profile on the host (tenancy E2E: no foreign model id)."""
    agent = _bg()
    _hold(4)
    ba.record_congestion(agent, SimpleNamespace(reason=FailoverReason.rate_limit, status_code=429))
    assert _limit() == 2 and _limit(_ACCOUNT) == 1
    raw = ba._state_path().read_text(encoding="utf-8")
    assert "gpt-6.2-sol" not in raw and "127.0.0.1" not in raw


def test_a_domain_with_no_congestion_has_no_ceiling():
    _hold(200)
    assert _limit() is None


def test_an_outage_halves_admission_and_each_new_epoch_halves_it_again():
    _hold(16)
    _congest()
    assert _limit() == 8
    # Failures from attempts that were already in flight describe the old limit: no second cut.
    _congest(started_at=ba.time.time() - 5)
    assert _limit() == 8
    # An attempt admitted under the new limit that still fails cuts again, down to the floor.
    for expected in (4, 2, 1, 1):
        later = ba.time.time() + 1
        with patch.object(ba.time, "time", return_value=later):
            _congest(started_at=later)
        assert _limit() == expected


def test_a_full_domain_refuses_more_background_attempts():
    held = _hold(4)
    _congest()
    assert _limit() == 2
    assert ba.try_acquire(_bg(), (_ROUTE,)) is False
    for agent in held[:3]:
        ba.release_background_attempt(agent)
    assert ba.try_acquire(_bg(), (_ROUTE,)) is True


def test_only_an_account_rate_limit_throttles_other_models_on_the_account():
    _hold(4, _ACCOUNT)
    _congest(FailoverReason.overloaded)
    assert _limit(_ACCOUNT) is None
    _congest(FailoverReason.rate_limit)
    assert _limit(_ACCOUNT) == 2


@pytest.mark.parametrize("reason", [FailoverReason.billing, FailoverReason.auth, FailoverReason.context_overflow])
def test_client_and_quota_errors_never_cut(reason):
    _hold(4)
    _congest(reason)
    assert _limit() is None


def test_sustained_success_grows_the_limit_without_a_ceiling():
    held = _hold(4)
    _congest()
    for agent in held:
        ba.release_background_attempt(agent)
    assert _limit() == 2
    grown = []
    for _ in range(40):
        agents = _hold(min(int(_limit() or 1), 64))  # keep the domain in use
        for agent in agents:
            ba.release_background_attempt(agent, succeeded=True)
        grown.append(_limit())
    assert grown == sorted(grown)
    assert grown[-1] > 4  # past the in-flight count it was cut from: nothing caps growth


def test_an_idle_domain_learns_nothing_from_success():
    held = _hold(8)
    _congest()
    for agent in held:
        ba.release_background_attempt(agent)
    assert _limit() == 4
    for _ in range(20):
        (agent,) = _hold(1)  # 1 in flight is under half of 4
        ba.release_background_attempt(agent, succeeded=True)
    assert _limit() == 4


def test_a_quiet_domain_becomes_unlimited_again(monkeypatch):
    _hold(8)
    _congest()
    later = ba.time.time() + ba.IDLE_RESET_S + 1
    monkeypatch.setattr(ba.time, "time", lambda: later)
    assert _limit() is None


def test_a_first_byte_spike_cuts_like_a_503():
    def attempt(ttfb):
        (agent,) = _hold(1)
        start = ba.time.time()
        agent._current_api_request_started_at = start
        agent._last_api_first_chunk_at = start + ttfb
        ba.release_background_attempt(agent, succeeded=True)

    _hold(3)
    for _ in range(5):
        attempt(4.0)
    assert _limit() is None
    attempt(4.0 * ba.LATENCY_SPIKE_RATIO)  # under the absolute floor: ordinary variance
    assert _limit() is None
    attempt(60.0)
    assert _limit() == 2


def test_a_slow_model_never_cuts_its_accounts_other_models():
    """Only an account rate limit is evidence against the whole account, never one model's latency."""
    def attempt(ttfb):
        agent = _bg()
        assert ba.try_acquire(agent, (_ROUTE, _ACCOUNT)) is True
        start = ba.time.time()
        agent._current_api_request_started_at = start
        agent._last_api_first_chunk_at = start + ttfb
        ba.release_background_attempt(agent, succeeded=True)

    for _ in range(5):
        attempt(4.0)
    attempt(60.0)
    assert _limit(_ROUTE) == 1
    assert _limit(_ACCOUNT) is None


def test_mistyped_state_fails_open():
    now = ba.time.time()
    ba._state_path().parent.mkdir(parents=True, exist_ok=True)
    ba._state_path().write_text(ba.json.dumps({
        "permits": {"bad": {"keys": 5, "pid": os.getpid(), "started_at": now}},
        "domains": {_ROUTE: {"limit": 2, "successes": "many", "cut_at": now, "updated_at": now}},
    }), encoding="utf-8")
    held = _hold(2)
    for agent in held:
        ba.release_background_attempt(agent, succeeded=True)
    assert _limit() == 3


@pytest.mark.parametrize(("extra", "background"), [
    ({"_turn_origin": "background_review"}, True),
    ({"_turn_origin": "background_review", "_turn_user_intervened": True}, False),
    ({"_turn_origin": "side_question"}, False),
    ({"_turn_provenance": "relay"}, True),
    ({"_turn_provenance": "process"}, True),
    ({"_turn_provenance": "goal_loop"}, True),
    ({"_turn_provenance": "goal_loop", "_turn_user_intervened": True}, False),
    ({}, False),
])
def test_a_review_fork_of_an_attended_chat_is_background(extra, background):
    agent = SimpleNamespace(platform="telegram", **extra)
    assert ba.is_background_turn(agent) is background


def test_an_error_recovered_before_classification_returns_its_permit():
    from agent import turn_api_error

    [agent] = _hold(1)
    agent.thinking_callback = None
    agent._invoke_api_request_error_hook = lambda **_kw: None
    with patch.object(turn_api_error, "recover_before_classification", return_value=(True, "prompt")):
        verdict = turn_api_error.handle_api_error(
            agent, api_error=RuntimeError("boom"), _retry=SimpleNamespace(), thinking_spinner=None,
            messages=[], api_messages=[], api_kwargs={}, system_message=None, active_system_prompt="prompt",
            conversation_history=[], approx_tokens=0, retry_count=0, max_retries=3, compression_attempts=0,
            max_compression_attempts=3, api_call_count=1, api_request_id="r", api_start_time=0.0,
            effective_task_id="t", turn_id="u",
        )
    assert verdict.action == "continue"
    assert _no_permits_left()
    assert getattr(agent, "_background_permit", None) is None


def test_permits_of_dead_processes_and_unreadable_state_fail_open():
    _hold(4)
    _congest()
    with ba._locked_state() as state:
        for permit in state["permits"].values():
            permit["pid"] = 2 ** 22 + 12345  # no such process
    assert ba.try_acquire(_bg(), (_ROUTE,)) is True
    ba._state_path().write_text("{not json", encoding="utf-8")
    assert _limit() is None


def _acquire_in_child(home, count, queue):
    os.environ["HERMES_HOME"] = home
    from agent import background_admission as child
    agents = [SimpleNamespace() for _ in range(count)]
    queue.put([child.try_acquire(agent, (_ROUTE,)) for agent in agents])
    queue.get(timeout=60)  # hold the permits until the parent has looked


def test_permits_and_limits_are_shared_across_processes():
    """Kanban workers are separate processes: one worker's cut throttles the others."""
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    child = ctx.Process(target=_acquire_in_child, args=(os.environ["HERMES_HOME"], 6, queue))
    child.start()
    try:
        assert queue.get(timeout=60) == [True] * 6
        _congest()
        assert _limit() == 3
        assert ba.try_acquire(_bg(), (_ROUTE,)) is False
    finally:
        queue.put("done")
        child.join(60)
    assert child.exitcode == 0
    assert ba.try_acquire(_bg(), (_ROUTE,)) is True  # its permits left with it


# --- the real turn loop --------------------------------------------------------------------------

def _saturate(agent):
    """Cut ``agent``'s route to 1 with that 1 permit held by another live attempt."""
    keys = ba._route_domains(agent)
    holder = SimpleNamespace()
    with ba._locked_state() as state:
        state["domains"][keys[0]] = {"limit": 1, "successes": 0, "cut_at": ba.time.time(), "updated_at": ba.time.time()}
    assert ba.try_acquire(holder, keys) is True
    return holder


def _no_permits_left():
    with ba._locked_state() as state:
        return state["permits"] == {}


def test_an_attended_turn_proceeds_while_background_admission_is_full():
    from tests.agent.test_noninteractive_fallback_retry import FALLBACK, _agent, _drive, _ok

    agent = _agent("telegram")
    _saturate(agent)
    result, calls, _sleeps = _drive(agent, lambda route, _now: _ok("answered"))
    assert result["final_response"] == "answered"
    assert len(calls) == 1 and calls[0][0] != FALLBACK


def test_a_background_turn_waits_for_room_then_runs():
    from tests.agent.test_noninteractive_fallback_retry import _agent, _drive, _ok

    agent = _agent("cron")
    holder = _saturate(agent)
    refusals = []
    real_acquire = ba.try_acquire

    def acquire(agent_, keys, labels=None):
        admitted = real_acquire(agent_, keys, labels)
        if admitted is False:
            refusals.append(keys)
            ba.release_background_attempt(holder, succeeded=True)  # the other attempt finishes
        return admitted

    with patch.object(ba, "_fresh_kanban_turn", return_value=False), patch.object(ba, "try_acquire", side_effect=acquire):
        result, calls, sleeps = _drive(agent, lambda route, _now: _ok("done"))
    assert result["final_response"] == "done"
    assert len(refusals) == 1 and sleeps == [ba.POLL_S] and len(calls) == 1
    assert _no_permits_left()


def test_an_admission_wait_heartbeat_names_the_wait(monkeypatch):
    """The board's runtime cap reads this note to settle a run cut while waiting uncharged."""
    from tools import kanban_tools
    from tests.agent.test_noninteractive_fallback_retry import _agent

    notes = []
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test")
    monkeypatch.setattr(kanban_tools, "heartbeat_current_worker_from_env", lambda note=None: notes.append(note))
    monkeypatch.setattr(kanban_tools, "inject_new_comments_from_env", lambda _agent: False)
    agent = _agent("cron")
    agent._touch_activity(f"{ba.WAIT_ACTIVITY}, 30s")
    agent._touch_activity("background admission, 2s remaining")
    agent._touch_activity("running tool terminal")
    assert notes == [ba.WAIT_ACTIVITY, None, None]


def test_a_changed_heartbeat_note_is_not_throttled(monkeypatch):
    """A wait that starts inside the 60s heartbeat window must still reach the board at once."""
    import time as _time
    from tools import kanban_tools

    writes = []
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test")
    monkeypatch.setattr(kanban_tools, "_is_delegated_child_context", lambda: False)
    monkeypatch.setattr(kanban_tools, "_is_dispatcher_owned_worker", lambda: True)
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_last_attempt", _time.monotonic())
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_last_note", None)

    class _Board:
        def __enter__(self):
            return (SimpleNamespace(heartbeat_claim=lambda conn, tid, **kw: True), None)

        def __exit__(self, *exc):
            return False
    monkeypatch.setattr(kanban_tools, "_board", lambda *a, **k: _Board())
    from hermes_cli import kanban_db_dispatch as kbd
    monkeypatch.setattr(kbd, "heartbeat_worker", lambda conn, tid, note=None, **kw: writes.append(note) or True)
    monkeypatch.setattr(kanban_tools, "_worker_run_id", lambda tid: 1)
    assert kanban_tools.heartbeat_current_worker_from_env() is False  # same note, inside the window
    assert kanban_tools.heartbeat_current_worker_from_env(note=ba.WAIT_ACTIVITY) is True
    assert kanban_tools.heartbeat_current_worker_from_env(note=ba.WAIT_ACTIVITY) is False
    assert writes == [ba.WAIT_ACTIVITY]


def test_a_failed_heartbeat_write_does_not_throttle_the_retry(monkeypatch):
    """The note is remembered only once written, so a failed write retries at the next touch."""
    import time as _time
    from tools import kanban_tools

    results = [False, True]
    writes = []
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test")
    monkeypatch.setattr(kanban_tools, "_is_delegated_child_context", lambda: False)
    monkeypatch.setattr(kanban_tools, "_is_dispatcher_owned_worker", lambda: True)
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_last_attempt", _time.monotonic())
    monkeypatch.setattr(kanban_tools, "_auto_heartbeat_last_note", None)

    class _Board:
        def __enter__(self):
            return (SimpleNamespace(heartbeat_claim=lambda conn, tid, **kw: True), None)

        def __exit__(self, *exc):
            return False
    monkeypatch.setattr(kanban_tools, "_board", lambda *a, **k: _Board())
    from hermes_cli import kanban_db_dispatch as kbd
    monkeypatch.setattr(kbd, "heartbeat_worker",
                        lambda conn, tid, note=None, **kw: writes.append(note) or results.pop(0))
    monkeypatch.setattr(kanban_tools, "_worker_run_id", lambda tid: 1)
    assert kanban_tools.heartbeat_current_worker_from_env(note=ba.WAIT_ACTIVITY) is False
    assert kanban_tools.heartbeat_current_worker_from_env(note=ba.WAIT_ACTIVITY) is True
    assert writes == [ba.WAIT_ACTIVITY, ba.WAIT_ACTIVITY]


def _cut_to_one_by_repeated_503s(agent):
    """Re-cut ``agent``'s route on 503s until its limit is 1, then hold that 1 permit elsewhere."""
    keys = ba._route_domains(agent)
    for _ in range(4):
        assert ba.try_acquire(SimpleNamespace(), keys) is True
    for step in range(4):
        later = ba.time.time() + step + 1
        with patch.object(ba.time, "time", return_value=later):
            failing = SimpleNamespace(provider=agent.provider, base_url=agent.base_url, model=agent.model,
                                      _current_api_request_started_at=later)
            ba.record_congestion(failing, SimpleNamespace(reason=FailoverReason.overloaded, status_code=503))
    with ba._locked_state() as state:
        assert ba._limit(state["domains"].get(keys[0])) == 1
        state["permits"] = {}
    holder = SimpleNamespace()
    assert ba.try_acquire(holder, keys) is True
    return holder


def test_a_route_cut_to_one_by_repeated_503s_fails_over_at_the_cap_to_a_healthy_later_route():
    """The 2026-12-09 case (deleg_0de788db): a subagent waited 25 min for a route re-cut to 1 on
    repeated 503s while a later chain entry was healthy. After the cap the turn moves to that
    entry, and the wait and the switch are recorded where the parent reads them."""
    from tests.agent.test_noninteractive_fallback_retry import FALLBACK, PRIMARY, _agent, _drive, _ok

    agent = _agent("subagent")
    _cut_to_one_by_repeated_503s(agent)
    with patch.object(ba, "ADMISSION_WAIT_CAP_S", 0.0):
        result, calls, sleeps = _drive(agent, lambda route, _now: _ok("served after failover"))

    assert result["final_response"] == "served after failover"
    assert [route for route, _ in calls] == [FALLBACK]
    assert sleeps == []  # moved at the cap, never parked on the full route
    assert agent._fallback_activated is True
    [failover] = agent._admission_failovers
    assert failover["from_route"] == f"{PRIMARY[0]}/{PRIMARY[1]}"
    assert failover["to_route"] == f"{FALLBACK[0]}/{FALLBACK[1]}"
    assert agent._admission_wait is None
    from tools.delegate_tool_child_run import _route_report
    report = _route_report(agent)
    assert report["admission_failovers"] == [failover]
    assert report["fallback_reason"] == "background_admission_wait"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


def _wait_with_clock(agent, fail_over, *, until_admitted_after=None):
    """Drive ``admit_background_attempt`` on a fake clock; each poll advances it by ``POLL_S``."""
    clock, asked = _Clock(), []
    holder = _saturate(agent)

    def sleep(agent_, wait, *a, **k):
        clock.now += wait
        if until_admitted_after is not None and clock.now - 1000.0 >= until_admitted_after:
            ba.release_background_attempt(holder, succeeded=True)

    def ask():
        asked.append(clock.now - 1000.0)
        return fail_over()

    agent._touch_activity = lambda desc: None
    with patch.object(ba, "time", SimpleNamespace(monotonic=clock.monotonic, time=ba.time.time)), \
            patch("agent.turn_recovery.interruptible_backoff_sleep", side_effect=sleep), \
            patch.object(ba, "_fresh_kanban_turn", return_value=False):
        out = ba.admit_background_attempt(agent, messages=[], conversation_history=[], api_call_count=1, fail_over=ask)
    return out, asked


def test_the_admission_wait_asks_to_fail_over_only_once_the_cap_has_passed():
    agent = _bg()
    switched = []

    def fail_over():
        agent.model = "gpt-6.2-astra"  # the walk bound a later entry
        switched.append(True)
        return True

    out, asked = _wait_with_clock(agent, fail_over)
    assert out is ba.FAILED_OVER
    assert asked == [ba.ADMISSION_WAIT_CAP_S]
    assert agent._admission_failovers == [{
        "from_route": "custom/gpt-6.2-sol", "to_route": "custom/gpt-6.2-astra", "waited_s": int(ba.ADMISSION_WAIT_CAP_S)}]
    assert getattr(agent, "_background_permit", None) is None  # the failed-over attempt holds no permit
    assert agent._admission_wait is None


def test_with_no_route_to_move_to_the_wait_continues_and_re_asks_every_cap():
    agent = _bg()
    out, asked = _wait_with_clock(agent, lambda: False, until_admitted_after=3 * ba.ADMISSION_WAIT_CAP_S + 1)
    assert out is None  # admitted once the holder finished
    assert asked == [ba.ADMISSION_WAIT_CAP_S, 2 * ba.ADMISSION_WAIT_CAP_S, 3 * ba.ADMISSION_WAIT_CAP_S]
    assert agent._admission_wait is None
    ba.release_background_attempt(agent, succeeded=True)


def test_a_throttled_fresh_kanban_run_is_requeued_without_a_call(monkeypatch):
    from hermes_cli.turn_exit import turn_exit_code
    from hermes_cli.kanban_db import KANBAN_RATE_LIMIT_EXIT_CODE
    from tests.agent.test_noninteractive_fallback_retry import _agent, _drive, _ok

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test")
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    monkeypatch.setattr(ba, "REQUEUE_AFTER_S", 0.0)
    agent = _agent("cli")
    _saturate(agent)
    result, calls, _sleeps = _drive(agent, lambda route, _now: _ok("never sent"))
    assert calls == []
    assert result["failure_reason"] == FailoverReason.rate_limit.value
    assert turn_exit_code(result, kanban_worker=True) == KANBAN_RATE_LIMIT_EXIT_CODE


def test_a_503_storm_on_an_attended_turn_cuts_background_admission():
    from tests.agent.test_noninteractive_fallback_retry import _agent, _drive, _primary_down_fallback_up, _unavailable

    agent = _agent("telegram")
    route, _account = ba._route_domains(agent)
    _hold(10, route)
    result, _calls, _sleeps = _drive(agent, _primary_down_fallback_up(_unavailable))
    assert result["final_response"] == "served by fallback"
    limit = _limit(route)
    assert limit is not None and limit <= 5


def test_a_background_turn_returns_its_permit_on_failure_and_success():
    from tests.agent.test_noninteractive_fallback_retry import _agent, _drive, _primary_down_fallback_up, _unavailable

    agent = _agent("subagent")
    with patch("agent.retry_utils.capacity_retry_wait", return_value=20.0):
        result, calls, _sleeps = _drive(agent, _primary_down_fallback_up(_unavailable))
    assert result["final_response"] == "served by fallback" and len(calls) > 1
    assert _no_permits_left()
    assert getattr(agent, "_background_permit", None) is None
