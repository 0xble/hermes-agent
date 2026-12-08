"""Named Camofox account routing and task identity binding."""

import hashlib
import json
import re
import uuid
from unittest.mock import MagicMock, patch

import pytest


def _response(data=None):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = data or {"tabId": "tab-1", "url": "https://example.com"}
    response.raise_for_status.return_value = None
    return response


@pytest.fixture(autouse=True)
def _clear_sessions(monkeypatch):
    import tools.browser_camofox as camofox

    original_get = camofox._get

    def get(path, *args, **kwargs):
        if path == "/browser/identities":
            return {"identities": [{"alias": alias, "userId": "hermes_camofox_" + hashlib.sha256(alias.encode()).hexdigest()[:24]}
                                   for alias in ("brianle", "lpg", "meridian")]}
        return original_get(path, *args, **kwargs)

    monkeypatch.setattr(camofox, "_get", get)
    with camofox._sessions_lock:
        camofox._sessions.clear()
    yield
    with camofox._sessions_lock:
        camofox._sessions.clear()


def test_account_identities_are_stable_and_isolated(tmp_path, monkeypatch):
    from tools.browser_camofox_state import get_camofox_account_identity
    import tools.browser_camofox_state as state

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with patch.object(state, "get_hermes_home", return_value=tmp_path):
        brian = get_camofox_account_identity("brianle", "task-1")
        brian_again = get_camofox_account_identity("brianle", "task-1")
        lpg = get_camofox_account_identity("lpg", "task-1")
    assert brian == brian_again
    assert re.fullmatch(r"hermes_camofox_[0-9a-f]{24}", brian["user_id"])
    assert brian["user_id"] == "hermes_camofox_" + hashlib.sha256(
        b"brianle"
    ).hexdigest()[:24]
    assert brian["user_id"] != lpg["user_id"]
    assert brian["session_key"] != lpg["session_key"]
    assert brian["session_key"] == "brianle_" + uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"camofox-account-session:{tmp_path / 'browser_auth' / 'camofox'}:brianle:task-1"
    ).hex[:16]


def test_account_identity_is_shared_but_task_keys_are_scoped_to_hermes_home(tmp_path, monkeypatch):
    from tools.browser_camofox_state import get_camofox_account_identity
    import tools.browser_camofox_state as state

    with patch.object(state, "get_hermes_home", return_value=tmp_path / "one"):
        first = get_camofox_account_identity("brianle", "task")
    with patch.object(state, "get_hermes_home", return_value=tmp_path / "two"):
        second = get_camofox_account_identity("brianle", "task")
    assert first["user_id"] == second["user_id"]
    assert first["session_key"] != second["session_key"]
    assert re.fullmatch(r"hermes_camofox_[0-9a-f]{24}", second["user_id"])


def test_aliases_select_distinct_sessions_and_echo_only_alias(tmp_path, monkeypatch):
    from tools.browser_camofox import camofox_navigate, _get_session

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    with patch("tools.browser_camofox.requests.post", return_value=_response()) as post:
        brian = json.loads(camofox_navigate("https://example.com", task_id="t-brian", account="brianle"))
        lpg = json.loads(camofox_navigate("https://example.com", task_id="t-lpg", account="lpg"))
    assert brian["account"] == "brianle"
    assert lpg["account"] == "lpg"
    assert _get_session("t-brian")["user_id"] != _get_session("t-lpg")["user_id"]
    # The raw identity is sent to Camofox but never returned to the model.
    assert "user_id" not in brian
    bodies = [call.kwargs["json"] for call in post.call_args_list if "userId" in call.kwargs["json"]]
    assert bodies[0]["userId"] == bodies[1]["userId"]
    assert bodies[2]["userId"] == bodies[3]["userId"]
    assert bodies[0]["userId"] != bodies[2]["userId"]


