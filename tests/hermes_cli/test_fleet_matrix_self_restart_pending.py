"""A gateway this updater runs INSIDE (cron update in the gateway tree, #100179) accepted a
self-restart request and can only restart after the updater exits — so at fleet-matrix time it is
still on the pre-update code by construction. It used to render STALE and exit 1 on every nightly
cron update (#119597). Now the ancestor pid set recorded by the restart phase turns that row into
``restart_pending``; every OTHER gateway on the old sha keeps its ``stale`` verdict.
"""

import contextlib
import io
import json
import os

import pytest

import hermes_cli.update_cmd_fleet as fleet_mod
import hermes_cli.update_cmd_fleet_verify as fleet_verify
import hermes_cli.update_receipt as ur

OLD = "a" * 40
HEAD = "b" * 40


def _fleet_homes(monkeypatch, tmp_path, records: dict[str, dict]) -> None:
    """Default home + named profiles, each with a state file the identity resolver verifies as-is."""
    root = tmp_path / ".hermes"
    (root / "profiles").mkdir(parents=True)
    homes = {"default": root}
    for profile, record in records.items():
        home = root if profile == "default" else root / "profiles" / profile
        home.mkdir(exist_ok=True)
        homes[profile] = home
        (home / "gateway_state.json").write_text(json.dumps(record), encoding="utf-8")
    by_home = {str(home): rec["pid"] for profile, home in homes.items() for rec in [records[profile]]}
    monkeypatch.setattr("hermes_cli.version_info.get_code_identity", lambda refresh=False: {"sha": HEAD, "version": "1.0"})
    monkeypatch.setattr("hermes_cli.profiles._get_default_hermes_home", lambda: root)
    monkeypatch.setattr("hermes_cli.profiles._get_profiles_root", lambda: root / "profiles")
    monkeypatch.setattr("gateway.control_socket.identify_gateway", lambda h, **k: None)
    monkeypatch.setattr("gateway.status.live_gateway_pid_for_home", lambda h: by_home.get(str(h)))
    monkeypatch.setattr(ur, "_gateway_code_root", lambda pid, home: None)


def test_ancestor_with_accepted_self_restart_is_pending_while_other_stale_rows_still_fail(monkeypatch, tmp_path):
    ancestor, sibling = os.getpid(), os.getppid()
    _fleet_homes(monkeypatch, tmp_path, {
        "default": {"pid": ancestor, "gateway_state": "running", "code_sha": OLD},
        "ops": {"pid": sibling, "gateway_state": "running", "code_sha": OLD},
    })

    fleet = ur.collect_fleet_versions(pre_restart_pids=[ancestor, sibling], self_restart_pending={ancestor})
    states = {row["profile"]: row["state"] for row in fleet}
    assert states == {"default": ur.RESTART_PENDING_STATE, "ops": "stale"}
    with contextlib.redirect_stdout(io.StringIO()) as out:
        assert ur.print_fleet_version_matrix(fleet) is True  # the sibling still fails the update
    assert "restart pending" in out.getvalue() and "1 gateway(s) still running the old code" in out.getvalue()

    # Without the sibling, the pending row alone is not a failure — and the same pid NOT recorded
    # as pending (the restart phase never reached the ancestor branch) is a plain stale verdict.
    only_ancestor = [row for row in fleet if row["profile"] == "default"]
    with contextlib.redirect_stdout(io.StringIO()):
        assert ur.print_fleet_version_matrix(only_ancestor) is False
    plain = ur.collect_fleet_versions(pre_restart_pids=[ancestor, sibling])
    assert {row["state"] for row in plain} == {"stale"}


