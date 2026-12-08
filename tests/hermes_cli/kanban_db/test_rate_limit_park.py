"""The Kanban rate-limit park: a worker that exits on a provider quota wall is requeued
``scheduled`` at the earliest cooldown reset on its chain (shared cooldown records), else a
bounded backoff — never counted as a failure, woken back into its own lane."""

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def quota_wall(kanban_home, monkeypatch):
    """Dead workers are reaped at once; the rate-limit cooldown window is the default 300 s.
    Returns the host id a claim must carry for the crash path to act on it."""
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    return kb._claimer_id().split(":", 1)[0]


def _task(conn, tid: str) -> kb.Task:
    task = kb.get_task(conn, tid)
    assert task is not None
    return task


def _clock(monkeypatch, start: int) -> dict:
    """Frozen wall clock every kanban module reads (they share the ``time`` module)."""
    clock = {"t": start}
    monkeypatch.setattr(kb.time, "time", lambda: clock["t"])
    return clock


def _hit_quota_wall(conn, tid: str, host: str, i: int) -> None:
    """Claim ``tid`` to open a real run, then point the claim at this host + a dead pid that
    exited ``KANBAN_RATE_LIMIT_EXIT_CODE`` and reap it."""
    pid = 70000 + i
    kb.claim_task(conn, tid, claimer=f"{host}:w{i}")
    conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
    conn.commit()
    kbd._record_worker_exit(pid, kb.KANBAN_RATE_LIMIT_EXIT_CODE << 8)
    assert tid not in kbd.detect_crashed_workers(conn)  # a rate-limited requeue is not a crash
    assert tid in getattr(kbd.detect_crashed_workers, "_last_rate_limited", [])


def test_backoff_doubles_per_consecutive_exit_and_caps_at_one_hour(kanban_home, monkeypatch, quota_wall):
    """With no shared cooldown record on the card's chain, each rate-limit exit parks the card
    for 5 min doubling per consecutive exit (capped at 1 h) and stamps the park on a
    ``scheduled`` event; the streak is what the next backoff reads."""
    clock = _clock(monkeypatch, 1_700_000_000)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rl", assignee="a")
        waits = [300, 600, 1200, 2400, 3600, 3600]
        for i, wait in enumerate(waits):
            hit_at = clock["t"]
            _hit_quota_wall(conn, tid, quota_wall, i)

            task = _task(conn, tid)
            assert (task.status, task.scheduled_until) == ("scheduled", hit_at + wait), f"hit {i}"
            assert task.last_failure_error and "rate-limited" in task.last_failure_error
            event = conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='scheduled' "
                "ORDER BY id DESC LIMIT 1", (tid,),
            ).fetchone()
            assert json.loads(event["payload"]) == {
                "reason": "rate_limited", "scheduled_until": hit_at + wait,
                "retry_status": "ready", "source": "backoff", "streak": i + 1,
            }
            clock["t"] = hit_at + wait
            kb.recompute_ready(conn)
            assert _task(conn, tid).status == "ready"

        assert _task(conn, tid).status != "blocked"


def test_parks_until_earliest_chain_cooldown_reset(kanban_home, monkeypatch, quota_wall):
    """A shared cooldown record on any route of the card's effective chain (here: the profile
    default and one fallback) sets ``scheduled_until`` to the EARLIEST reset, rounded up —
    even when that is shorter than the respawn guard's own window, which then must not hold
    the woken card a second time."""
    from agent.shared_primary_cooldown import arm_cooldown

    start = 1_700_000_000
    clock = _clock(monkeypatch, start)
    primary = ("custom", "http://127.0.0.1:8317/v1", "glm-coding-5.4")
    fallback = ("custom", "http://127.0.0.1:9/v1", "glm-fallback")
    (kanban_home / "config.yaml").write_text(
        "model:\n"
        "  default: glm-coding-5.4\n"
        "  provider: custom\n"
        "  base_url: http://127.0.0.1:8317/v1\n"
        "fallback_providers:\n"
        "  - provider: custom\n"
        "    model: glm-fallback\n"
        "    base_url: http://127.0.0.1:9/v1\n",
        encoding="utf-8",
    )
    arm_cooldown(primary, reason="rate_limit", reset_at=start + 7200)
    arm_cooldown(fallback, reason="rate_limit", reset_at=start + 60.5)

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rl-record", assignee="a")
        _hit_quota_wall(conn, tid, quota_wall, 0)

        task = _task(conn, tid)
        assert (task.status, task.scheduled_until) == ("scheduled", start + 61)
        assert task.consecutive_failures == 0
        event = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='scheduled'", (tid,),
        ).fetchone()
        assert json.loads(event["payload"])["source"] == "cooldown_record"

        clock["t"] = start + 61
        kb.recompute_ready(conn)
        assert _task(conn, tid).status == "ready"
        # 61 s after the exit is inside the guard's 300 s window: the elapsed park wins.
        assert kbd.check_respawn_guard(conn, tid) is None


def test_reviewer_parks_and_wakes_back_into_review_lane(kanban_home, monkeypatch, quota_wall):
    """A reviewer that hits the quota wall parks and resumes as a REVIEWER — the wake must not
    turn it into an implementation run."""
    start = 1_700_000_000
    clock = _clock(monkeypatch, start)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rl-review", assignee="a")
        claimed = kb.claim_task(conn, tid)
        assert kb.request_review(conn, tid, summary="done", reviewer="r", expected_run_id=claimed.current_run_id)
        assert kb.claim_review_task(conn, tid, claimer=f"{quota_wall}:r0") is not None
        pid = 71000
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
        conn.commit()
        kbd._record_worker_exit(pid, kb.KANBAN_RATE_LIMIT_EXIT_CODE << 8)
        assert tid not in kbd.detect_crashed_workers(conn)

        task = _task(conn, tid)
        assert (task.status, task.scheduled_until) == ("scheduled", start + 300)
        assert task.consecutive_failures == 0

        clock["t"] = start + 300
        kb.recompute_ready(conn)
        assert _task(conn, tid).status == "review"
        assert kb.claim_review_task(conn, tid, claimer=f"{quota_wall}:r1") is not None


def test_cooldown_zero_keeps_the_legacy_immediate_requeue(kanban_home, monkeypatch, quota_wall):
    """``HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS=0`` is the documented "next tick" seam: no
    park, the card is released ``ready`` at once and the guard does not hold it."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rl-zero", assignee="a")
        _hit_quota_wall(conn, tid, quota_wall, 0)
        task = _task(conn, tid)
        assert (task.status, task.scheduled_until) == ("ready", None)
        assert kbd.check_respawn_guard(conn, tid) is None