def test_navigation_title_lookup_uses_bound_named_account_and_exact_tab(tmp_path, monkeypatch):
    from tools.browser_camofox import camofox_navigate

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    seen = []

    def post(url, **kwargs):
        if url.endswith("/tabs"):
            tab = "tab-brian" if not seen else "tab-lpg"
            seen.append(kwargs["json"]["userId"])
            return _response({"tabId": tab, "url": "https://example.com"})
        return _response({"ok": True, "url": "https://example.com"})

    def get(url, **kwargs):
        user_id = kwargs["params"]["userId"]
        assert url.endswith("/tabs")
        title = "Brian title" if user_id == seen[0] else "LPG title"
        tab = "tab-brian" if user_id == seen[0] else "tab-lpg"
        return _response({"tabs": [{"tabId": "unrelated", "title": "Wrong title"},
                                   {"tabId": tab, "title": title}]})

    with (patch("tools.browser_camofox.requests.post", side_effect=post),
          patch("tools.browser_camofox.requests.get", side_effect=get) as lookup,
          patch("tools.browser_camofox.get_vnc_url", return_value=None),
          patch("tools.browser_camofox._fetch_snapshot", return_value=("", 0))):
        brian = json.loads(camofox_navigate("https://example.com", task_id="named-a", account="brianle"))
        lpg = json.loads(camofox_navigate("https://example.com", task_id="named-b", account="lpg"))

    assert brian["title"] == "Brian title"
    assert lpg["title"] == "LPG title"
    assert seen[0] != seen[1]
    # Each navigation lists only its own account's tabs: once to look for an adoptable tab
    # (none here: the listed tabs belong to other tasks), once for the title.
    assert [call.kwargs["params"]["userId"] for call in lookup.call_args_list] == [
        seen[0], seen[0], seen[1], seen[1]]


def test_unknown_alias_is_refused_without_http(tmp_path, monkeypatch):
    from tools.browser_camofox import camofox_navigate

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    with patch("tools.browser_camofox.requests.post") as post:
        result = json.loads(camofox_navigate("https://example.com", task_id="bad", account="personal"))
    assert result["success"] is False
    assert "brianle" in result["error"]
    assert "personal" in result["error"]
    post.assert_not_called()


def test_account_cannot_change_after_task_binding(tmp_path, monkeypatch):
    from tools.browser_camofox import camofox_navigate

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    with patch("tools.browser_camofox.requests.post", return_value=_response()):
        first = json.loads(camofox_navigate("https://example.com", task_id="same", account="brianle"))
        second = json.loads(camofox_navigate("https://example.com", task_id="same", account="meridian"))
    assert first["success"] is True
    assert second["success"] is False
    assert "already bound" in second["error"]


def test_named_account_close_drops_local_handle_without_deleting_profile(tmp_path, monkeypatch):
    from tools.browser_camofox import camofox_close, camofox_navigate

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    with (
        patch("tools.browser_camofox.requests.post", return_value=_response()),
        patch("tools.browser_camofox.requests.delete") as delete,
    ):
        camofox_navigate("https://example.com", task_id="persistent", account="brianle")
        result = json.loads(camofox_close(task_id="persistent"))
    assert result == {"success": True, "closed": True}
    delete.assert_called_once()
    assert "/tabs/" in delete.call_args.args[0]
    assert "/sessions/" not in delete.call_args.args[0]


def test_account_schema_is_gated_to_camofox(monkeypatch):
    from tools import browser_tool

    with patch.object(browser_tool, "_is_camofox_mode", return_value=False):
        assert "account" not in browser_tool._camofox_account_schema_override().get("parameters", {}).get("properties", {})
    with patch.object(browser_tool, "_is_camofox_mode", return_value=True):
        schema = browser_tool._camofox_account_schema_override()
    assert schema["parameters"]["properties"]["account"]["enum"] == ["brianle", "lpg", "meridian"]


def test_company_profile_narrows_advertised_aliases(tmp_path, monkeypatch):
    """A shared company agent must not advertise another owner's alias.

    ``browser.camofox.accounts`` scopes the operator aliases per profile; a Meridian host
    offering ``brianle`` would let one turn open a session under the wrong identity.
    """
    import tools.browser_camofox_state as state
    from tools import browser_tool
    from tools.browser_camofox import _resolve_account

    monkeypatch.setattr(state, "load_config", None, raising=False)
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda *a, **k: {"browser": {"camofox": {"accounts": ["meridian"]}}},
    )
    assert state.get_camofox_account_aliases() == ("meridian",)
    assert _resolve_account("meridian") == "meridian"
    with pytest.raises(ValueError) as exc:
        _resolve_account("brianle")
    assert "meridian" in str(exc.value)
    with patch.object(browser_tool, "_is_camofox_mode", return_value=True):
        schema = browser_tool._camofox_account_schema_override()
    assert schema["parameters"]["properties"]["account"]["enum"] == ["meridian"]


