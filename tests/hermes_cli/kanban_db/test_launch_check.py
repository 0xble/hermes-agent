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


def _claude(label, *, week, five=0.0, week_reset=NOW + 5 * 86400, five_reset=NOW + 3600,
            observed=NOW - 60, **extra):
    return {"provider": "claude", "label": label, "quota": {"observed_at": observed, "signals": {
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
    assert [klc.level_for(p) for p in (200, 160, 150, 100, 50, 10, 0, -1, -50)] == [
        "P0", "P1", "P1", "P2", "P2", "P3", "P3", "P4", "P4"]


@pytest.mark.parametrize("priority", [200, 150, 50, 0, -50])
def test_no_priority_spends_the_weekly_reserve(kanban_home, cpa, priority):
    cpa["files"] = [_claude("a", week=0.8)]  # 20% left, under the 30% reserve
    verdict = klc.check(_task(priority), _config(), now=NOW)
    assert verdict.launch is False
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
    assert klc.check(_task(200), _config(), now=NOW).launch is False


def test_night_keeps_every_floor(kanban_home, cpa):
    night = {"enabled": True, "night_start": "00:00", "night_end": "23:59", "timezone": "UTC"}
    cpa["files"] = [_claude("a", week=0.1, five=0.75)]
    for priority in (200, 150, 50, 0, -50):
        assert klc.check(_task(priority), _config(shifts=night), now=NOW).launch is False


STUDIO = {"reserve_percent": 35, "final_reserve_percent": 10, "five_hour_reserve_percent": 30}


@pytest.mark.parametrize("priority", [200, 150, 50, 0])
@pytest.mark.parametrize("week,five,week_reset,launch", [
    (0.65, 0.0, NOW + 5 * 86400, True),    # exactly 35% weekly left
    (0.66, 0.0, NOW + 5 * 86400, False),   # 34%
    (0.90, 0.0, NOW + 12 * 3600, True),    # final 24 h: exactly 10% left
    (0.91, 0.0, NOW + 12 * 3600, False),   # final 24 h: 9%
    (0.10, 0.70, NOW + 5 * 86400, True),   # exactly 30% of 5 h left
    (0.10, 0.71, NOW + 5 * 86400, False),  # 29%
    (0.65004, 0.0, NOW + 5 * 86400, False),  # 34.996% weekly left: just under
    (0.90004, 0.0, NOW + 12 * 3600, False),  # final 24 h: 9.996%
    (0.10, 0.70004, NOW + 5 * 86400, False),  # 29.996% of 5 h
])
def test_studio_floor_boundaries_for_every_priority(kanban_home, cpa, priority, week, five, week_reset, launch):
    cpa["files"] = [_claude("a", week=week, five=five, week_reset=week_reset)]
    assert klc.check(_task(priority), _config(**STUDIO), now=NOW).launch is launch


@pytest.mark.parametrize("files", [
    [_claude("a", week=0.1, observed=None)],                     # no observation time
    [_claude("a", week=0.1, observed=NOW - 7 * 3600)],           # stale
    [_claude("a", week=0.1, week_reset=NOW - 60)],               # weekly window already reset
    [{"provider": "claude", "label": "a", "quota": {"observed_at": NOW, "signals": {}}}],  # no signals
    [],                                                           # no credentials listed
])
def test_missing_or_stale_claude_data_keeps_cards_off(kanban_home, cpa, files):
    cpa["files"] = files
    for priority in (200, 0):
        assert klc.check(_task(priority), _config(**STUDIO), now=NOW).launch is False


def test_one_stale_credential_leaves_a_fresh_one_usable(kanban_home, cpa):
    cpa["files"] = [_claude("old", week=0.1, observed=NOW - 7 * 3600), _claude("new", week=0.2)]
    assert klc.check(_task(0), _config(**STUDIO), now=NOW).launch is True
    verdict = klc.judge_pool(cpa["files"], "claude", "claude-sonnet-5-5", "P3", klc.settings(_config(**STUDIO)), NOW)
    assert "new" in verdict.detail


def _codex(label, *, week, five=0.0, week_reset=NOW + 5 * 86400, five_reset=NOW + 3600):
    return {"provider": "codex", "label": label, "quota": {"signals": {
        "X-Codex-Primary-Used-Percent": str(week * 100),
        "X-Codex-Primary-Window-Minutes": str(7 * 24 * 60),
        "X-Codex-Primary-Reset-At": str(int(week_reset)),
        "X-Codex-Secondary-Used-Percent": str(five * 100),
        "X-Codex-Secondary-Window-Minutes": "300",
        "X-Codex-Secondary-Reset-At": str(int(five_reset)),
    }}}


LIVE_RESERVE = {"reserve_percent": 35, "final_reserve_percent": 10}


def test_codex_has_no_reserve(kanban_home, cpa):
    config = _config(**LIVE_RESERVE)
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": CPA}
    cpa["files"] = [_codex("c", week=0.8, five=0.9)]  # 20% weekly and 10% 5-hour left
    assert klc.check(_task(0), config, now=NOW).launch is True
    cpa["files"] = [_codex("c", week=1.0)]
    assert klc.check(_task(0), config, now=NOW).launch is False


@pytest.mark.parametrize("left,launch", [(0.34, False), (0.36, True)])
def test_claude_p3_launches_only_above_the_reserve(kanban_home, cpa, left, launch):
    cpa["files"] = [_claude("a", week=1.0 - left)]
    assert klc.check(_task(0), _config(**LIVE_RESERVE), now=NOW).launch is launch


def test_claude_p1_keeps_the_reserve(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.66)]
    assert klc.check(_task(150), _config(**LIVE_RESERVE), now=NOW).launch is False


def test_claude_final_reserve_holds_p3_near_reset(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.91, week_reset=NOW + 12 * 3600)]  # 9% left, 10% reserve
    assert klc.check(_task(0), _config(**LIVE_RESERVE), now=NOW).launch is False


def test_unavailable_credential_parks_until_next_retry(kanban_home, cpa):
    retry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 900))
    cpa["files"] = [_claude("a", week=0.1, unavailable=True, next_retry_after=retry)]
    verdict = klc.check(_task(200), _config(), now=NOW)
    assert (verdict.launch, verdict.reset_at) == (False, pytest.approx(NOW + 900))


