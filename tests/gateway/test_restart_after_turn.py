"""Unit tests for in-band restart after-turn deferral helpers (#77184)."""

import asyncio
import time
from types import SimpleNamespace
import pytest
from gateway.restart import (
    DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT,
    parse_restart_after_turn_timeout,
    resolve_restart_exit_wait_budget,
    resolve_systemd_timeout_stop_sec,
)
import math
from gateway.run import GatewayRunner


def test_parse_restart_after_turn_timeout_defaults_and_clamps():
    assert parse_restart_after_turn_timeout("") == DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT
    assert parse_restart_after_turn_timeout(None) == DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT
    assert parse_restart_after_turn_timeout("bogus") == DEFAULT_GATEWAY_RESTART_AFTER_TURN_TIMEOUT
    assert parse_restart_after_turn_timeout(0) == 0.0
    assert parse_restart_after_turn_timeout("-5") == 0.0
    assert parse_restart_after_turn_timeout("120") == 120.0




def test_resolve_restart_exit_wait_budget_covers_both_phases():
    stop = resolve_systemd_timeout_stop_sec(0, 0)
    assert resolve_restart_exit_wait_budget(0, 0, cron_drain_timeout=0, headroom=15) == stop + 15
    stop = resolve_systemd_timeout_stop_sec(180, 0)
    assert resolve_restart_exit_wait_budget(180, 21600, cron_drain_timeout=0, headroom=15) == stop + 21600 + 15
    assert resolve_restart_exit_wait_budget(180, 60, delegation_timeout=21600, cron_drain_timeout=0, headroom=15) == stop + 21600 + 15
    assert resolve_restart_exit_wait_budget(180, 21600, delegation_timeout=0, cron_drain_timeout=0, headroom=15) == stop + 21600 + 15
    assert resolve_restart_exit_wait_budget("bad", "bad", cron_drain_timeout=0, headroom="x") == resolve_systemd_timeout_stop_sec(0, 0)


def test_infinite_restart_budgets_remain_observable():
    import math
    from hermes_cli.update_cmd_drain_report import format_drain_report

    for kwargs in ({"drain_timeout": math.inf}, {"cron_drain_timeout": math.inf},
                   {"after_turn_timeout": math.inf}, {"delegation_timeout": math.inf}):
        options = dict(drain_timeout=0, after_turn_timeout=0, cron_drain_timeout=0)
        options.update(kwargs)
        budget = resolve_restart_exit_wait_budget(**options)
        assert math.isinf(budget)
        assert "infs left" in format_drain_report([], remaining_s=budget)
def test_restart_exit_wait_budget_outlasts_deferral_plus_stop_envelope():
    for chat, after_turn, cron in ((0, 0, 0), (0, 1800, 30), (2, 3, 80), (80, 3, 2), (180, 21600, 0)):
        # The observer must never give up before the supervisor's own stop deadline would.
        assert resolve_restart_exit_wait_budget(chat, after_turn, cron) > after_turn + resolve_systemd_timeout_stop_sec(chat, cron)
    # A non-finite drain waits indefinitely instead of crashing the integer envelope.
    assert resolve_restart_exit_wait_budget(float("inf"), 0, 0) == math.inf
    assert resolve_restart_exit_wait_budget(0, 0, float("inf")) == math.inf


def test_cli_restart_wait_covers_configured_cron_drain(tmp_path, monkeypatch):
    import hermes_cli.gateway as gateway_cli

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for key in ("HERMES_RESTART_DRAIN_TIMEOUT", "HERMES_RESTART_AFTER_TURN_TIMEOUT", "HERMES_CRON_DRAIN_TIMEOUT"):
        monkeypatch.delenv(key, raising=False)
    config = tmp_path / "config.yaml"
    config.write_text("agent:\n  restart_drain_timeout: 2\n  restart_after_turn_timeout: 3\n  cron_drain_timeout: 80\n")
    with_cron = gateway_cli._get_restart_exit_wait_budget()
    config.write_text("agent:\n  restart_drain_timeout: 2\n  restart_after_turn_timeout: 3\n  cron_drain_timeout: 0\n")
    # The configured cron drain reaches the CLI wait, which outlasts the stop it can take.
    assert with_cron > 3 + resolve_systemd_timeout_stop_sec(2, 80)
    assert with_cron > gateway_cli._get_restart_exit_wait_budget()


def test_load_restart_after_turn_timeout_preserves_zero(tmp_path, monkeypatch):
    """Config/env ``0`` must disable after-turn wait, not fall back to default."""
    import gateway.run as gateway_run

    monkeypatch.delenv("HERMES_RESTART_AFTER_TURN_TIMEOUT", raising=False)
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    (tmp_path / "config.yaml").write_text(
        "agent:\n  restart_after_turn_timeout: 0\n",
        encoding="utf-8",
    )
    assert GatewayRunner._load_restart_after_turn_timeout() == 0.0

    monkeypatch.setenv("HERMES_RESTART_AFTER_TURN_TIMEOUT", "0")
    assert GatewayRunner._load_restart_after_turn_timeout() == 0.0


async def _clear_live_delegation(live, delay):
    await asyncio.sleep(delay)
    live.clear()