def test_config_cannot_reintroduce_the_legacy_personal_alias(monkeypatch):
    """The replacement is a hard cutover from ``personal`` to ``brianle``, with no fallback."""
    import tools.browser_camofox_state as state

    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda *a, **k: {"browser": {"camofox": {"accounts": ["personal", "brianle"]}}},
    )
    assert state.get_camofox_account_aliases() == ("brianle",)


@pytest.mark.parametrize("bad", [[], ["  "], "brianle", None, [123]])
def test_malformed_alias_config_falls_back_to_defaults(monkeypatch, bad):
    """A profile is never left with no browser identity by a malformed list."""
    import tools.browser_camofox_state as state

    monkeypatch.setattr("hermes_cli.config.load_config",
                        lambda *a, **k: {"browser": {"camofox": {"accounts": bad}}})
    assert state.get_camofox_account_aliases() == state.CAMOFOX_ACCOUNT_ALIASES


def test_configured_aliases_keep_distinct_stable_identities(tmp_path, monkeypatch):
    """Narrowing the alias list must not change an existing alias's derived identity."""
    import tools.browser_camofox_state as state

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with patch.object(state, "get_hermes_home", return_value=tmp_path):
        monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: {})
        default_identity = state.get_camofox_account_identity("meridian", "t1")
        monkeypatch.setattr("hermes_cli.config.load_config",
                            lambda *a, **k: {"browser": {"camofox": {"accounts": ["meridian"]}}})
        narrowed_identity = state.get_camofox_account_identity("meridian", "t1")
    assert default_identity == narrowed_identity


def test_handoff_adopts_tab_for_followup_tools(tmp_path, monkeypatch):
    from tools import browser_tool
    from tools import browser_camofox as camofox
    from tools.registry import registry
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    monkeypatch.setattr(browser_tool, "_is_camofox_mode", lambda: True)
    monkeypatch.setattr(camofox, "get_vnc_url", lambda: None)
    seen = []

    def request(url, **kw):
        seen.append((url, kw))
        if url.endswith("/open"):
            return _response({"ok": True, "focused": True, "tabId": "visible-tab", "restarted": True})
        if url.endswith("/navigate"):
            return _response({"url": "https://example.com", "title": "Example"})
        if url.endswith("/click"):
            return _response({"url": "https://example.com"})
        raise AssertionError(url)

    with patch("tools.browser_camofox.requests.post", side_effect=request), patch(
            "tools.browser_camofox.requests.get", return_value=_response({"snapshot": "- button [e1]", "refsCount": 1})) as get:
        # Exercise the registered handler, not just the backend function.
        raw_handoff = registry.dispatch("browser_handoff", {"account": "brianle"}, task_id="t")
        handoff = json.loads(raw_handoff) if isinstance(raw_handoff, str) else raw_handoff
        assert handoff == {
            "success": True,
            "account": "brianle",
            "focused": True,
            "tabId": "visible-tab",
            "userView": "frontmost",
            "restarted": True,
        }
        assert json.loads(browser_tool.browser_snapshot(task_id="t"))["success"] is True
        assert json.loads(browser_tool.browser_click("@e1", task_id="t"))["success"] is True
        assert json.loads(browser_tool.browser_navigate("https://example.com", task_id="t"))["success"] is True
    assert seen[0][0].endswith(f"/browser/identities/{camofox._get_session('t')['user_id']}/open")
    assert seen[0][1]["headers"] == camofox._auth_headers()
    assert seen[0][1]["timeout"] == max(camofox._get_command_timeout(), 90)
    assert seen[1][0].endswith("/tabs/visible-tab/click")
    assert seen[2][0].endswith("/tabs/visible-tab/navigate")
    assert get.call_args_list[0].args[0].endswith("/tabs/visible-tab/snapshot")
    assert camofox._get_session("t")["user_id"] not in json.dumps(handoff)
    assert camofox._get_session("t")["tab_id"] == "visible-tab"