def test_unreadable_proxy_state_keeps_cards_off_claude_only(kanban_home, monkeypatch):
    monkeypatch.setattr(klc, "read_cpa_files", lambda *_a, **_k: None)
    assert klc.check(_task(200), _config(), now=NOW).launch is False
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": CPA}
    assert klc.check(_task(1), config, now=NOW).launch is True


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
    verdict = klc.check(_task(200), config, now=NOW)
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

def _scope(config):
    import contextlib

    @contextlib.contextmanager
    def scope(_assignee):
        yield config
    return scope


def _walled(monkeypatch, *, reset=NOW + 7200, launch=False):
    verdict = klc.Verdict(launch, "P3", reset_at=reset, reason="claude: walled")
    monkeypatch.setattr(klc, "check", lambda *_a, **_k: verdict)
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(_config()))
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
        assert kb.edit_task(conn, tid, priority=200)
        assert (_get(conn, tid).scheduled_until or 0) <= int(time.time())
        kb.recompute_ready(conn)
        assert _get(conn, tid).status == "ready"


@pytest.mark.parametrize("check_on", [True, False])
def test_raising_priority_wakes_a_rate_limit_park_only_with_the_check_on(kanban_home, monkeypatch, check_on):
    monkeypatch.setattr(kb, "_launch_check_on", lambda: check_on)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="cooling", assignee="default")
        deadline = int(time.time()) + 3600
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='scheduled', scheduled_until=? WHERE id=?", (deadline, tid))
            kb._append_event(conn, tid, "scheduled", {"reason": "rate_limited", "until": deadline})
        assert kb.edit_task(conn, tid, priority=200)
        woke = (_get(conn, tid).scheduled_until or 0) <= int(time.time())
        assert woke is check_on  # with the check off, only the cooldown keeps it out of the wall