def test_restart_wait_includes_live_delegation_past_chat_cap(monkeypatch):
    async def scenario():
        import agent.subagents.background as async_delegation
        from tests.gateway.restart_test_helpers import make_restart_runner

        runner, _ = make_restart_runner()
        runner._restart_after_turn_timeout = 0.03
        runner._restart_delegation_timeout = 0.3
        live = [{"delegation_id": "deleg_x", "status": "running", "dispatched_at": time.time()}]
        monkeypatch.setattr(async_delegation, "active_count", lambda: len(live))
        monkeypatch.setattr(async_delegation, "active_records", lambda: list(live), raising=False)
        clear_task = asyncio.create_task(_clear_live_delegation(live, 0.1))
        assert any(unit["kind"] == "delegation" for unit in runner._describe_active_work())
        started = time.monotonic()
        try:
            assert await runner._await_active_work_before_restart() is True
        finally:
            await clear_task
        assert time.monotonic() - started >= 0.08
        assert not live

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "turn_timeout,delegation_timeout,turn_finishes_at,delegation_finishes_at,expected_wait",
    [
        (0.03, 0.3, None, 0.1, 0.1),
        (0.3, 0.03, 0.1, None, 0.1),
        (0, 0.3, None, 0.1, 0.1),
        (0, 0.3, None, None, 0.3),
    ],
)
def test_restart_wait_honors_independent_budgets(
    monkeypatch, caplog, turn_timeout, delegation_timeout,
    turn_finishes_at, delegation_finishes_at, expected_wait,
):
    """A stuck kind cannot borrow the other kind's budget, even with a zero cap."""
    import gateway.run_shutdown as shutdown
    import agent.subagents.background as async_delegation
    from tests.gateway.restart_test_helpers import make_restart_runner

    async def scenario():
        runner, _ = make_restart_runner()
        runner._restart_after_turn_timeout = turn_timeout
        runner._restart_delegation_timeout = delegation_timeout
        runner._running_agents["stuck-chat"] = object()
        live = [{"delegation_id": "deleg_x", "status": "running"}]
        monkeypatch.setattr(async_delegation, "active_count", lambda: len(live))
        monkeypatch.setattr(async_delegation, "active_records", lambda: list(live))
        clock = SimpleNamespace(now=0.0)

        async def tick(delay):
            clock.now += delay
            if turn_finishes_at is not None and clock.now >= turn_finishes_at:
                runner._running_agents.clear()
            if delegation_finishes_at is not None and clock.now >= delegation_finishes_at:
                live.clear()

        monkeypatch.setattr(shutdown, "asyncio", SimpleNamespace(
            get_running_loop=lambda: SimpleNamespace(time=lambda: clock.now), sleep=tick,
        ))
        assert await runner._await_active_work_before_restart() is False
        assert clock.now == pytest.approx(expected_wait)
        assert runner._active_work_count() > 0
        # Each expired, nonzero kind is reported once, never once per poll.
        expected_expired = [
            kind for kind, timeout, finishes_at in (
                ("turn", turn_timeout, turn_finishes_at),
                ("delegation", delegation_timeout, delegation_finishes_at),
            ) if timeout > 0 and (finishes_at is None or finishes_at > timeout)
        ]
        for kind in expected_expired:
            assert sum(f"Restart {kind} wait timed out" in text for text in caplog.messages) == 1

    asyncio.run(scenario())


def test_restart_wait_status_reports_only_remaining_budgets(monkeypatch, caplog):
    import gateway.run_shutdown as shutdown
    import agent.subagents.background as async_delegation
    from tests.gateway.restart_test_helpers import make_restart_runner

    async def scenario():
        runner, _ = make_restart_runner()
        runner._restart_after_turn_timeout = 5
        runner._restart_delegation_timeout = 25
        runner._running_agents["stuck-chat"] = object()
        monkeypatch.setattr(async_delegation, "active_count", lambda: 1)
        monkeypatch.setattr(async_delegation, "active_records", list)
        clock = SimpleNamespace(now=0.0)

        async def tick(_delay):
            clock.now += 10

        monkeypatch.setattr(shutdown, "asyncio", SimpleNamespace(
            get_running_loop=lambda: SimpleNamespace(time=lambda: clock.now), sleep=tick,
        ))
        caplog.set_level("INFO", logger="gateway.run")
        assert await runner._await_active_work_before_restart() is False
        statuses = [text for text in caplog.messages if text.startswith("Restart deferred:")]
        assert len(statuses) == 3
        assert "turns 5s left, delegations 25s left" in statuses[0]
        assert "delegations 15s left" in statuses[1] and "turns" not in statuses[1]
        assert "delegations 5s left" in statuses[2] and "turns" not in statuses[2]
        for kind in ("turn", "delegation"):
            assert sum(f"Restart {kind} wait timed out" in text for text in caplog.messages) == 1

    asyncio.run(scenario())


def test_restart_delegation_timeout_zero_does_not_wait(monkeypatch):
    async def scenario():
        import agent.subagents.background as async_delegation
        from tests.gateway.restart_test_helpers import make_restart_runner

        runner, _ = make_restart_runner()
        runner._restart_after_turn_timeout = 0.3
        runner._restart_delegation_timeout = 0
        live = [{"delegation_id": "deleg_x", "status": "running", "dispatched_at": time.time()}]
        monkeypatch.setattr(async_delegation, "active_count", lambda: len(live))
        monkeypatch.setattr(async_delegation, "active_records", lambda: list(live), raising=False)
        started = time.monotonic()
        assert await runner._await_active_work_before_restart() is False
        assert time.monotonic() - started < 0.08
        assert live

    asyncio.run(scenario())
