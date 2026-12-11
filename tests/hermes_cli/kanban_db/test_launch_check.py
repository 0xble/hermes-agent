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
    assert [klc.level_for(p) for p in (200, 160, 150, 100, 50, 10, 0, -1, -50)] == [
        "P0", "P1", "P1", "P2", "P2", "P3", "P3", "P4", "P4"]


@pytest.mark.parametrize("priority,launch", [(200, True), (150, True), (50, False), (0, False)])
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
    assert klc.check(_task(200), _config(), now=NOW).launch is True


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


def test_claude_p1_spends_the_reserve(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.66)]
    assert klc.check(_task(150), _config(**LIVE_RESERVE), now=NOW).launch is True


def test_claude_final_reserve_holds_p3_near_reset(kanban_home, cpa):
    cpa["files"] = [_claude("a", week=0.91, week_reset=NOW + 12 * 3600)]  # 9% left, 10% reserve
    assert klc.check(_task(0), _config(**LIVE_RESERVE), now=NOW).launch is False


def test_unavailable_credential_parks_until_next_retry(kanban_home, cpa):
    retry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 900))
    cpa["files"] = [_claude("a", week=0.1, unavailable=True, next_retry_after=retry)]
    verdict = klc.check(_task(200), _config(), now=NOW)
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


def _admission_limit(model, limit, *, held=0, base_url="http://127.0.0.1:9/v1", account=False):
    """Set ``model``'s background-admission limit (its account's with ``account``) and hold
    ``held`` permits on it."""
    from agent import background_admission as ba
    agent = SimpleNamespace(platform="cron", provider="custom", base_url=base_url, model=model)
    route, account_key = ba._route_domains(agent)
    with ba._locked_state() as state:
        state["domains"][account_key if account else route] = {
            "limit": float(limit), "successes": 0, "cut_at": NOW, "updated_at": time.time()}
    for _ in range(held):
        assert ba.try_acquire(SimpleNamespace(**vars(agent)), (route,)) is True


def test_full_admission_on_the_first_route_pauses_and_is_not_quota(kanban_home, cpa):
    """A worker launched into a full background-admission domain waits a minute and is requeued
    as rate-limited (agent/background_admission.py). Nothing moves it off its first route before
    that wait, so a free fallback does not help: the card pauses briefly instead."""
    config = _config(congestion_pause_seconds=90)
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = [{"provider": "custom", "model": "glm-5",
                                     "base_url": "http://127.0.0.1:8/v1"}]
    _admission_limit("gpt-6.2-sol", 2, held=2)
    verdict = klc.check(_task(200), config, now=NOW)
    assert (verdict.routes[0]["usable"], verdict.routes[0]["why"]) == (False, "congested")
    assert verdict.routes[1]["usable"] is True
    assert (verdict.launch, verdict.overload_only, verdict.reset_at) == (False, True, pytest.approx(NOW + 90))


def test_full_admission_on_a_later_route_still_launches(kanban_home, cpa):
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = [{"provider": "custom", "model": "glm-5",
                                     "base_url": "http://127.0.0.1:8/v1"}]
    _admission_limit("glm-5", 1, held=1, base_url="http://127.0.0.1:8/v1")
    verdict = klc.check(_task(0), config, now=NOW)
    assert verdict.launch is True and (verdict.calls or {}).get("model") == "gpt-6.2-sol"


def test_cooled_first_route_moves_the_worker_to_a_full_fallback(kanban_home, cpa):
    """A shared cooldown starts the worker on its fallback, so that route's admission decides."""
    from agent.error_classifier import FailoverReason
    from agent.shared_primary_cooldown import arm_cooldown
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = [{"provider": "custom", "model": "glm-5",
                                     "base_url": "http://127.0.0.1:8/v1"}]
    config["fallback_providers"].append({"provider": "custom", "model": "kimi-k3",
                                         "base_url": "http://127.0.0.1:7/v1"})
    arm_cooldown(("custom", "http://127.0.0.1:9/v1", "gpt-6.2-sol"),
                 reason=FailoverReason.overloaded, reset_at=NOW + 120)
    _admission_limit("glm-5", 1, held=1, base_url="http://127.0.0.1:8/v1")
    assert (klc.check(_task(0), config, now=NOW).launch) is False
    _admission_limit("glm-5", 2, held=0, base_url="http://127.0.0.1:8/v1")
    verdict = klc.check(_task(0), config, now=NOW)
    assert verdict.launch is True and (verdict.calls or {}).get("model") == "glm-5"