def test_recheck_survives_a_bad_card_and_stamps_its_throttle(kanban_home, monkeypatch):
    import contextlib
    verdict = _walled(monkeypatch)
    with kbc.connect() as conn:
        bad = kb.create_task(conn, title="bad", assignee="default")
        good = kb.create_task(conn, title="good", assignee="default")
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
        verdict.launch = True
        klc._LAST_RECHECK.clear()
        failed = []

        @contextlib.contextmanager
        def first_fails(_assignee, cfg=_config()):
            if not failed:
                failed.append(1)
                raise ValueError("no such profile")
            yield cfg

        woken = klc.recheck_parks(conn, _config(), now=NOW, scope=first_fails)
        assert len(woken) == 1 and woken[0] in {bad, good}  # the other card still woke
        assert klc.recheck_parks(conn, _config(), now=NOW + 1, scope=first_fails) == []  # throttle stamped


def test_blocker_inherits_the_waiting_cards_priority(kanban_home):
    with kbc.connect() as conn:
        blocker = kb.create_task(conn, title="blocker", assignee="a", priority=0)
        waiting = kb.create_task(conn, title="waiting", assignee="a", priority=200,
                                 parents=[blocker])
        assert _get(conn, waiting).status == "todo"
        assert klc.effective_priority(conn, blocker, 0) == 200


def test_urgent_card_with_every_pool_empty_messages_once_per_wall(kanban_home, monkeypatch):
    calls, code = [], {"rc": 1}
    monkeypatch.setattr(klc.subprocess, "run",
                        lambda argv, **_k: calls.append(argv) or SimpleNamespace(returncode=code["rc"]))
    cfg = klc.settings(_config(notify_command="notify push"))
    routes = [{"model": "claude-opus-5-5", "usable": False}]
    verdict = klc.Verdict(False, "P0", reset_at=NOW + 7200, reason="walled", routes=routes)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="incident", assignee="a", priority=200)
        task = kb.get_task(conn, tid)
        # A failed send is not recorded, so the next park tries again.
        assert klc.notify_pool_empty(conn, task, verdict, cfg, int(NOW + 7201)) is False
        code["rc"] = 0
        assert klc.notify_pool_empty(conn, task, verdict, cfg, int(NOW + 7201)) is True
        assert "earliest reset" in calls[-1][calls[-1].index("--message") + 1]
        # The same wall re-parked an hour later (unknown reset) does not message again.
        unknown = klc.Verdict(False, "P0", reset_at=None, reason="walled", routes=routes)
        assert klc.notify_pool_empty(conn, task, unknown, cfg, int(NOW + 10800)) is False
        assert len(calls) == 2
        p3 = klc.Verdict(False, "P3", reset_at=NOW + 7200, reason="walled", routes=routes)
        assert klc.notify_pool_empty(conn, task, p3, cfg, int(NOW + 9000)) is False


def test_unknown_reset_says_so(kanban_home, monkeypatch):
    calls = []
    monkeypatch.setattr(klc.subprocess, "run",
                        lambda argv, **_k: calls.append(argv) or SimpleNamespace(returncode=0))
    cfg = klc.settings(_config(notify_command="notify push"))
    verdict = klc.Verdict(False, "P1", reset_at=None, reason="walled", routes=[{"model": "m"}])
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="waiting", assignee="a", priority=150)
        assert klc.notify_pool_empty(conn, kb.get_task(conn, tid), verdict, cfg, int(NOW + 3600))
    message = calls[0][calls[0].index("--message") + 1]
    assert "No reset time is known" in message and "earliest reset" not in message


def test_launch_check_wake_keeps_failure_history(kanban_home, monkeypatch):
    _walled(monkeypatch, reset=NOW - 10)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="walled", assignee="default")
        conn.execute("UPDATE tasks SET consecutive_failures = 2, last_failure_error = 'boom' "
                     "WHERE id = ?", (tid,))
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
        conn.execute("UPDATE tasks SET scheduled_until = ? WHERE id = ?", (int(NOW) - 1, tid))
        kb.recompute_ready(conn)
        task = _get(conn, tid)
        assert task.status == "ready" and task.consecutive_failures == 2


def test_check_error_launches_the_card(kanban_home, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("check broke")
    monkeypatch.setattr(klc, "check", boom)
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(_config()))
    spawned = []
    with kbc.connect() as conn:
        kb.create_task(conn, title="card", assignee="default")
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a))
    assert len(spawned) == 1


