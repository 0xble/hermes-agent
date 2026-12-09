"""The Kanban launch check: a card launches only when 1 model on its chain has usage its level
may spend, else it parks ``scheduled`` until the earliest reset and wakes on a pool change, a
raised priority, or the reset."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_launch_check as klc

NOW = float(int(time.time()))
CPA = "http://127.0.0.1:8317/v1"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _claude(label, *, week, five=0.0, week_reset=NOW + 5 * 86400, five_reset=NOW + 3600, **extra):
    return {"provider": "claude", "label": label, "quota": {"signals": {
        "Anthropic-Ratelimit-Unified-7d-Utilization": str(week),
        "Anthropic-Ratelimit-Unified-7d-Reset": str(int(week_reset)),
        "Anthropic-Ratelimit-Unified-5h-Utilization": str(five),
        "Anthropic-Ratelimit-Unified-5h-Reset": str(int(five_reset)),
    }}, **extra}


def _config(**launch):
    return {
        "model": {"default": "claude-sonnet-5-5", "provider": "custom", "base_url": CPA},
        "kanban": {"launch_check": {"enabled": True, "cpa_url": "", **launch}},
    }


def _task(priority=0, **kw):
    fields = {"id": "t_x", "title": "card", "priority": priority, "mapping": None,
              "model_override": None, "provider_override": None, **kw}
    return SimpleNamespace(**fields)


def _get(conn, tid) -> kb.Task:
    task = kb.get_task(conn, tid)
    assert task is not None
    return task


@pytest.fixture
def cpa(monkeypatch):
    state = {"files": []}
    monkeypatch.setattr(klc, "read_cpa_files", lambda *_a, **_k: state["files"])
    return state


# ── levels and the reserve ──────────────────────────────────────────────────────────────────────

def test_levels_map_existing_priority_numbers():
    assert [klc.level_for(p) for p in (100, 80, 75, 50, 10, 0, -1, -50)] == [
        "P0", "P1", "P1", "P2", "P3", "P3", "P4", "P4"]


@pytest.mark.parametrize("priority,launch", [(100, True), (75, True), (50, False), (0, False)])
def test_only_p0_and_p1_spend_the_weekly_reserve(kanban_home, cpa, priority, launch):
    cpa["files"] = [_claude("a", week=0.8)]  # 20% left, under the 30% reserve
    verdict = klc.check(_task(priority), _config(), now=NOW)
    assert verdict.launch is launch
    if not launch:
        assert verdict.reset_at == pytest.approx(NOW + 5 * 86400)


def test_p2_launches_strictly_above_the_reserve(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.8), _claude("b", week=0.5)]
    assert klc.check(_task(50), _config(), now=NOW).launch is True


def test_final_day_shrinks_the_weekly_reserve(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.9, week_reset=NOW + 6 * 3600)]  # 10% left, 5% reserve
    assert klc.check(_task(0), _config(), now=NOW).launch is True


def test_five_hour_share_is_held_back_for_chats(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.1, five=0.75)]
    verdict = klc.check(_task(0), _config(), now=NOW)
    assert (verdict.launch, verdict.reset_at) == (False, pytest.approx(NOW + 3600))
    assert klc.check(_task(100), _config(), now=NOW).launch is True


def test_unavailable_credential_parks_until_next_retry(kanban_home, cpa):
    retry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 900))
    cpa["files"] = [_claude("a", week=0.1, unavailable=True, next_retry_after=retry)]
    verdict = klc.check(_task(100), _config(), now=NOW)
    assert (verdict.launch, verdict.reset_at) == (False, pytest.approx(NOW + 900))


def test_unreadable_proxy_state_never_blocks(kanban_home, monkeypatch):
    monkeypatch.setattr(klc, "read_cpa_files", lambda *_a, **_k: None)
    assert klc.check(_task(-50 + 51), _config(), now=NOW).launch is True


def test_p4_runs_only_on_expiring_usage_or_at_night(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.2)]
    assert klc.check(_task(-50), _config(), now=NOW).launch is False
    cpa["files"] = [_claude("a", week=0.2, week_reset=NOW + 4 * 3600)]
    assert klc.check(_task(-50), _config(), now=NOW).launch is True
    cpa["files"] = [_claude("a", week=0.2)]
    night = {"enabled": True, "night_start": "00:00", "night_end": "23:59", "timezone": "UTC"}
    assert klc.check(_task(-50), _config(shifts=night), now=NOW).launch is True


# ── other providers: the 429 reset; overload is a pause, not quota ─────────────────────────────

def test_other_provider_parks_until_its_429_reset(kanban_home, cpa):
    from agent.shared_primary_cooldown import arm_cooldown
    config = _config()
    config["model"] = {"default": "glm-5", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    arm_cooldown(("custom", "http://127.0.0.1:9/v1", "glm-5"), reason="rate_limit",
                 reset_at=NOW + 1800)
    verdict = klc.check(_task(100), config, now=NOW)
    assert (verdict.launch, verdict.reset_at) == (False, pytest.approx(NOW + 1800))
    assert verdict.overload_only is False


def test_overload_pauses_only_that_model_and_is_not_quota(kanban_home, cpa):
    from agent.error_classifier import FailoverReason
    from agent.shared_primary_cooldown import arm_cooldown
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = [{"provider": "custom", "model": "glm-5",
                                     "base_url": "http://127.0.0.1:9/v1"}]
    arm_cooldown(("custom", "http://127.0.0.1:9/v1", "gpt-6.2-sol"),
                 reason=FailoverReason.overloaded, reset_at=NOW + 120)
    verdict = klc.check(_task(0), config, now=NOW)
    assert verdict.launch is True and verdict.routes[0]["usable"] is False
    assert verdict.routes[1]["usable"] is True
    config["fallback_providers"] = []
    alone = klc.check(_task(0), config, now=NOW)
    assert (alone.launch, alone.overload_only) == (False, True)


# ── pins ────────────────────────────────────────────────────────────────────────────────────────

def _pinned_config():
    config = _config()
    config["model"] = {"default": "glm-5", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["model_aliases"] = {"mm": {"model": "minimax-m4", "provider": "custom",
                                      "base_url": "http://127.0.0.1:7/v1"}}
    return config


def test_walled_pin_waits_for_a_short_reset(kanban_home, cpa):
    from agent.shared_primary_cooldown import arm_cooldown
    arm_cooldown(("custom", "http://127.0.0.1:7/v1", "minimax-m4"), reason="rate_limit",
                 reset_at=NOW + 300)
    verdict = klc.check(_task(0, model_override="@mm"), _pinned_config(), now=NOW)
    assert (verdict.launch, verdict.release_pin) == (False, False)
    assert verdict.reset_at == pytest.approx(NOW + 300)


def test_long_walled_pin_falls_back_to_the_mapping_chain(kanban_home, cpa):
    from agent.shared_primary_cooldown import arm_cooldown
    arm_cooldown(("custom", "http://127.0.0.1:7/v1", "minimax-m4"), reason="rate_limit",
                 reset_at=NOW + 4 * 3600)
    verdict = klc.check(_task(0, model_override="@mm"), _pinned_config(), now=NOW)
    assert (verdict.launch, verdict.release_pin) == (True, True)


def test_pin_records_reason_and_clears_on_completion(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="pinned", assignee="a")
        assert kb.set_model_override(conn, tid, "minimax-m4", reason="needs long context\nignored")
        event = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND "
                             "kind='model_override_set'", (tid,)).fetchone()
        assert json.loads(event["payload"])["reason"] == "needs long context"
        assert kb.complete_task(conn, tid, summary="done", force=True)
        task = kb.get_task(conn, tid)
        assert task is not None
        assert (task.model_override, task.provider_override) == (None, None)


# ── park and wake ───────────────────────────────────────────────────────────────────────────────

def _walled(monkeypatch, *, reset=NOW + 7200, launch=False):
    verdict = klc.Verdict(launch, "P3", reset_at=reset, reason="claude: walled")
    monkeypatch.setattr(klc, "check", lambda *_a, **_k: verdict)
    monkeypatch.setattr(kbd, "_assignee_config", lambda _a: _config())
    return verdict


def test_dispatch_parks_instead_of_launching(kanban_home, monkeypatch):
    _walled(monkeypatch)
    spawned = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="walled", assignee="default")
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a))
        task = kb.get_task(conn, tid)
        assert task is not None
        assert spawned == [] and (task.status, task.scheduled_until) == ("scheduled", int(NOW + 7200) + 1)
        assert result.launch_parked == [(tid, int(NOW) + 7201)]
        event = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='scheduled'",
                             (tid,)).fetchone()
        assert json.loads(event["payload"])["reason"] == klc.PARK_REASON


def test_parked_card_wakes_when_its_pool_comes_back(kanban_home, monkeypatch):
    verdict = _walled(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="walled", assignee="default")
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
        assert klc.recheck_parks(conn, _config(), now=NOW, force=True) == []
        verdict.launch = True  # account added / usage reset / cooldown cleared
        assert klc.recheck_parks(conn, _config(), now=NOW, force=True) == [tid]
        kb.recompute_ready(conn)
        assert _get(conn, tid).status == "ready"


def test_raising_priority_clears_the_park(kanban_home, monkeypatch):
    _walled(monkeypatch)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="walled", assignee="default")
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
        assert kb.edit_task(conn, tid, priority=100)
        assert (_get(conn, tid).scheduled_until or 0) <= int(time.time())
        kb.recompute_ready(conn)
        assert _get(conn, tid).status == "ready"


def test_blocker_inherits_the_waiting_cards_priority(kanban_home):
    with kbc.connect() as conn:
        blocker = kb.create_task(conn, title="blocker", assignee="a", priority=0)
        waiting = kb.create_task(conn, title="waiting", assignee="a", priority=100,
                                 parents=[blocker])
        assert _get(conn, waiting).status == "todo"
        assert klc.effective_priority(conn, blocker, 0) == 100


def test_urgent_card_with_every_pool_empty_messages_once(kanban_home, monkeypatch):
    calls = []
    monkeypatch.setattr(klc.subprocess, "run",
                        lambda argv, **_k: calls.append(argv) or SimpleNamespace(returncode=0))
    cfg = klc.settings(_config(notify_command="notify push"))
    verdict = klc.Verdict(False, "P0", reset_at=NOW + 7200, reason="walled")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="incident", assignee="a", priority=100)
        task = kb.get_task(conn, tid)
        assert klc.notify_pool_empty(conn, task, verdict, cfg, int(NOW + 7201)) is True
        assert klc.notify_pool_empty(conn, task, verdict, cfg, int(NOW + 7201)) is False
        assert len(calls) == 1 and "earliest reset" in calls[0][calls[0].index("--message") + 1]
        p3 = klc.Verdict(False, "P3", reset_at=NOW + 7200, reason="walled")
        assert klc.notify_pool_empty(conn, task, p3, cfg, int(NOW + 9000)) is False


# ── request class ───────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("level,expected", [("P0", "interactive"), ("P1", "interactive"),
                                            ("P2", "background"), ("P4", "background")])
def test_reserve_levels_send_interactive_class(level, expected):
    from agent.proxy_request_class import turn_request_class
    agent = SimpleNamespace(_turn_provenance="kanban", _kanban_card_level=level,
                            _turn_user_intervened=False, _pending_steer=None)
    assert turn_request_class(agent) == expected


def test_dispatch_runs_a_blocker_at_its_waiting_cards_priority(kanban_home):
    with kbc.connect() as conn:
        older = kb.create_task(conn, title="older p2", assignee="default", priority=50)
        blocker = kb.create_task(conn, title="blocker", assignee="default", priority=0)
        kb.create_task(conn, title="waiting", assignee="default", priority=100, parents=[blocker])
        assert [row["id"] for row in kbd._lane_rows(conn, "ready")] == [blocker, older]