def test_full_head_under_the_reserve_still_pauses(kanban_home, cpa):
    """A head held by the reserve and at its admission limit is still the route the worker calls
    first, so a usable later route must not launch it there."""
    config = _config()
    config["fallback_providers"] = [{"provider": "custom", "model": "glm-5", "base_url": "http://127.0.0.1:8/v1"}]
    cpa["files"] = [_claude("a", week=0.8)]  # P3 is held by the reserve
    _admission_limit("claude-sonnet-5-5", 1, held=1, base_url=CPA)
    verdict = klc.check(_task(0), config, now=NOW)
    assert verdict.routes[1]["usable"] is True
    assert (verdict.launch, verdict.overload_only) == (False, True)


def test_probe_lease_moves_the_worker_like_a_cooldown(kanban_home, cpa):
    """A half-open probe lease past the reset still sends a fresh worker to its fallback."""
    from agent import shared_primary_cooldown as spc
    from agent.error_classifier import FailoverReason
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = [{"provider": "custom", "model": "glm-5", "base_url": "http://127.0.0.1:8/v1"}]
    route = ("custom", "http://127.0.0.1:9/v1", "gpt-6.2-sol")
    spc.arm_cooldown(route, reason=FailoverReason.overloaded, reset_at=NOW + 60)
    with spc._locked_state() as (path, state):  # the reset passed while another worker probes
        entry = state["routes"][spc.route_key(provider=route[0], base_url=route[1], model=route[2])]
        entry.update(reset_at=NOW - 5, recorded_at=NOW - 65, probe_owner="other", probe_until=NOW + 300)
        spc._write_state(path, state)
    _admission_limit("glm-5", 1, held=1, base_url="http://127.0.0.1:8/v1")
    verdict = klc.check(_task(0), config, now=NOW)
    assert verdict.routes[0]["cooled"] is True
    assert (verdict.launch, verdict.overload_only) == (False, True)


def test_unreadable_cooldown_state_moves_the_worker_to_its_fallback(kanban_home, monkeypatch, cpa):
    from agent import shared_primary_cooldown as spc

    def unreadable(_route):
        raise OSError("locked")
    monkeypatch.setattr(spc, "read_cooldown", unreadable)
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = [{"provider": "custom", "model": "glm-5", "base_url": "http://127.0.0.1:8/v1"}]
    verdict = klc.check(_task(0), config, now=NOW)
    # The worker leaves the head; its fallback read swallows the error, so it calls glm-5.
    assert verdict.launch is True and (verdict.calls or {}).get("model") == "glm-5"
    _admission_limit("glm-5", 1, held=1, base_url="http://127.0.0.1:8/v1")
    verdict = klc.check(_task(0), config, now=NOW)
    assert (verdict.launch, verdict.overload_only) == (False, True)


def test_unreadable_cooldown_head_does_not_launch_onto_a_walled_fallback(kanban_home, monkeypatch, cpa):
    """The worker skips a head whose cooldown state it cannot read, so the head's unknown usage
    must not authorize a launch onto the quota-walled fallback the worker actually calls."""
    from agent import shared_primary_cooldown as spc

    def unreadable(_route):
        raise OSError("locked")
    monkeypatch.setattr(spc, "read_cooldown", unreadable)
    cpa["files"] = [_claude("a", week=1.0)]
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = [{"provider": "custom", "model": "claude-sonnet-5-5", "base_url": CPA}]
    verdict = klc.check(_task(0), config, now=NOW)
    assert (verdict.launch, verdict.overload_only) == (False, False)
    assert verdict.reset_at == pytest.approx(NOW + 5 * 86400)
    # With usage on the fallback the worker launches there.
    cpa["files"] = [_claude("a", week=0.1)]
    verdict = klc.check(_task(0), config, now=NOW)
    assert verdict.launch is True and (verdict.calls or {}).get("model") == "claude-sonnet-5-5"