def test_walled_pin_released_at_dispatch_then_launches(kanban_home, monkeypatch):
    verdict = klc.Verdict(True, "P3", reason="pinned walled", release_pin=True)
    monkeypatch.setattr(klc, "check", lambda *_a, **_k: verdict)
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(_config()))
    spawned = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="pinned", assignee="default")
        kb.set_model_override(conn, tid, "minimax-m4", reason="long context")
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a))
        assert _get(conn, tid).model_override is None
        assert conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='pin_released'",
                            (tid,)).fetchone()
    assert len(spawned) == 1


def test_backoff_rate_limit_park_is_left_to_its_deadline(kanban_home, monkeypatch):
    monkeypatch.setattr(klc, "check", lambda *_a, **_k: klc.Verdict(True, "P3", reason="ok"))
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="backoff", assignee="default")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='scheduled', scheduled_until=? WHERE id=?",
                         (int(NOW) + 600, tid))
            kb._append_event(conn, tid, "scheduled", {"reason": "rate_limited", "source": "backoff",
                                                      "retry_status": "ready"})
        assert klc.recheck_parks(conn, _config(), now=NOW, force=True) == []


def test_recheck_throttle_is_per_board(kanban_home, monkeypatch, tmp_path):
    import sqlite3
    monkeypatch.setattr(klc, "_LAST_RECHECK", {})
    monkeypatch.setattr(klc, "parked_cards", lambda _c: [])
    a, b = sqlite3.connect(tmp_path / "a.db"), sqlite3.connect(tmp_path / "b.db")
    klc.recheck_parks(a, _config(), now=NOW)
    assert set(klc._LAST_RECHECK) == {klc._db_key(a)}
    klc.recheck_parks(b, _config(), now=NOW + 1)
    assert set(klc._LAST_RECHECK) == {klc._db_key(a), klc._db_key(b)}


def test_failed_proxy_read_is_cached_briefly(monkeypatch):
    calls = []
    monkeypatch.setattr(klc, "_CPA_CACHE", {"at": 0.0, "files": None, "url": "", "failed_at": 0.0})
    monkeypatch.setattr(klc, "_fetch_cpa_files", lambda *_a: calls.append(1) or None)
    cfg = {"cpa_url": "http://127.0.0.1:9"}
    assert klc.read_cpa_files(cfg, now=NOW) is None
    assert klc.read_cpa_files(cfg, now=NOW + 5) is None
    assert len(calls) == 1
    assert klc.read_cpa_files(cfg, now=NOW + klc._CPA_FAIL_TTL + 1) is None
    assert len(calls) == 2


# ── request class ───────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("level,expected", [("P0", "background"), ("P1", "background"),
                                            ("P2", "background"), ("P4", "background")])
def test_every_card_level_sends_background_class(level, expected):
    from agent.proxy_request_class import turn_request_class
    agent = SimpleNamespace(_turn_provenance="kanban", _kanban_card_level=level,
                            _turn_user_intervened=False, _pending_steer=None)
    assert turn_request_class(agent) == expected


def test_dispatch_runs_a_blocker_at_its_waiting_cards_priority(kanban_home):
    with kbc.connect() as conn:
        older = kb.create_task(conn, title="older p2", assignee="default", priority=50)
        blocker = kb.create_task(conn, title="blocker", assignee="default", priority=0)
        kb.create_task(conn, title="waiting", assignee="default", priority=200, parents=[blocker])
        assert [row["id"] for row in kbd._lane_rows(conn, "ready")] == [blocker, older]


@pytest.mark.parametrize("priority", [200, 0])
@pytest.mark.parametrize("week,week_reset,launch", [
    (0.65, NOW + 5 * 86400, True), (0.66, NOW + 5 * 86400, False),
    (0.90, NOW + 12 * 3600, True), (0.91, NOW + 12 * 3600, False),
])
def test_shipped_defaults_are_the_studio_floors(kanban_home, cpa, priority, week, week_reset, launch):
    """No override: the defaults themselves hold 35% weekly and 10% in the final 24 hours."""
    assert (klc.DEFAULTS["reserve_percent"], klc.DEFAULTS["final_reserve_percent"],
            klc.DEFAULTS["five_hour_reserve_percent"]) == (35, 10, 30)
    cpa["files"] = [_claude("a", week=week, week_reset=week_reset)]
    assert klc.check(_task(priority), _config(), now=NOW).launch is launch