def test_handoff_reports_replaced_prior_tab_and_preserves_restart_flag(tmp_path, monkeypatch):
    from tools import browser_camofox as camofox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    session = camofox._get_session("replace", "brianle")
    session["tab_id"] = "old-tab"
    with patch("tools.browser_camofox.requests.post", return_value=_response({
        "ok": True, "focused": True, "tabId": "new-tab", "restarted": False,
    })) as post:
        result = json.loads(camofox.camofox_handoff("brianle", "replace"))
    assert result["replacedTab"] is True
    assert result["restarted"] is False
    assert session["tab_id"] == "new-tab"
    assert post.call_args.kwargs["json"] == {"tabId": "old-tab"}


def test_handoff_busy_identity_leaves_tab_unchanged(tmp_path, monkeypatch):
    import requests
    from tools import browser_camofox as camofox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    session = camofox._get_session("busy", "brianle")
    session["tab_id"] = "existing-tab"
    response = _response({"error": "identity busy"})
    response.status_code = 409
    response.raise_for_status.side_effect = requests.HTTPError("409 identity busy", response=response)
    with patch("tools.browser_camofox.requests.post", return_value=response):
        result = json.loads(camofox.camofox_handoff("brianle", "busy"))
    assert result["success"] is False
    assert "currently busy" in result["error"].lower()
    assert "no task tab binding was changed" in result["error"].lower()
    assert "wait for it to finish" not in result["error"].lower()
    assert session["tab_id"] == "existing-tab"


def test_handoff_not_configured_does_not_adopt_tab(tmp_path, monkeypatch):
    import requests
    from tools import browser_camofox as camofox

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    response = _response({"error": "Shared identity not configured"})
    response.status_code = 404
    response.raise_for_status.side_effect = requests.HTTPError("404 shared_visible_01", response=response)
    with patch("tools.browser_camofox.requests.post", return_value=response):
        result = json.loads(camofox.camofox_handoff("brianle", "t"))
    assert result["success"] is False
    assert "shared visible identity on the Camofox server" in result["error"]
    assert "shared_visible_01" not in json.dumps(result)
    assert camofox._get_session("t")["tab_id"] is None


@pytest.mark.parametrize("released", [True, False])
def test_release_clears_stale_tab_and_preserves_account_binding(tmp_path, monkeypatch, released):
    from tools import browser_camofox as camofox, browser_tool
    from tools.registry import registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    monkeypatch.setattr(browser_tool, "_is_camofox_mode", lambda: True)
    monkeypatch.setattr(camofox, "_get_command_timeout", lambda: 120)
    session = camofox._get_session("release", "brianle")
    session["tab_id"] = "visible-tab"
    user_id = session["user_id"]
    with patch("tools.browser_camofox.requests.post", return_value=_response({
        "ok": True, "released": released, "userId": user_id,
    })) as post:
        raw = registry.dispatch("browser_handoff", {"account": "brianle", "release": True}, task_id="release")
    result = json.loads(raw) if isinstance(raw, str) else raw
    assert result == {"success": True, "account": "brianle", "released": released}
    assert user_id not in json.dumps(result)
    assert post.call_args.args[0].endswith(f"/browser/identities/{user_id}/release")
    assert post.call_args.kwargs["json"] == {"tabId": "visible-tab"}
    assert post.call_args.kwargs["timeout"] == 120
    assert session["tab_id"] == "visible-tab"
    assert camofox._get_session("release", "brianle") is session


def test_release_busy_leaves_tab_unchanged_and_requests_retry(tmp_path, monkeypatch):
    import requests
    from tools import browser_camofox as camofox, browser_tool
    from tools.registry import registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    monkeypatch.setattr(browser_tool, "_is_camofox_mode", lambda: True)
    session = camofox._get_session("busy-release", "brianle")
    session["tab_id"] = "visible-tab"
    response = _response({"error": "identity busy"})
    response.status_code = 409
    response.raise_for_status.side_effect = requests.HTTPError("409 identity busy", response=response)
    with patch("tools.browser_camofox.requests.post", return_value=response):
        raw = registry.dispatch("browser_handoff", {"account": "brianle", "release": True}, task_id="busy-release")
    result = json.loads(raw) if isinstance(raw, str) else raw
    assert result["success"] is False
    assert "currently busy" in result["error"].lower()
    assert "no task tab binding was changed" in result["error"].lower()
    assert "wait for it to finish" not in result["error"].lower()
    assert "retry the release" in result["error"].lower()
    assert session["user_id"] not in json.dumps(result)
    assert session["tab_id"] == "visible-tab"