def test_restart_phase_records_accepted_self_restart_and_verify_exits_clean(monkeypatch, tmp_path):
    """The ancestor branch of the drain triage feeds the pid set the matrix reads: end to end the
    verify phase exits 0 (not 1) and clears the pending marker for an update whose only old-code
    gateway is the one it runs inside."""
    from hermes_cli import gateway
    from hermes_cli import update_cmd

    ancestor = os.getpid()
    monkeypatch.setattr(gateway, "_is_pid_ancestor_of_current_process", lambda pid: pid == ancestor)
    monkeypatch.setattr(gateway, "_request_gateway_self_restart", lambda pid: True)
    pending: set = set()
    with contextlib.redirect_stdout(io.StringIO()):
        assert fleet_mod._drain_or_signal_gateway_for_update(ancestor, 5.0, "default", self_restart_pending=pending)
    assert pending == {ancestor}

    _fleet_homes(monkeypatch, tmp_path, {"default": {"pid": ancestor, "gateway_state": "running", "code_sha": OLD}})
    monkeypatch.setattr(fleet_verify, "_print_legacy_units_warning", lambda: None)
    monkeypatch.setattr("hermes_cli.update_cmd_maint._refresh_dashboard_after_update", lambda *a, **k: None)
    monkeypatch.setattr(update_cmd, "_surviving_pre_update_serve_runtimes", lambda plan: [])
    monkeypatch.setattr(fleet_mod._time, "sleep", lambda s: None)
    cleared = []
    monkeypatch.setattr(fleet_mod, "_clear_fleet_restart_pending_marker", lambda: cleared.append(True))
    monkeypatch.setattr("hermes_cli.gateway_migrate.maybe_auto_migrate_after_update", lambda **_: None)
    restart = fleet_mod._GatewayRestartOutcome(
        incomplete=False, phase_errors=[], pre_restart_gateway_pids=[ancestor], restarted_services=["hermes-gateway"],
        failed_or_stale_units=[], relaunched_profiles=[], externally_supervised_profiles=[], killed_pids=set(),
        self_restart_pending_pids=pending,
    )
    with contextlib.redirect_stdout(io.StringIO()) as out:
        fleet_verify._verify_fleet_after_update(
            restart, _pre_update_plan=None, _windows_gateway_resume=None, update_complete=True,
        )  # a SystemExit(1) here is the #119597 symptom
    assert "restart pending" in out.getvalue()
    assert "Update not complete" not in out.getvalue()
    assert cleared == [True]
    with contextlib.redirect_stdout(io.StringIO()) as out:
        restart.self_restart_pending_pids = set()  # same fleet, identity not threaded → STALE
        fleet_verify._verify_fleet_after_update(
            restart, _pre_update_plan=None, _windows_gateway_resume=None, update_complete=True,
        )
    # Contract C3: STALE is an owed restart (was SystemExit(1)): flagged, follow-up, marker kept.
    assert restart.incomplete
    assert "follow-up 'gateway_restart'" in out.getvalue()
    assert cleared == [True]


def test_launchd_wrapper_pid_still_marks_the_gateway_below_it_pending(monkeypatch, tmp_path):
    """launchd supervises the ``osascript`` wrapper, not the gateway: the chain is
    osascript → stderr_timestamp → gateway → … → updater. Recording only the supervised
    wrapper pid left the gateway row STALE and the receipt ``partial`` on every in-gateway
    update. Every ancestor between the supervised pid and the updater is pending."""
    from hermes_cli import gateway

    updater, cron, gw, stamp, wrapper = os.getpid(), 800001, 800002, 800003, 800004
    parents = {updater: cron, cron: gw, gw: stamp, stamp: wrapper, wrapper: 1}
    monkeypatch.setattr(gateway, "_get_parent_pid", lambda pid: parents.get(pid))

    class _Plist:
        def exists(self):
            return True

    monkeypatch.setattr(gateway, "get_launchd_plist_path", lambda: _Plist())
    monkeypatch.setattr(gateway, "get_launchd_label", lambda: "ai.hermes.gateway")
    monkeypatch.setattr(gateway, "_launchctl_supervised_pid", lambda label: wrapper)
    monkeypatch.setattr(gateway, "launchd_restart", lambda: None)
    monkeypatch.setattr(gateway, "wait_for_launchd_gateway_supervision", lambda **k: pytest.fail("must not wait on itself"))

    pending: set = set()
    restarted, failed = fleet_mod._restart_launchd_gateway_after_update(
        supervision_verify=True, self_restart_pending=pending,
    )
    assert (restarted, failed) == (["ai.hermes.gateway"], [])
    assert gw in pending and wrapper in pending
    assert 1 not in pending

    _fleet_homes(monkeypatch, tmp_path, {"default": {"pid": gw, "gateway_state": "running", "code_sha": OLD}})
    fleet = ur.collect_fleet_versions(pre_restart_pids=[gw], self_restart_pending=pending)
    assert [row["state"] for row in fleet] == [ur.RESTART_PENDING_STATE]
def _launchd_restart_inside_gateway(monkeypatch, *, supervised_pid, serving_pid, ancestors):
    """Run the launchd restart branch for an updater that descends from ``ancestors[0]``'s gateway."""
    from hermes_cli import gateway
    import gateway.status as gateway_status

    parents = dict(zip([os.getpid(), *ancestors], [*ancestors, 1]))
    monkeypatch.setattr(gateway, "_get_parent_pid", lambda pid: parents.get(pid))

    class _Plist:
        def exists(self):
            return True

    monkeypatch.setattr(gateway, "get_launchd_plist_path", lambda: _Plist())
    monkeypatch.setattr(gateway, "get_launchd_label", lambda: "ai.hermes.gateway")
    monkeypatch.setattr(gateway, "_launchctl_supervised_pid", lambda label: supervised_pid)
    monkeypatch.setattr(gateway, "launchd_restart", lambda: None)
    monkeypatch.setattr(gateway_status, "get_running_pid", lambda *a, **k: serving_pid)
    pending: set = set()
    result = fleet_mod._restart_launchd_gateway_after_update(supervision_verify=True, self_restart_pending=pending)
    return result, pending