def _signals(cred):
    return cred["quota"]["signals"]


def _malformed():
    cases = []
    for key, value in (("Anthropic-Ratelimit-Unified-7d-Utilization", "nan"),
                       ("Anthropic-Ratelimit-Unified-7d-Utilization", "-0.5"),
                       ("Anthropic-Ratelimit-Unified-7d-Utilization", "1.5"),
                       ("Anthropic-Ratelimit-Unified-5h-Utilization", "NaN"),
                       ("Anthropic-Ratelimit-Unified-5h-Utilization", "-3"),
                       ("Anthropic-Ratelimit-Unified-7d-Reset", "inf"),
                       ("Anthropic-Ratelimit-Unified-5h-Reset", "garbage"),
                       ("Anthropic-Ratelimit-Unified-5h-Reset", str(int(NOW - 60))),
                       ("Anthropic-Ratelimit-Unified-7d-Reset", "1e30"),
                       ("Anthropic-Ratelimit-Unified-5h-Reset", "1e30")):
        cred = _claude("bad", week=0.1)
        _signals(cred)[key] = value
        cases.append(cred)
    for missing in ("Anthropic-Ratelimit-Unified-5h-Utilization", "Anthropic-Ratelimit-Unified-5h-Reset",
                    "Anthropic-Ratelimit-Unified-7d-Utilization"):
        cred = _claude("bad", week=0.1)
        del _signals(cred)[missing]
        cases.append(cred)
    cases.append(_claude("bad", week=0.1, observed=NOW + 3600))  # observed in the future
    cases.append(_claude("bad", week=0.1, observed=float("nan")))
    return cases


@pytest.mark.parametrize("bad", _malformed())
def test_malformed_claude_reading_excludes_only_that_credential(kanban_home, cpa, bad):
    cpa["files"] = [bad]
    for priority in (200, 0):
        assert klc.check(_task(priority), _config(), now=NOW).launch is False
    cpa["files"] = [bad, _claude("good", week=0.2)]
    verdict = klc.judge_pool(cpa["files"], "claude", "claude-sonnet-5-5", "P3", klc.settings(_config()), NOW)
    assert verdict.usable and "good" in verdict.detail

@pytest.mark.parametrize("rows", [[None], ["text"], [7], [[]]])
def test_non_mapping_credential_rows_deny_claude_without_raising(kanban_home, cpa, rows):
    cpa["files"] = rows
    assert klc.check(_task(200), _config(), now=NOW).launch is False
    cpa["files"] = [*rows, _claude("good", week=0.2)]
    assert klc.check(_task(200), _config(), now=NOW).launch is True


@pytest.mark.parametrize("key", ["Anthropic-Ratelimit-Unified-7d-Reset", "Anthropic-Ratelimit-Unified-5h-Utilization"])
def test_oversized_integer_reading_excludes_only_that_credential(kanban_home, cpa, key):
    bad = _claude("bad", week=0.1)
    _signals(bad)[key] = 10 ** 400  # float() overflows: never a fail-open exception
    cpa["files"] = [bad]
    assert klc.check(_task(200), _config(), now=NOW).launch is False
    cpa["files"] = [bad, _claude("good", week=0.2)]
    assert klc.check(_task(200), _config(), now=NOW).launch is True


def test_released_pin_reads_proxy_state_for_its_claude_mapping_chain(kanban_home, monkeypatch):
    """A MiniMax pin's chain needs no proxy reading; the Claude chain it falls back to does."""
    from agent.shared_primary_cooldown import arm_cooldown
    arm_cooldown(("custom", "http://127.0.0.1:7/v1", "minimax-m4"), reason="rate_limit",
                 reset_at=NOW + 4 * 3600)
    reads = []
    monkeypatch.setattr(klc, "read_cpa_files", lambda *_a, **_k: reads.append(1) or [_claude("a", week=0.2)])
    config = _pinned_config()
    config["model"] = {"default": "claude-sonnet-5-5", "provider": "custom", "base_url": CPA}
    verdict = klc.check(_task(0, model_override="@mm"), config, now=NOW)
    assert (verdict.launch, verdict.release_pin) == (True, True)
    assert reads == [1]