def test_handoff_gated_to_camofox_and_refuses_switch(tmp_path, monkeypatch):
    from tools import browser_tool, browser_camofox as camofox
    from tools.registry import registry
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("CAMOFOX_URL", "http://localhost:9377")
    assert "browser_handoff" in {entry.name for entry in registry.get_all_entries()}
    with patch.object(browser_tool, "_is_camofox_mode", return_value=False):
        assert json.loads(browser_tool.browser_handoff("brianle", "t"))["success"] is False
    with patch.object(browser_tool, "_is_camofox_mode", return_value=True), patch(
            "tools.browser_camofox.requests.post", return_value=_response({
                "ok": True, "focused": True, "tabId": "visible-tab"})) as post:
        first = json.loads(browser_tool.browser_handoff("brianle", "t"))
        second = json.loads(browser_tool.browser_handoff("meridian", "t"))
    assert first["success"] is True
    assert second["success"] is False
    assert "already bound" in second["error"]
    assert post.call_count == 1
    assert camofox._get_session("t")["tab_id"] == "visible-tab"


_MAC = "http://127.0.0.1:19477"
_VPS = "http://127.0.0.1:9377"


def _servers_config(monkeypatch, servers):
    monkeypatch.setattr("hermes_cli.config.load_config", lambda *a, **k: {
        "browser": {"camofox": {"accounts": ["lpg", "lpg-home"], "servers": servers}}})


def test_dedicated_server_alias_resolves_remote_account_and_key_env(monkeypatch):
    import tools.browser_camofox_state as state

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC + "/", "account": "lpg"}})
    entry = state.get_camofox_account_server("lpg-home")
    assert entry == {"url": _MAC, "account": "lpg", "key_env": "CAMOFOX_API_KEY_LPG_HOME"}
    assert state.get_camofox_account_server("lpg") is None
    assert state.get_camofox_server_key_env(_MAC) == "CAMOFOX_API_KEY_LPG_HOME"
    assert state.get_camofox_server_key_env(_VPS) is None


def test_malformed_server_url_fails_closed(monkeypatch):
    import tools.browser_camofox_state as state

    _servers_config(monkeypatch, {"lpg-home": {"url": "not a url"}})
    with pytest.raises(ValueError, match="invalid server URL"):
        state.get_camofox_account_server("lpg-home")


_OTHER = "http://100.64.0.9:19577"


@pytest.mark.parametrize("servers", [
    {"lpg-home": {"url": _MAC, "api_key_env": "CAMOFOX_API_KEY_SHARED"},
     "lpg-other": {"url": _OTHER, "api_key_env": "CAMOFOX_API_KEY_SHARED"}},
    {"lpg-home": {"url": _MAC}, "lpg_home": {"url": _OTHER}},
])
def test_one_key_env_on_two_servers_fails_closed_for_both(monkeypatch, servers):
    import tools.browser_camofox as camofox
    import tools.browser_camofox_state as state

    _servers_config(monkeypatch, servers)
    monkeypatch.setattr(camofox, "get_secret", lambda name, default="": "shared-key")
    for alias in servers:
        with pytest.raises(ValueError, match="invalid server URL or key configuration"):
            state.get_camofox_account_server(alias)
    for url in (_MAC, _OTHER):
        with pytest.raises(ValueError, match="no longer has a dedicated key"):
            camofox._auth_headers(url)


def test_aliases_on_one_server_may_share_its_key_env(monkeypatch):
    import tools.browser_camofox_state as state

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC, "api_key_env": "CAMOFOX_API_KEY_MAC"},
                                  "lpg-mac2": {"url": _MAC + "/", "api_key_env": "CAMOFOX_API_KEY_MAC"}})
    entry = state.get_camofox_account_server("lpg-mac2")
    assert entry is not None and entry["url"] == _MAC
    assert state.get_camofox_server_key_env(_MAC) == "CAMOFOX_API_KEY_MAC"


