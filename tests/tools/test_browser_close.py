"""Explicit Camofox tab closure through real registry dispatch and HTTP readback."""

from unittest.mock import patch

import pytest
import requests

from tests.tools.test_browser_camofox_tab_reuse import _dispatch

pytest_plugins = ["tests.tools.test_browser_camofox_tab_reuse"]  # the camofox fixture


def _open(c, task="owner", account=None):
    args = {"url": "https://example.com"}
    if account:
        args["account"] = account
    assert _dispatch("browser_navigate", args, task)["success"]
    return c.cf._sessions[task]["tab_id"]


@pytest.mark.parametrize("explicit", [False, True])
def test_close_only_requested_tab_and_read_back(camofox, explicit):
    c = camofox
    root = _open(c)
    session = c.cf._sessions["owner"]
    session["tab_id"] = None
    session["adopt_existing_tab"] = False
    second = c.cf._ensure_tab("owner", "https://example.com/second")["tab_id"]
    assert _dispatch("browser_tabs", {"tab_id": second}, "owner")["success"]
    target = root if explicit else second
    c.server.calls.clear()

    result = _dispatch("browser_close", {"tab_id": target} if explicit else {}, "owner")

    assert result.get("success") is True, result
    assert result["closed"] is True and result["tab_id"] == target
    assert [(method, path) for method, path, _ in c.server.calls] == [
        ("DELETE", f"/tabs/{target}"), ("GET", "/tabs")]
    assert {t["tabId"] for t in c.server.tabs[session["user_id"]]} == (
        {second} if explicit else {root})
    assert session["tab_id"] == (second if explicit else None)
    assert target not in c.cf._session_tab_ids(session)
    assert not any(key[3] == target for key in c.cf._owned_tabs)
    if not explicit:
        assert not _dispatch("browser_snapshot", {}, "owner")["success"]
        assert _dispatch("browser_tabs", {"tab_id": root}, "owner")["success"]
        assert _dispatch("browser_snapshot", {}, "owner")["success"]


@pytest.mark.parametrize("refusal", ["unbound", "sibling", "account", "unknown", "profile", "server",
                                     "adopted", "protected", "live_protection", "live_card_protection", "unreadable_protection", "lease", "shared_owner",
                                     "handoff_kept"])
def test_close_refuses_unowned_scope_without_mutation(camofox, monkeypatch, refusal, tmp_path, request):
    c = camofox
    target = _open(c, account="brianle" if refusal == "handoff_kept" else None)
    from tools import browser_camofox_leases as leases

    def sibling(account):
        _open(c, "sibling", "brianle" if account else None)
        return "sibling", {"tab_id": target}

    def handoff_kept():
        c.server.open_tab_ids.append(target)
        handoff = _dispatch("browser_handoff", {"account": "brianle"}, "owner")
        assert handoff["success"] is True and handoff["tabId"] == target, handoff
        record = next(record for key, record in c.cf._owned_tabs.items() if key[-1] == target)
        assert record.get("kept") is True
        assert record.get("session_key") != c.cf.SHARED_IDENTITY_GROUP
        assert not c.cf._handoffs_in_flight

    def live_card():
        from agent.redact import clear_vault_date_components, register_vault_card_component
        register_vault_card_component("exp_month", "07", tab="owner", origin="https://a.example.test")
        request.addfinalizer(lambda: clear_vault_date_components("owner"))

    # Each refusal's setup; a setup returning None keeps the owner's own call.
    setups = {
        "unbound": lambda: ("unbound", {}),
        "sibling": lambda: sibling(False),
        "account": lambda: sibling(True),
        "unknown": lambda: ("owner", {"tab_id": "unreserved"}),
        "profile": lambda: monkeypatch.setenv("HERMES_HOME", str(tmp_path / "different-profile")),
        "server": lambda: monkeypatch.setenv("CAMOFOX_URL", c.server.url + "/different-origin"),
        "adopted": c.cf._owned_tabs.clear,  # Merely bound, like an adopted user/shared tab.
        "protected": lambda: c.cf.quarantine_current_protected_tab("owner"),
        "live_protection": lambda: monkeypatch.setattr("agent.redact.has_vault_scoped_components", lambda task: True),
        "live_card_protection": live_card,
        "unreadable_protection": lambda: monkeypatch.setattr(c.cf, "_protected_tabs_on_disk", lambda: None),
        "lease": lambda: monkeypatch.setattr(leases, "claim", lambda *args: False),
        "shared_owner": lambda: c.cf._sessions.__setitem__(
            "sibling", dict(c.cf._sessions["owner"], task_id="sibling")),
        "handoff_kept": handoff_kept,
    }
    task, args = setups[refusal]() or ("owner", {})
    c.server.calls.clear()

    result = _dispatch("browser_close", args, task)

    assert result.get("success") is False, result
    assert not result.get("closed"), result
    assert not any(method == "DELETE" for method, _path, _query in c.server.calls)
    assert not c.server.calls
    assert c.cf._sessions["owner"]["tab_id"] == target
    if refusal == "handoff_kept":
        assert "shown to the user" in result["error"]
        released = _dispatch("browser_handoff", {"account": "brianle", "release": True}, "owner")
        assert released["success"] is True, released
        assert c.cf._sessions["owner"]["tab_id"] == target
        c.server.calls.clear()
        closed = _dispatch("browser_close", {}, "owner")
        assert closed.get("success") is True and closed.get("closed") is True, closed
        assert any(method == "DELETE" and target in path for method, path, _query in c.server.calls)
        assert not any(tab["tabId"] == target for tabs in c.server.tabs.values() for tab in tabs)


