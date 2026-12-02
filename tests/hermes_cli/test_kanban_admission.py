"""Latest admission reason per ready card, and stranded_in_ready gated on it."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_admission as kba
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_diagnostics as kd


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: name != "ghost"))
    monkeypatch.setattr(kbd, "count_running_tasks_other_boards", lambda board=None: 0)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda sample=None: "ok")
    kb.init_db()
    c = kbc.connect()
    yield c
    c.close()


def _ready(conn, title, assignee: str | None = "demo", age=3600):
    tid = kb.create_task(conn, title=title, assignee=assignee)
    conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    conn.execute("UPDATE task_events SET created_at=? WHERE task_id=?", (int(time.time()) - age, tid))
    conn.commit()
    return tid


def _running(conn, assignee, n):
    for i in range(n):
        tid = kb.create_task(conn, title=f"run{assignee}{i}", assignee=assignee)
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
    conn.commit()


def _reason(conn, tid, **caps):
    return kba.ready_admission(conn, **caps)[tid]


def test_eligible(conn):
    tid = _ready(conn, "a")
    assert _reason(conn, tid, max_in_progress=5)["reason"] == "eligible"


def test_host_cap(conn):
    _running(conn, "other", 2)
    tid = _ready(conn, "a")
    r = _reason(conn, tid, max_in_progress=2)
    assert r["reason"] == "host_cap" and "2/2" in r["detail"]


def test_profile_cap(conn):
    _running(conn, "demo", 1)
    tid = _ready(conn, "a")
    r = _reason(conn, tid, max_in_progress=9, max_in_progress_per_profile=1)
    assert r["reason"] == "profile_cap" and "demo" in r["detail"]


def test_cooldown_until(conn):
    tid = _ready(conn, "a")
    now = int(time.time())
    conn.execute(
        "INSERT INTO task_runs (task_id, status, outcome, ended_at, started_at, metadata) "
        "VALUES (?, 'done', 'spawn_failed', ?, ?, ?)",
        (tid, now, now - 5, json.dumps({"infrastructure": True})),
    )
    conn.commit()
    r = _reason(conn, tid, max_in_progress=9)
    assert r["reason"] == "cooldown" and r["until"] > now and "cooldown until" in r["detail"]


def test_guarded_reports_latest_guard_only(conn, monkeypatch):
    tid = _ready(conn, "a")
    monkeypatch.setattr(kbd, "check_respawn_guard", lambda c, t, lane="ready": "blocker_auth")
    r = _reason(conn, tid, max_in_progress=9)
    assert r["reason"] == "guarded" and r["detail"] == "guarded: blocker_auth"


def test_old_guard_event_is_history_not_a_hold(conn):
    tid = _ready(conn, "a")
    kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
    conn.commit()
    assert _reason(conn, tid, max_in_progress=9)["reason"] == "eligible"


def test_parent_not_done(conn):
    parent = _ready(conn, "p")
    child = _ready(conn, "c")
    conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, child))
    conn.commit()
    r = _reason(conn, child, max_in_progress=9)
    assert r["reason"] == "parent_not_done" and parent in r["detail"]


def test_nonspawnable(conn):
    ghost = _ready(conn, "g", assignee="ghost")
    assert _reason(conn, ghost, max_in_progress=9)["reason"] == "nonspawnable"


def test_unassigned(conn):
    tid = _ready(conn, "u", assignee=None)
    assert _reason(conn, tid, max_in_progress=9, default_assignee=None)["reason"] == "unassigned"


def test_default_assignee_makes_unassigned_eligible(conn):
    tid = _ready(conn, "u", assignee=None)
    assert _reason(conn, tid, max_in_progress=9, default_assignee="demo")["reason"] == "eligible"


def test_board_cap(conn):
    _running(conn, "other", 2)
    tid = _ready(conn, "a")
    r = _reason(conn, tid, max_spawn=2, max_in_progress=99)
    assert r["reason"] == "board_cap" and "2/2" in r["detail"]


def test_spawn_budget_exhausted_within_tick(conn):
    tids = [_ready(conn, f"b{i}", assignee=f"p{i}") for i in range(3)]
    adm = kba.ready_admission(conn, max_in_progress=2)
    reasons = sorted(adm[t]["reason"] for t in tids)
    assert reasons == ["eligible", "eligible", "spawn_budget"]


def test_memory_pressure_critical_holds_all(conn, monkeypatch):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda sample=None: "critical")
    tid = _ready(conn, "a")
    r = _reason(conn, tid, max_in_progress=9)
    assert r["reason"] == "memory_pressure" and "critical" in r["detail"]


def test_memory_pressure_elevated_allows_one(conn, monkeypatch):
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda sample=None: "elevated")
    tids = [_ready(conn, f"m{i}", assignee=f"p{i}") for i in range(2)]
    adm = kba.ready_admission(conn, max_in_progress=9)
    assert sorted(adm[t]["reason"] for t in tids) == ["eligible", "spawn_budget"]


def test_writer_pressure(conn, monkeypatch):
    import hermes_state_write

    monkeypatch.setattr(hermes_state_write, "writer_pressure_remaining_s", lambda: 30.0)
    tid = _ready(conn, "a")
    assert _reason(conn, tid, max_in_progress=9)["reason"] == "writer_pressure"


def test_oldest_eligible_skips_held_cards(conn):
    _running(conn, "demo", 1)
    held = _ready(conn, "old", assignee="demo", age=9000)
    old = _ready(conn, "old2", assignee="solo", age=7000)
    new = _ready(conn, "new", assignee="solo2", age=4000)
    adm = kba.ready_admission(conn, max_in_progress=9, max_in_progress_per_profile=1)
    assert adm[held]["reason"] == "profile_cap"
    since = {held: 1, old: 2, new: 3}
    assert kba.oldest_eligible(adm, since) == old


def _stranded(task_age, admission):
    now = 100_000
    task = {"id": "t_x", "title": "x", "assignee": "demo", "status": "ready", "claim_lock": None}
    ev = [{"kind": "created", "created_at": now - task_age, "payload": None}]
    cfg = {"_admission": admission} if admission is not None else {}
    return [d for d in kd.compute_task_diagnostics(task, ev, [], now=now, config=cfg)
            if d.kind == "stranded_in_ready"]


def test_no_stranded_flag_under_host_cap_saturation(conn):
    _running(conn, "other", 3)
    tids = [_ready(conn, f"r{i}", age=7200) for i in range(5)]
    adm = kba.ready_admission(conn, max_in_progress=3)
    assert {adm[t]["reason"] for t in tids} == {"host_cap"}
    for t in tids:
        assert _stranded(7200, adm[t]) == []


def test_stranded_only_when_eligible(conn):
    assert len(_stranded(7200, {"reason": "eligible"})) == 1
    for reason in ("guarded", "cooldown", "profile_cap", "parent_not_done", "host_cap"):
        assert _stranded(7200, {"reason": reason}) == []
    # Without admission context the legacy age rule still applies.
    assert len(_stranded(7200, None)) == 1


def test_cli_json_and_text(conn, capsys, monkeypatch):
    from hermes_cli import kanban as cli

    _running(conn, "other", 1)
    a = _ready(conn, "a", assignee="x1", age=9000)
    b = _ready(conn, "b", assignee="x2", age=5000)
    monkeypatch.setattr(kba, "configured_ready_admission",
                        lambda c, board=None: kba.ready_admission(c, max_in_progress=9))
    ns = argparse.Namespace(task=None, severity=None, json=True)
    assert cli._cmd_diagnostics(ns) == 0
    rows = json.loads(capsys.readouterr().out)
    by = {r["task_id"]: r for r in rows}
    assert by[a]["admission"]["reason"] == "eligible" and by[a]["admission"]["oldest_eligible"] is True
    assert by[b]["admission"]["oldest_eligible"] is False
    assert by[None]["oldest_eligible"] == a
    ns.json = False
    cli._cmd_diagnostics(ns)
    out = capsys.readouterr().out
    assert f"oldest eligible ready: {a}" in out and "admission: eligible" in out


def test_cli_oldest_eligible_falls_back_to_task_created_at(conn, capsys, monkeypatch):
    from hermes_cli import kanban as cli

    a = _ready(conn, "a", assignee="x1", age=100)
    b = _ready(conn, "b", assignee="x2", age=100)
    # b lost its events (truncated history) but was created long ago.
    conn.execute("DELETE FROM task_events WHERE task_id=?", (b,))
    conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (int(time.time()) - 50_000, b))
    conn.commit()
    monkeypatch.setattr(kba, "configured_ready_admission",
                        lambda c, board=None: kba.ready_admission(c, max_in_progress=9))
    assert cli._cmd_diagnostics(argparse.Namespace(task=None, severity=None, json=True)) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r for r in rows if r["task_id"] is None][0]["oldest_eligible"] == b


def test_cli_severity_filter_names_no_omitted_card(conn, capsys, monkeypatch):
    from hermes_cli import kanban as cli

    a = _ready(conn, "a", assignee="x1", age=100)
    monkeypatch.setattr(kba, "configured_ready_admission",
                        lambda c, board=None: kba.ready_admission(c, max_in_progress=9))
    assert cli._cmd_diagnostics(argparse.Namespace(task=None, severity="critical", json=True)) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["task_id"] for r in rows] == [a, None]
    assert rows[0]["admission"]["reason"] == "eligible"
    assert "oldest_eligible" not in rows[0]