def test_dedicated_server_uses_only_its_own_key(monkeypatch):
    import tools.browser_camofox as camofox

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC, "account": "lpg"}})
    secrets = {"CAMOFOX_API_KEY": "vps-key", "CAMOFOX_API_KEY_LPG_HOME": "mac-key", "CAMOFOX_URL": _VPS}
    monkeypatch.setattr(camofox, "get_secret", lambda name, default="": secrets.get(name, default))
    assert camofox._auth_headers(_MAC) == {"Authorization": "Bearer mac-key"}
    assert camofox._auth_headers(_VPS) == {"Authorization": "Bearer vps-key"}
    secrets.pop("CAMOFOX_API_KEY_LPG_HOME")
    assert camofox._auth_headers(_MAC) == {}  # never falls back to the VPS key


def test_unreachable_mac_fails_closed_without_touching_vps(monkeypatch):
    import tools.browser_camofox as camofox
    import requests

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC, "account": "lpg"}})
    monkeypatch.setenv("CAMOFOX_URL", _VPS)
    monkeypatch.delenv("HERMES_HOME", raising=False)
    hosts = []

    def get(url, **kw):
        hosts.append(url)
        raise requests.ConnectionError("mac down")

    monkeypatch.setattr(camofox, "_get", lambda path, *a, server=None, **k: get((server or camofox.get_camofox_url()) + path))
    out = json.loads(camofox.camofox_navigate("https://example.com", task_id="t-mac", account="lpg-home"))
    assert out["success"] is False
    assert "does not fall back" in out["error"]
    assert hosts and all(h.startswith(_MAC) for h in hosts)


def test_default_and_dedicated_requests_hit_their_own_servers(monkeypatch):
    import tools.browser_camofox as camofox

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC, "account": "lpg"}})
    monkeypatch.setenv("CAMOFOX_URL", _VPS)
    urls = []

    def post(url, **kw):
        urls.append(url)
        return _response({"tabId": "tab-1", "url": "https://example.com"})

    with patch("tools.browser_camofox.requests.post", side_effect=post):
        json.loads(camofox.camofox_navigate("https://example.com", task_id="t-mac", account="lpg-home"))
        json.loads(camofox.camofox_navigate("https://example.com", task_id="t-vps", account="lpg"))
    assert any(u.startswith(_MAC) for u in urls)
    assert any(u.startswith(_VPS) for u in urls)
    assert camofox._sessions["t-mac"]["server"] == _MAC
    assert camofox._sessions["t-vps"]["server"] is None


@pytest.mark.parametrize("entry", [None, [], {"url": "http://host:65536"},
                                    {"url": _MAC, "api_key_env": "CAMOFOX_API_KEY"}])
def test_invalid_dedicated_alias_entry_never_requests_default(monkeypatch, entry):
    from tools import browser_camofox as camofox

    _servers_config(monkeypatch, {"lpg-home": entry})
    with patch.object(camofox, "_request") as request:
        result = json.loads(camofox.camofox_navigate("https://example.com", task_id="t-mac", account="lpg-home"))
    assert result["success"] is False
    request.assert_not_called()


def test_unreadable_server_config_never_requests_default(monkeypatch):
    from hermes_cli.config_read_errors import FailedConfigRead
    from tools import browser_camofox as camofox

    fallback = FailedConfigRead(error=OSError("unreadable browser config"))
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: fallback)
    with patch.object(camofox, "_request") as request:
        result = json.loads(camofox.camofox_navigate("https://example.com", task_id="t-mac", account="lpg"))
    assert result["success"] is False
    assert "Cannot read Camofox server configuration" in result["error"]
    request.assert_not_called()


def test_dedicated_requests_reject_api_redirects(monkeypatch):
    import requests
    from tools import browser_camofox as camofox

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC}})
    monkeypatch.setenv("CAMOFOX_URL", _VPS)
    response = _response()
    response.status_code = 307
    with patch.object(camofox.requests, "get", return_value=response) as get:
        with pytest.raises(requests.HTTPError, match="redirected"):
            camofox._get("/tabs", server=_MAC)
    get.assert_called_once()
    assert get.call_args.kwargs["allow_redirects"] is False
    assert get.call_args.args == (_MAC + "/tabs",)


