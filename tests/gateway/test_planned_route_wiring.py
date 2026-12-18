"""Direct launchd reload and release supervision accounting."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from hermes_cli import gateway_launchd as launchd


def test_unconfigured_restart_uses_direct_launchd_route(monkeypatch):
    calls = []
    monkeypatch.setattr(launchd, "configured_launchd_domain", lambda: None)
    monkeypatch.setattr(
        launchd,
        "_launchd_restart_locked",
        lambda **kwargs: calls.append(kwargs) or "started",
    )
    assert launchd.launchd_restart() == "started"
    assert calls == [{}]


def test_stopped_gateway_start_uses_lifetime_lock(monkeypatch):
    events = []

    class Lock:
        def __enter__(self):
            events.append("enter")

        def __exit__(self, *_):
            events.append("exit")

    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr(launchd, "configured_launchd_domain", lambda: "gui/501")
    monkeypatch.setattr(launchd, "_gw", lambda: SimpleNamespace(get_hermes_home=lambda: "home"))
    monkeypatch.setattr(
        launchd,
        "_launchd_restart_locked",
        lambda **kwargs: events.append(("restart", kwargs)) or "started",
    )
    monkeypatch.setattr(
        "hermes_cli.gateway_launchd_lifetime.lifetime_lock",
        lambda *args, **kwargs: Lock(),
    )
    assert launchd.launchd_restart() == "started"
    assert events == ["enter", ("restart", {}), "exit"]


def test_stopped_gateway_refresh_reloads_the_written_definition_directly(monkeypatch, tmp_path):
    plist = tmp_path / "gateway.plist"
    plist.write_text("old", encoding="utf-8")
    calls = []
    fake_gateway = SimpleNamespace(
        get_launchd_plist_path=lambda: plist,
        launchd_plist_is_current=lambda: False,
        generate_launchd_plist=lambda: "new",
        get_hermes_home=lambda: tmp_path,
        _prepare_service_launcher=lambda: None,
    )
    monkeypatch.setattr(launchd, "_gw", lambda: fake_gateway)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr(
        "hermes_cli.gateway_service_owner.definition_belongs_to_home",
        lambda *args: True,
    )
    monkeypatch.setattr(
        "hermes_cli.gateway_service_owner.refuse_temp_home_service_write",
        lambda *args: False,
    )
    monkeypatch.setattr(
        launchd,
        "_reload_installed_launchd_plist",
        lambda path, **kwargs: calls.append((path, kwargs)) or True,
    )

    assert launchd.refresh_launchd_plist_if_needed() is True
    assert calls == [(plist, {})]
    assert plist.read_text(encoding="utf-8") == "new"


def test_gateway_start_refreshes_before_kickstart(monkeypatch, tmp_path):
    plist = tmp_path / "gateway.plist"
    plist.write_text("current", encoding="utf-8")
    calls = []
    fake_gateway = SimpleNamespace(
        get_hermes_home=lambda: tmp_path,
        get_launchd_plist_path=lambda: plist,
        get_launchd_label=lambda: "ai.hermes.gateway",
        refresh_launchd_plist_if_needed=lambda **kwargs: calls.append(kwargs) or False,
        _clear_launchd_unsupported_marker=lambda: None,
    )
    monkeypatch.setattr(launchd, "_gw", lambda: fake_gateway)
    monkeypatch.setattr(
        "hermes_cli.gateway_service_owner.refuse_foreign_launchd_plist",
        lambda *_: None,
    )
    monkeypatch.setattr("hermes_cli.gateway_guardian.set_intent", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(launchd, "_launchctl_kickstart_current", lambda label: calls.append(label))
    monkeypatch.setattr(launchd, "_launchd_ok", lambda *_: None)

    launchd._launchd_start_locked()

    assert calls == [{}, "ai.hermes.gateway"]


def test_stopped_restart_forwards_direct_reload_to_the_locked_route(monkeypatch, tmp_path):
    plist = tmp_path / "gateway.plist"
    plist.write_text("current", encoding="utf-8")
    calls = []
    fake_gateway = SimpleNamespace(
        get_hermes_home=lambda: tmp_path,
        get_launchd_plist_path=lambda: plist,
        get_launchd_label=lambda: "ai.hermes.gateway",
        _launchd_domain=lambda: "gui/501",
        refresh_launchd_plist_if_needed=lambda **kwargs: calls.append(kwargs) or True,
        _wait_for_api_server_port_free=lambda: None,
        _CAPTURE_TEXT={},
        _clear_launchd_unsupported_marker=lambda: None,
    )
    monkeypatch.setattr(launchd, "_gw", lambda: fake_gateway)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr(
        "hermes_cli.gateway_service_owner.refuse_foreign_launchd_plist",
        lambda *_: None,
    )
    monkeypatch.setattr("hermes_cli.gateway_guardian.set_intent", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(launchd.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(launchd, "_launchd_ok", lambda *_: None)

    launchd._launchd_restart_locked()

    assert calls == [{}]


def test_immutable_reload_keeps_the_recorded_launchd_label(monkeypatch, tmp_path):
    called = []
    fake_gateway = SimpleNamespace(
        get_launchd_label=lambda: "ai.hermes.gateway",
        _launchd_domain=lambda: "gui/501",
        get_hermes_home=lambda: tmp_path,
        _get_restart_drain_timeout=lambda: 0,
    )
    monkeypatch.setattr(launchd, "_gw", lambda: fake_gateway)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: None)
    monkeypatch.setattr(launchd, "_bootout_drain_and_rebootstrap", lambda *args: called.append(args) or True)
    plist = tmp_path / "gateway.plist"
    assert launchd._reload_installed_launchd_plist(plist) is True
    assert len(called) == 1
    assert called[0][:4] == ("gui/501", plist, "ai.hermes.gateway", None)


@pytest.mark.parametrize("route", ["acknowledged", "resumed", "restart", "failed"])
def test_update_fleet_credits_only_the_invoking_service_once(monkeypatch, route):
    from hermes_cli import update_cmd_fleet as fleet
    from hermes_cli.update_cmd_fleet_launchd import restart_macos_launchd_gateways

    label = "ai.hermes.gateway"
    acknowledged = label if route == "acknowledged" else "ai.hermes.gateway-different"
    resumed = {label} if route == "resumed" else set()
    monkeypatch.setattr("hermes_cli.gateway.get_launchd_label", lambda: label)
    monkeypatch.setattr("hermes_cli.gateway.launchd_gateway_labels_for_install", lambda: [label])
    monkeypatch.setattr("hermes_cli.gateway.legacy_launchd_labels_for_install", lambda exclude: [])
    monkeypatch.setattr("hermes_cli.update_cmd_posix_pause.already_restarted", lambda: {"labels": resumed})
    pending, calls, restarted, failed = set(), [], [], []

    def restart(*, supervision_verify, self_restart_pending):
        assert supervision_verify is True
        assert self_restart_pending is pending
        calls.append(label)
        return ([], [label]) if route == "failed" else ([label], [])

    monkeypatch.setattr(fleet, "_restart_launchd_gateway_after_update", restart)
    restart_macos_launchd_gateways(restarted, failed, 0, acknowledged_label=acknowledged, self_restart_pending=pending)
    assert calls == ([label] if route in ("restart", "failed") else [])
    assert restarted == ([label] if route in ("restart", "acknowledged") else [])
    assert failed == ([label] if route == "failed" else [])