@pytest.mark.parametrize("failure", ["ignored_delete", "delete_error", "read_error", "malformed"])
def test_close_never_claims_unverified_absence_and_can_retry(camofox, failure):
    from tools import browser_camofox_leases as leases

    c = camofox
    target = _open(c)
    session = c.cf._sessions["owner"]
    request = c.cf._request

    def faulty(method, path, *args, **kwargs):
        if method == "delete" and failure in {"ignored_delete", "delete_error"}:
            if failure == "delete_error":
                raise requests.Timeout("DELETE timed out")
            response = requests.Response()
            response.status_code, response._content = 200, b'{"ok":true}'
            return response
        if method == "get" and path == "/tabs":
            if failure == "read_error":
                raise requests.ConnectionError("readback unavailable")
            if failure == "malformed":
                response = requests.Response()
                response.status_code, response._content = 200, b'{"tabs":[{}]}'
                return response
        return request(method, path, *args, **kwargs)

    with patch.object(c.cf, "_request", side_effect=faulty):
        result = _dispatch("browser_close", {}, "owner")
    assert result.get("success") is False, result
    assert not result.get("closed"), result
    assert session["tab_id"] == target
    assert any(key[3] == target for key in c.cf._owned_tabs)
    assert not c.cf._closing_tabs
    lease_key = c.server.url, session["user_id"], target
    assert lease_key in leases._handles or lease_key in leases._local_claims
    retried = _dispatch("browser_close", {}, "owner")
    assert retried.get("success") is True and retried["closed"], retried
    assert lease_key not in leases._handles and lease_key not in leases._local_claims


def test_delete_timeout_after_effect_is_verified(camofox):
    c = camofox
    target = _open(c)
    request = c.cf._request

    def timeout_after_delete(method, path, *args, **kwargs):
        response = request(method, path, *args, **kwargs)
        if method == "delete":
            raise requests.Timeout("response lost after deletion")
        return response

    with patch.object(c.cf, "_request", side_effect=timeout_after_delete):
        result = _dispatch("browser_close", {}, "owner")
    assert result.get("success") is True, result
    assert result["closed"] is True and result["tab_id"] == target
    assert c.cf._sessions["owner"]["tab_id"] is None


def test_close_does_not_expose_another_task_to_inflight_delete(camofox):
    c = camofox
    target = _open(c)
    request = c.cf._request

    def during_delete(method, path, *args, **kwargs):
        if method == "delete":
            assert not _dispatch("browser_snapshot", {}, "owner")["success"]
            assert _open(c, "sibling") != target
            assert not _dispatch("browser_close", {"tab_id": target}, "sibling")["success"]
        return request(method, path, *args, **kwargs)

    with patch.object(c.cf, "_request", side_effect=during_delete):
        result = _dispatch("browser_close", {}, "owner")
    assert result.get("success") is True and result["closed"], result


def test_close_pins_server_and_disables_redirects(camofox, monkeypatch):
    c = camofox
    monkeypatch.setenv("CAMOFOX_API_KEY", "original-test-key")
    _open(c)
    request = c.cf._request
    seen = []

    def change_server(method, path, *args, **kwargs):
        seen.append((method, kwargs["server"], kwargs["allow_redirects"], kwargs["pinned_headers"]))
        response = request(method, path, *args, **kwargs)
        if method == "delete":
            monkeypatch.setenv("CAMOFOX_URL", "https://other-server.invalid")
            monkeypatch.setenv("CAMOFOX_API_KEY", "replacement-test-key")
        return response

    with patch.object(c.cf, "_request", side_effect=change_server):
        result = _dispatch("browser_close", {}, "owner")
    assert result.get("success") is True and result["closed"], result
    headers = {"Authorization": "Bearer original-test-key"}
    assert seen == [("delete", c.server.url, False, headers), ("get", c.server.url, False, headers)]


def test_close_schema_toolset_and_backend_gate(camofox, monkeypatch):
    from tools.toolsets import _HERMES_CORE_TOOLS
    from tools.registry import registry

    assert "browser_close" in _HERMES_CORE_TOOLS
    entry = registry.get_entry("browser_close")
    assert entry is not None and entry.check_fn is not None
    assert entry.check_fn()
    assert entry.schema["parameters"]["required"] == []
    assert set(entry.schema["parameters"]["properties"]) == {"tab_id"}
    monkeypatch.setenv("BROWSER_CDP_URL", "http://127.0.0.1:9222")
    assert not entry.check_fn()
    camofox.server.calls.clear()
    result = _dispatch("browser_close", {}, "owner")
    assert result.get("success") is False and not result["closed"], result
    assert not camofox.server.calls