@pytest.mark.parametrize("error", ["incomplete", "bad_status", "oserror"])
def test_truncated_proxy_response_parks_through_the_dispatcher(kanban_home, monkeypatch, error):
    """A truncated or malformed management response is unreadable state: the card parks off
    Claude instead of reaching the dispatcher's launch-anyway handler."""
    import http.client

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            if error == "incomplete":
                raise http.client.IncompleteRead(b'{"files": [')
            if error == "bad_status":
                raise http.client.BadStatusLine("garbage")
            raise ConnectionResetError("reset")

    monkeypatch.setattr(klc, "_CPA_CACHE", {"at": 0.0, "files": None, "url": "", "failed_at": 0.0})
    monkeypatch.setattr(klc, "_cpa_key", lambda _cfg: "k")
    monkeypatch.setattr(klc.urllib.request, "urlopen", lambda *_a, **_k: Response())
    config = _config(cpa_url="http://127.0.0.1:9")
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(config))
    spawned = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="claude only", assignee="default")
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a))
        assert spawned == []
        assert _get(conn, tid).status == "scheduled"
        assert [t for t, _ in result.launch_parked] == [tid]


@pytest.mark.parametrize(("model_newer", "eligible"), [(True, True), (False, False)])
def test_newest_unified_reading_wins_between_model_and_credential(model_newer, eligible):
    """Claude's unified windows are account-wide: the newest reading decides, whichever key holds it."""
    model = "claude-sonnet-5-5"
    low = _claude("a", week=0.9)["quota"]   # 10% weekly left: below the 35% floor
    ok = _claude("a", week=0.1)["quota"]
    newer, older = NOW - 60, NOW - 3600
    model_reading = dict(ok, observed_at=newer if model_newer else older)
    account_reading = dict(low, observed_at=older if model_newer else newer)
    cred = {"provider": "claude", "label": "a", "quota": account_reading,
            "model_quotas": {model: model_reading}}
    verdict = klc.judge_pool([cred], "claude", model, "P2", klc.settings(_config()), NOW)
    assert verdict.usable is eligible
    # The mirror image: the account-wide reading is the healthy one.
    mirrored = {"provider": "claude", "label": "a", "quota": dict(ok, observed_at=account_reading["observed_at"]),
                "model_quotas": {model: dict(low, observed_at=model_reading["observed_at"])}}
    verdict = klc.judge_pool([mirrored], "claude", model, "P2", klc.settings(_config()), NOW)
    assert verdict.usable is (not eligible)


@pytest.mark.parametrize("empty_is_model", [True, False])
@pytest.mark.parametrize("empty", [{}, {"bad": "x"}])
def test_newest_unreadable_claude_snapshot_is_not_skipped_for_an_older_healthy_one(empty_is_model, empty):
    """The latest account state is unreadable, so the card must not launch on an older healthy reading."""
    model = "claude-sonnet-5-5"
    healthy = dict(_claude("a", week=0.1)["quota"], observed_at=NOW - 3600)
    latest = {"observed_at": NOW - 60, "signals": empty}
    cred = {"provider": "claude", "label": "a",
            "quota": healthy if empty_is_model else latest,
            "model_quotas": {model: latest if empty_is_model else healthy}}
    verdict = klc.judge_pool([cred], "claude", model, "P2", klc.settings(_config()), NOW)
    assert verdict.usable is False


def test_newest_reading_of_any_claude_model_decides():
    """A newer walled reading stored under another Claude model still describes the account."""
    model = "claude-sonnet-5-5"
    healthy = dict(_claude("a", week=0.1)["quota"], observed_at=NOW - 3600)
    walled = dict(_claude("a", week=0.9)["quota"], observed_at=NOW - 60)
    cred = {"provider": "claude", "label": "a", "quota": healthy,
            "model_quotas": {model: healthy, "claude-opus-5-5": walled}}
    assert klc.judge_pool([cred], "claude", model, "P2", klc.settings(_config()), NOW).usable is False