def test_explicit_account_never_calls_other_backends(monkeypatch):
    from tools import browser_tool

    monkeypatch.setattr(browser_tool._task_cdp, "use_camofox", lambda _task_id: False)
    result = json.loads(browser_tool.browser_navigate("https://example.com", account="lpg-home"))
    assert "No other browser was used" in result["error"]


def test_refused_switch_never_contacts_the_requested_accounts_server(monkeypatch):
    import tools.browser_camofox as camofox

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC, "account": "lpg"}})
    monkeypatch.setenv("CAMOFOX_URL", _VPS)
    hosts = []

    def post(url, **kw):
        hosts.append(url)
        return _response({"tabId": "tab-mac", "url": "https://example.com"})

    with patch("tools.browser_camofox.requests.post", side_effect=post):
        first = json.loads(camofox.camofox_navigate("https://example.com", task_id="t", account="lpg-home"))
    assert first["success"] is True
    lookups = []
    original = camofox._get
    monkeypatch.setattr(camofox, "_get", lambda path, *a, server=None, **k: (
        lookups.append((server, path)), original(path, *a, server=server, **k))[1])
    with patch("tools.browser_camofox.requests.post") as post, \
            patch("tools.browser_camofox.requests.get") as get:
        second = json.loads(camofox.camofox_navigate("https://example.com", task_id="t", account="lpg"))
    assert second["success"] is False
    assert "already bound" in second["error"]
    assert lookups == []
    post.assert_not_called()
    get.assert_not_called()
    assert camofox._sessions["t"]["server"] == _MAC


def test_dedicated_health_probe_refuses_redirects_and_caches_vnc_per_server(monkeypatch):
    import tools.browser_camofox as camofox

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC, "account": "lpg"}})
    monkeypatch.setenv("CAMOFOX_URL", _VPS)
    monkeypatch.setattr(camofox, "get_hermes_home_override", lambda: None)
    monkeypatch.setattr(camofox, "_vnc_url", None)
    monkeypatch.setattr(camofox, "_vnc_url_checked", False)
    monkeypatch.setattr(camofox, "_vnc_url_by_camofox_url", {})
    ports = {_VPS: 5901, _MAC: 5902}
    calls = []

    def get(url, **kw):
        calls.append((url, kw.get("allow_redirects")))
        return _response({"vncPort": ports[url.removesuffix("/health")]})

    with patch("tools.browser_camofox.requests.get", side_effect=get):
        with camofox._on_server(None):
            assert camofox.get_vnc_url() == "http://127.0.0.1:5901"
        with camofox._on_server(_MAC):
            assert camofox.get_vnc_url() == "http://127.0.0.1:5902"
        with camofox._on_server(None):
            assert camofox.get_vnc_url() == "http://127.0.0.1:5901"
    assert (_MAC + "/health", False) in calls
    assert (_VPS + "/health", True) in calls

    redirect = _response()
    redirect.status_code = 307
    monkeypatch.setattr(camofox, "_vnc_url_by_camofox_url", {})
    with patch("tools.browser_camofox.requests.get", return_value=redirect):
        with camofox._on_server(_MAC):
            assert camofox.check_camofox_available() is False
            assert camofox.get_vnc_url() is None


def test_release_drops_dedicated_leases_under_their_own_server(monkeypatch):
    import tools.browser_camofox as camofox
    from tools import browser_camofox_leases as leases

    _servers_config(monkeypatch, {"lpg-home": {"url": _MAC, "account": "lpg"}})
    monkeypatch.setenv("CAMOFOX_URL", _VPS)
    released = []
    monkeypatch.setattr(leases, "release", lambda server, user_id, tab_id: released.append((server, tab_id)))
    with camofox._sessions_lock:
        camofox._sessions["t"] = {"user_id": "hermes_camofox_" + "a" * 24, "tab_id": "adopted", "session_key": "k",
                                  "task_id": "t", "managed": True, "account": "lpg-home", "server": _MAC}
    camofox.release_task_bindings({"t"})
    assert ("" + _MAC, "adopted") in released
    assert all(server == _MAC for server, _tab in released)
