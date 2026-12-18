"""Host-load kanban dispatch guard: hold new spawns while the 5-minute load average exceeds
``kanban.max_load_per_cpu`` x logical CPUs, record one ``load_held`` event per held card per
episode, and resume once load drops. Fails open when the load average can't be read."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_admission as kba
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

# Captured at import, before the autouse conftest fixture pins the sampler to None.
_REAL_LOAD_SAMPLE = kbd._host_load_sample


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _spawner(spawned):
    def fake_spawn(task, workspace, board=None):
        spawned.append(task.id)
        return 42
    return fake_spawn


def _events(conn, task_id, kind):
    return conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
        (task_id, kind),
    ).fetchall()


def test_hold_and_resume(kanban_home, all_assignees_spawnable, monkeypatch):
    load = {"sample": (90.0, 28)}
    monkeypatch.setattr(kbd, "_host_load_sample", lambda: load["sample"])
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        spawned: list[str] = []
        for _ in range(3):
            res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
            assert res.load_hold == (90.0, 28, 42.0)
            assert res.spawned == []
        assert "load_hold=1" in kbd.describe_suppression([res])
        held = _events(conn, tid, "load_held")
        assert len(held) == 1, "one event per hold episode, not per tick"
        assert kb.get_task(conn, tid).status == "ready"

        load["sample"] = (20.0, 28)
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert res.load_hold is None
        assert spawned == [tid]
        assert len(_events(conn, tid, "claimed")) == 1


def test_fails_open_when_load_unreadable(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    monkeypatch.setattr(kbd, "_host_load_sample", lambda: None)
    assert kbd._host_load_hold() is None
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        spawned: list[str] = []
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert res.load_hold is None
        assert spawned == [tid]


def test_fails_open_when_cpu_count_unreadable(monkeypatch):
    monkeypatch.setattr(kbd, "_host_load_sample", _REAL_LOAD_SAMPLE)
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    monkeypatch.setattr(kbd.os, "getloadavg", lambda: (500.0, 500.0, 500.0), raising=False)
    monkeypatch.setattr(kbd.os, "cpu_count", lambda: None)
    assert kbd._host_load_sample() is None
    assert kbd._host_load_hold() is None


def test_fails_open_when_getloadavg_raises(monkeypatch):
    def boom():
        raise OSError("unavailable")
    monkeypatch.setattr(kbd, "_host_load_sample", _REAL_LOAD_SAMPLE)
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    monkeypatch.setattr(kbd.os, "getloadavg", boom, raising=False)
    assert kbd._host_load_hold() is None


def test_fails_open_when_cpu_count_raises(monkeypatch):
    def boom():
        raise OSError("unavailable")
    monkeypatch.setattr(kbd, "_host_load_sample", _REAL_LOAD_SAMPLE)
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    monkeypatch.setattr(kbd.os, "getloadavg", lambda: (500.0, 500.0, 500.0), raising=False)
    monkeypatch.setattr(kbd.os, "cpu_count", boom)
    assert kbd._host_load_sample() is None
    assert kbd._host_load_hold() is None


def test_fails_open_without_getloadavg(monkeypatch):
    monkeypatch.setattr(kbd, "_host_load_sample", _REAL_LOAD_SAMPLE)
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    monkeypatch.delattr(kbd.os, "getloadavg", raising=False)
    assert kbd._host_load_sample() is None
    assert kbd._host_load_hold() is None


def test_unconfigured_home_never_holds(kanban_home, all_assignees_spawnable, monkeypatch):
    # No max_load_per_cpu in config.yaml: the shipped default must leave dispatch unchanged.
    monkeypatch.setattr(kbd, "_host_load_sample", lambda: (500.0, 4))
    assert kbd.configured_max_load_per_cpu() is None
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        spawned: list[str] = []
        res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
        assert res.load_hold is None
        assert spawned == [tid]
        assert _events(conn, tid, "load_held") == []


def test_records_only_cards_this_home_can_claim(kanban_home, all_assignees_spawnable, monkeypatch):
    (kanban_home / "config.yaml").write_text(
        "kanban:\n  dispatch_profiles:\n    - sage\n", encoding="utf-8",
    )
    monkeypatch.setattr(kbd, "_host_load_sample", lambda: (90.0, 28))
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    with kbc.connect() as conn:
        mine = kb.create_task(conn, title="mine", assignee="sage")
        foreign = kb.create_task(conn, title="foreign", assignee="default")
        unassigned = kb.create_task(conn, title="unassigned")
        res = kbd.dispatch_once(conn, spawn_fn=_spawner([]), default_assignee="default")
        assert res.load_hold is not None
        assert len(_events(conn, mine, "load_held")) == 1
        assert _events(conn, foreign, "load_held") == []
        assert _events(conn, unassigned, "load_held") == []
        assert kb.get_task(conn, unassigned).assignee is None


def test_unassigned_card_with_usable_default_is_recorded(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(kbd, "_host_load_sample", lambda: (90.0, 28))
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="unassigned")
        kbd.dispatch_once(conn, spawn_fn=_spawner([]), default_assignee="worker")
        assert len(_events(conn, tid, "load_held")) == 1
        assert kb.get_task(conn, tid).assignee is None


def test_real_sampler_reads_host(monkeypatch):
    monkeypatch.setattr(kbd.os, "getloadavg", lambda: (1.0, 90.0, 3.0), raising=False)
    monkeypatch.setattr(kbd.os, "cpu_count", lambda: 28)
    assert _REAL_LOAD_SAMPLE() == (90.0, 28)
    monkeypatch.setattr(kbd, "_host_load_sample", _REAL_LOAD_SAMPLE)
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    assert kbd._host_load_hold() == (90.0, 28, 42.0)


def test_disabled_guard_never_holds(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(kbd, "_host_load_sample", lambda: (500.0, 4))
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: None)
    assert kbd._host_load_hold() is None


def test_dry_run_writes_no_event(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(kbd, "_host_load_sample", lambda: (90.0, 28))
    monkeypatch.setattr(kbd, "configured_max_load_per_cpu", lambda: 1.5)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        res = kbd.dispatch_once(conn, spawn_fn=_spawner([]), dry_run=True)
        assert res.load_hold is not None
        assert _events(conn, tid, "load_held") == []


def test_admission_names_host_load(kanban_home, all_assignees_spawnable, monkeypatch):
    # ready_admission imports the dispatcher at call time; other tests reload it, so patch the live module.
    import importlib
    live = importlib.import_module("hermes_cli.kanban_db_dispatch")
    monkeypatch.setattr(live, "_host_load_sample", lambda: (90.0, 28))
    monkeypatch.setattr(live, "configured_max_load_per_cpu", lambda: 1.5)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="worker")
        admission = kba.ready_admission(conn)
        assert admission[tid]["reason"] == "host_load"


@pytest.mark.parametrize("raw,expected", [(None, None), ("1.5", 1.5), ("2", 2.0), (0, None), (-1, None), ("x", None)])
def test_configured_max_load_per_cpu(monkeypatch, raw, expected):
    from hermes_cli import config as cfg
    monkeypatch.setattr(cfg, "load_config_readonly", lambda: {"kanban": {"max_load_per_cpu": raw}})
    assert kbd.configured_max_load_per_cpu() == expected