@pytest.mark.parametrize("window", ["week", "five"])
def test_over_full_claude_reading_excludes_only_that_credential(window):
    """An over-full reading is malformed for floors, not a missing window; a valid sibling launches."""
    bad = _claude("a", **{"week": 0.1, window: 1.2} if window == "five" else {"week": 1.2})
    good = _claude("b", week=0.1)
    cfg = klc.settings(_config())
    assert klc.judge_pool([bad], "claude", "claude-sonnet-5-5", "P2", cfg, NOW).usable is False
    assert klc.judge_pool([bad, good], "claude", "claude-sonnet-5-5", "P2", cfg, NOW).usable is True


def test_over_full_codex_reading_is_exhausted():
    model = "gpt-6.2-sol"
    cred = _codex("c", week=1.2)
    assert klc.judge_pool([cred], "codex", model, "P2", klc.settings(_config()), NOW).usable is False


def test_non_claude_pools_keep_model_specific_precedence():
    """Codex windows are not one account-wide reading: the model's own walled reading still decides."""
    model = "gpt-6.2-sol"
    walled = dict(_codex("c", week=1.0)["quota"], observed_at=NOW - 3600)
    healthy = dict(_codex("c", week=0.1)["quota"], observed_at=NOW - 60)
    cred = {"provider": "codex", "label": "c", "quota": healthy, "model_quotas": {model: walled}}
    assert klc.judge_pool([cred], "codex", model, "P2", klc.settings(_config()), NOW).usable is False
    cred = {"provider": "codex", "label": "c", "quota": walled, "model_quotas": {model: healthy}}
    assert klc.judge_pool([cred], "codex", model, "P2", klc.settings(_config()), NOW).usable is True


def test_malformed_cpa_url_parks_through_the_dispatcher(kanban_home, monkeypatch):
    """A cpa_url urllib cannot build a request from is unreadable state, not a launch-anyway error."""
    monkeypatch.setattr(klc, "_CPA_CACHE", {"at": 0.0, "files": None, "url": "", "failed_at": 0.0})
    monkeypatch.setattr(klc, "_cpa_key", lambda _cfg: "k")
    config = _config(cpa_url="http://[::1")  # urllib refuses to build a request from it
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(config))
    spawned = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="claude only", assignee="default")
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a))
        assert spawned == []
        assert _get(conn, tid).status == "scheduled"
        assert [t for t, _ in result.launch_parked] == [tid]

def test_absurd_relative_codex_reset_parks_through_the_dispatcher(kanban_home, monkeypatch):
    """A Codex reset-after far past year 9999 is no deadline. On a mixed chain where Claude has no
    fresh reading and Codex is exhausted, the card parks instead of reaching launch-anyway."""
    codex = _codex("c", week=1.0)
    signals = codex["quota"]["signals"]
    for prefix in ("X-Codex-Primary-", "X-Codex-Secondary-"):
        signals.pop(prefix + "Reset-At")
        signals[prefix + "Reset-After-Seconds"] = "1e30"
    files = [_claude("a", week=0.1, observed=NOW - 86400), codex]
    monkeypatch.setattr(klc, "read_cpa_files", lambda *_a, **_k: files)
    config = _config()
    config["fallback_providers"] = [{"provider": "custom", "model": "gpt-6.2-sol", "base_url": CPA}]
    windows = klc._windows(signals, NOW)
    assert windows and all(reset is None for _, _, reset in windows)
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(config))
    spawned = []
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="mixed chain", assignee="default")
        result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: spawned.append(a))
        assert spawned == []
        assert _get(conn, tid).status == "scheduled"
        assert [t for t, _ in result.launch_parked] == [tid]


@pytest.mark.parametrize("value", ["6h", "nan", "inf", True])
def test_malformed_max_reading_age_keeps_the_shipped_bound(kanban_home, cpa, value):
    """A malformed age bound neither raises into launch-anyway nor accepts readings of any age."""
    cfg = klc.settings(_config(max_reading_age_hours=value))
    stale = _claude("a", week=0.1, observed=NOW - 7 * 3600)
    fresh = _claude("b", week=0.1)
    assert klc.judge_pool([stale], "claude", "claude-sonnet-5-5", "P2", cfg, NOW).usable is False
    assert klc.judge_pool([fresh], "claude", "claude-sonnet-5-5", "P2", cfg, NOW).usable is True