def test_gateway_outside_launchd_that_hosts_the_updater_is_restart_pending(monkeypatch, tmp_path):
    """request_update inside a gateway started outside launchd (supervisor ``manual``): launchd's
    own pid for the label is a different process, but ``launchd_restart`` signalled the gateway
    that holds the home. That gateway still serves the pre-update code when the matrix runs, so its
    row must read ``restart_pending``; ``stale`` made the update notice report a false failure
    while the gateway was still draining."""
    from hermes_cli import gateway

    gw, other_launchd_pid = 800002, 800009
    monkeypatch.setattr(gateway, "wait_for_launchd_gateway_supervision", lambda **k: True)
    (restarted, failed), pending = _launchd_restart_inside_gateway(
        monkeypatch, supervised_pid=other_launchd_pid, serving_pid=gw, ancestors=[800001, gw, 800003])
    assert (restarted, failed) == (["ai.hermes.gateway"], [])
    assert gw in pending and other_launchd_pid not in pending

    _fleet_homes(monkeypatch, tmp_path, {"default": {"pid": gw, "gateway_state": "running", "code_sha": OLD}})
    fleet = ur.collect_fleet_versions(pre_restart_pids=[gw], self_restart_pending=pending)
    assert [row["state"] for row in fleet] == [ur.RESTART_PENDING_STATE]


def test_serving_gateway_that_is_not_the_updaters_ancestor_still_waits_for_a_fresh_supervised_pid(monkeypatch, tmp_path):
    """Fail closed: only an ancestor can be pending. A foreign serving gateway on old code stays
    ``stale`` and the restart still has to produce a fresh supervised pid."""
    from hermes_cli import gateway

    waited = []
    monkeypatch.setattr(gateway, "wait_for_launchd_gateway_supervision", lambda **k: waited.append(k) or False)
    (restarted, failed), pending = _launchd_restart_inside_gateway(
        monkeypatch, supervised_pid=800009, serving_pid=800777, ancestors=[800001])
    assert (restarted, failed) == ([], ["ai.hermes.gateway"])
    assert waited and not pending

    _fleet_homes(monkeypatch, tmp_path, {"default": {"pid": 800777, "gateway_state": "running", "code_sha": OLD}})
    fleet = ur.collect_fleet_versions(pre_restart_pids=[800777], self_restart_pending=pending)
    assert [row["state"] for row in fleet] == ["stale"]


def test_a_planned_gateway_left_with_its_restart_pending_is_not_reported_unaccounted(monkeypatch, tmp_path):
    """A gateway still running live work past the drain wait is left running with its restart pending
    (self_restart_pending_pids). The runtime reconciliation must read that as a deferred restart, the
    same row the fleet matrix renders "restart pending", not a silently missed one owing a manual
    restart follow-up."""
    from hermes_cli import update_cmd
    from hermes_cli.update_inventory import RuntimeRecord, UpdatePlan, _restart_mechanism

    busy = os.getpid()
    _fleet_homes(monkeypatch, tmp_path, {"default": {"pid": busy, "gateway_state": "running", "code_sha": OLD}})
    monkeypatch.setattr(fleet_verify, "_print_legacy_units_warning", lambda: None)
    monkeypatch.setattr("hermes_cli.update_cmd_maint._refresh_dashboard_after_update", lambda *a, **k: None)
    monkeypatch.setattr(update_cmd, "_surviving_pre_update_serve_runtimes", lambda plan: [])
    monkeypatch.setattr(fleet_mod._time, "sleep", lambda s: None)
    monkeypatch.setattr(fleet_mod, "_clear_fleet_restart_pending_marker", lambda: None)
    monkeypatch.setattr("hermes_cli.gateway_migrate.maybe_auto_migrate_after_update", lambda **_: None)
    plan = UpdatePlan()
    plan.runtimes = [RuntimeRecord(kind="gateway", profile="default", pid=busy, supervisor="systemd",
                                   restart_via=_restart_mechanism("systemd", "default"))]
    restart = fleet_mod._GatewayRestartOutcome(
        incomplete=False, phase_errors=[], pre_restart_gateway_pids=[busy], restarted_services=[],
        failed_or_stale_units=[], relaunched_profiles=[], externally_supervised_profiles=[], killed_pids=set(),
        self_restart_pending_pids={busy},
    )
    ur.begin_update_receipt()
    receipt = ur._current.get()
    with contextlib.redirect_stdout(io.StringIO()) as out:
        fleet_verify._verify_fleet_after_update(restart, _pre_update_plan=plan, _windows_gateway_resume=None,
                                                update_complete=True)
    assert "never touched" not in out.getvalue(), out.getvalue()
    assert not restart.incomplete, out.getvalue()
    outcomes = receipt.data["runtime_outcomes"]
    assert [o["outcome"] for o in outcomes] == ["restart_pending"]