def test_unreadable_cooldown_on_a_lone_head_still_judges_its_admission(kanban_home, monkeypatch, cpa):
    """With no fallback the worker calls its head even when cooldown state is unreadable, so a
    full head pauses instead of launching a worker into its admission wait."""
    from agent import shared_primary_cooldown as spc

    def unreadable(_route):
        raise OSError("locked")
    monkeypatch.setattr(spc, "read_cooldown", unreadable)
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    config["fallback_providers"] = []
    _admission_limit("gpt-6.2-sol", 1, held=1)
    verdict = klc.check(_task(0), config, now=NOW)
    assert not verdict.routes[0].get("cooled")
    assert (verdict.launch, verdict.overload_only) == (False, True)


def test_admission_with_room_launches(kanban_home, cpa):
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    _admission_limit("gpt-6.2-sol", 3, held=2)
    assert klc.check(_task(0), config, now=NOW).launch is True


def test_one_tick_counts_its_own_launches_against_admission(kanban_home, monkeypatch, cpa):
    """Workers launched this tick hold no permit yet, so the tick counts them itself."""
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(config))
    _admission_limit("gpt-6.2-sol", 2)
    spawned = []
    with kbc.connect() as conn:
        ids = [kb.create_task(conn, title=f"c{i}", assignee="default") for i in range(4)]
        result = kbd.dispatch_once(conn, spawn_fn=lambda task, *a, **k: spawned.append(task.id))
        assert len(spawned) == 2
        assert sorted(tid for tid, _ in result.launch_parked) == sorted(set(ids) - set(spawned))
        payloads = [json.loads(r["payload"]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE kind='scheduled'")]
        assert payloads and all(p.get("kind") == "overloaded" for p in payloads)


def test_a_lost_claim_does_not_count_against_admission(kanban_home, monkeypatch, cpa):
    """Only spawned workers count: a launch that never started must not park the next card."""
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    monkeypatch.setattr(kbd, "_assignee_scope", _scope(config))
    _admission_limit("gpt-6.2-sol", 1)
    real_claim = kb.claim_task
    lost = []

    def claim(conn, task_id, **kw):
        if not lost:
            lost.append(task_id)
            return None
        return real_claim(conn, task_id, **kw)
    monkeypatch.setattr(kb, "claim_task", claim)
    spawned = []
    with kbc.connect() as conn:
        for i in range(2):
            kb.create_task(conn, title=f"c{i}", assignee="default")
        result = kbd.dispatch_once(conn, spawn_fn=lambda task, *a, **k: spawned.append(task.id))
    assert len(lost) == 1 and len(spawned) == 1 and result.launch_parked == []


def test_this_ticks_launches_count_against_the_shared_account(kanban_home, cpa):
    """A launch on another model of the same endpoint takes the account domain at its first call."""
    from agent.background_admission import route_keys
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    _admission_limit("gpt-6.2-sol", 1, account=True)
    assert klc.check(_task(0), config, now=NOW).launch is True
    pending = dict.fromkeys(route_keys("custom", "http://127.0.0.1:9/v1", "glm-5"), 1)
    verdict = klc.check(_task(0), config, now=NOW, pending=pending)
    assert (verdict.launch, verdict.overload_only) == (False, True)


def test_unreadable_admission_state_launches(kanban_home, cpa):
    from agent import background_admission as ba
    path = ba._state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    config = _config()
    config["model"] = {"default": "gpt-6.2-sol", "provider": "custom", "base_url": "http://127.0.0.1:9/v1"}
    assert klc.check(_task(0), config, now=NOW).launch is True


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


def test_pin_at_its_admission_limit_is_a_pause_not_a_wall(kanban_home, cpa):
    _admission_limit("minimax-m4", 1, held=1, base_url="http://127.0.0.1:7/v1")
    verdict = klc.check(_task(200, model_override="@mm"), _pinned_config(), now=NOW)
    assert (verdict.launch, verdict.release_pin, verdict.overload_only) == (False, False, True)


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
        kb.create_task(conn, title="waiting", assignee="default", priority=200, parents=[blocker])
        assert [row["id"] for row in kbd._lane_rows(conn, "ready")] == [blocker, older]
