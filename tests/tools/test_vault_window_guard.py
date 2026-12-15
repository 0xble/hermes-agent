"""Synthetic window inventory only. No real driver or vault."""
import json
from typing import Any, cast
from contextlib import nullcontext

import pytest

from tests.computer_use_fakes import NoopBackend
from tools.computer_use import tool


@pytest.mark.parametrize("action", tool._ACTIONS)
@pytest.mark.parametrize("app", ["1Password", "com.1password.1password", "1Password 8.app"])
def test_explicit_vault_before_start(monkeypatch, action, app):
    monkeypatch.setattr(tool, "_backend_for_call", lambda *_: pytest.fail("started driver"))
    result = json.loads(tool.handle_computer_use({"action": action, "app": app}))
    assert result["code"] == "vault_window" and "onepass" in result["error"]


@pytest.mark.parametrize("action", tool._ACTIONS)
def test_frontmost(monkeypatch, action):
    check(monkeypatch, {"action": action}, front=True)


@pytest.mark.parametrize("args", [
    {"action": "capture", "pid": 21, "window_id": 32, "app": "Editor"},
    {"action": "capture", "app": "screen"},
    {"action": "capture", "pid": 20, "window_id": 30},
    {"action": "type", "text": "synthetic"}, {"action": "set_value", "value": "synthetic"},
])
def test_indirect_target(monkeypatch, args):
    check(monkeypatch, args, front=False)


def check(monkeypatch, args, *, front):
    from tools.bot_desktop import runtime
    backend = NoopBackend()
    backend._last_app = "Editor" if front else "1Password"
    rows = [{"app_name": "1Password", "pid": 21, "window_id": 32}]
    if not front:
        rows.insert(0, {"app_name": "Editor", "pid": 1, "window_id": 2})
    backend.list_windows = lambda: rows
    monkeypatch.setattr(runtime, "ensure_started_for_tool", lambda: None)
    monkeypatch.setattr(tool, "_request_approval", lambda *_: None)
    monkeypatch.setattr(tool, "_backend_for_call", lambda *_: nullcontext(backend))
    assert json.loads(tool.handle_computer_use(args))["code"] == "vault_window"
    assert not backend.calls

class TestCaptureAfterExactTarget:
    @pytest.mark.parametrize("owner", ["Qt6Application", "1Password"])
    def test_followup_capture_reuses_exact_window_identity(self, owner):
        from tools.computer_use.backend import ActionResult, CaptureResult
        from tools.computer_use.tool import _maybe_follow_capture

        class GenericWindowBackend:
            def list_windows(self):
                return [{"app_name": owner, **self._last_target}]

            _last_app = "Qt6Application"
            _last_target = {"pid": 7675, "window_id": 42}

            def __init__(self):
                self.capture_calls = []

            def capture(self, mode="som", app=None, pid=None, window_id=None):
                self.capture_calls.append({
                    "mode": mode, "app": app, "pid": pid, "window_id": window_id,
                })
                return CaptureResult(
                    mode=mode, width=0, height=0, png_b64=None,
                    elements=[], app="Qt6Application", window_title="FreeCAD",
                )

        backend = GenericWindowBackend()
        _maybe_follow_capture(cast(Any, backend), ActionResult(ok=True, action="click"), True)

        if owner == "1Password":
            assert not backend.capture_calls
            return
        assert backend.capture_calls == [{
            "mode": "som", "app": None, "pid": 7675, "window_id": 42,
        }]

@pytest.fixture
def desktop(monkeypatch):
    from tools.bot_desktop import runtime
    backend = NoopBackend()
    backend.list_windows = lambda: [{"app_name": "Editor", "z_index": 1}]
    monkeypatch.setattr(runtime, "ensure_started_for_tool", lambda: None)
    monkeypatch.setattr(tool, "_request_approval", lambda *_: None)
    monkeypatch.setattr(tool, "_backend_for_call", lambda *_: nullcontext(backend))
    return backend


@pytest.mark.parametrize("owner", ["", "1Password"])
def test_tied_or_unknown(desktop, owner):
    desktop.list_windows = lambda: [{"app_name": "Editor", "z_index": 1}, {"app_name": owner, "z_index": 1}]
    for args in [{"action": "capture", "app": "screen"}, {"action": "key", "keys": "a"}]:
        assert json.loads(tool.handle_computer_use(args))["code"] == "vault_window"
    assert not desktop.calls


def test_placeholder(desktop):
    tool.handle_computer_use({"action": "capture", "app": "Editor", "pid": 0, "window_id": -1})
    assert desktop.calls[0][0] == "capture"


@pytest.mark.parametrize("action", ["capture", "click"])
def test_enrollment_before_vision(desktop, monkeypatch, action):
    from tools.computer_use.backend import CaptureResult, UIElement
    desktop.capture = lambda **kw: CaptureResult("som", 900, 600, "AAAA", [
        UIElement(1, "label", "Setup key"), UIElement(2, "field", "ABCDEFGH234567AB")])
    monkeypatch.setattr(tool, "_capture_view", lambda *_: pytest.fail("cached or routed frame"))
    result = tool.handle_computer_use({"action": action, "coordinate": [2, 2], "capture_after": True})
    assert "ABCDEFGH" not in result and "enrollment" in result

def test_takeover_during_inventory(desktop, monkeypatch):
    from types import SimpleNamespace
    from tools.bot_desktop import lease
    state = SimpleNamespace(epoch=1)
    monkeypatch.setattr(lease, "assert_agent_may_act", lambda: SimpleNamespace(epoch=1))
    monkeypatch.setattr(lease, "get", lambda: state)

    def inventory():
        state.epoch += 1
        return [{"app_name": "Editor"}]

    desktop.list_windows = inventory
    result = tool.handle_computer_use({"action": "click", "coordinate": [2, 2]})
    assert json.loads(result)["code"] == "human_has_control"
    assert not desktop.calls

def test_nameless_resolved_target():
    from tools.computer_use.cua_backend import CuaDriverBackend
    from tools.computer_use.vault_guard import VaultWindowError

    backend = object.__new__(CuaDriverBackend)
    with pytest.raises(VaultWindowError):
        backend._set_active_target({"pid": 1, "window_id": 2, "app_name": "", "title": "1Password"})
    assert backend._active_pid is None


@pytest.mark.parametrize('action', ['capture', 'click', 'focus_app'])
def test_unknown_inventory(desktop, action):
    desktop.list_windows = lambda: []
    result = tool.handle_computer_use({'action': action, 'app': 'Editor', 'coordinate': [2, 2]})
    assert json.loads(result)['code'] == 'vault_window' and not desktop.calls


@pytest.mark.parametrize('action', ['capture', 'click'])
@pytest.mark.parametrize('label', ['Setup key', 'Scan with your authenticator', '2FA', 'TOTP'])
def test_qr_label_only(desktop, action, monkeypatch, label):
    from tools.computer_use.backend import CaptureResult, UIElement
    desktop.capture = lambda **kw: CaptureResult('som', 900, 600, 'AAAA', [
        UIElement(1, 'label', label), UIElement(2, 'label', 'Scan QR code')])
    monkeypatch.setattr(tool, '_capture_view', lambda *_: pytest.fail('exposed QR'))
    assert 'enrollment' in tool.handle_computer_use({'action': action, 'coordinate': [2, 2], 'capture_after': True})


@pytest.mark.parametrize('elements', [
    [{'label': 'Setup key'}],
    [{'label': '2FA', 'metadata': '.' * 200}, {'label': 'Scan QR code'}],
    'Scan QR code\n# 2FA',
])
def test_vision_tree_before_discard(monkeypatch, elements):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(capabilities_discovered=True, _has_tool=lambda _: False), raising=False)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: {
        'images': ['AAAA'], 'structuredContent': {'elements': elements}})
    assert _vision(monkeypatch, backend) is None


def test_followup_inventory_fence(desktop):
    from tools.computer_use.backend import ActionResult
    def takeover():
        raise RuntimeError('lost lease')
    tool._maybe_follow_capture(desktop, ActionResult(ok=True, action='click'), True, takeover)
    assert not desktop.calls

def test_image_only_screenshot_lane(monkeypatch):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(capabilities_discovered=True, _has_tool=lambda _: True), raising=False)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    monkeypatch.setattr(backend, '_active_window_id', 2, raising=False)
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    calls = {'screenshot': {'images': ['AAAA']},
             'get_window_state': {'structuredContent': {'elements': [{'label': '2FA'}, {'label': 'Scan QR code'}]}}}
    monkeypatch.setattr(backend, '_call_capture_tool', lambda name, _args: calls[name])
    assert _vision(monkeypatch, backend) is None


def test_discovery_title_before_pixels(monkeypatch):
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_resolve_capture_windows', lambda *a: [
        {'app_name': 'Browser', 'pid': 1, 'window_id': 2, 'title': '2FA setup \u2014 Scan QR code', 'z_index': 1, 'off_screen': False}])
    monkeypatch.setattr(backend, '_capture_vision', lambda: pytest.fail('captured pixels'))
    cap = backend.capture(mode='vision')
    assert cap.png_b64 is None and 'enrollment' in cap.window_title


@pytest.mark.parametrize('action', ['capture', 'click'])
def test_query_label_frame(desktop, action, monkeypatch):
    from tools.computer_use.backend import CaptureResult, UIElement
    desktop.capture = lambda **kw: CaptureResult('som', 900, 600, 'AAAA', [
        UIElement(1, 'link', 'https://example.test/setup?secret=x9_opaque')])
    monkeypatch.setattr(tool, '_capture_view', lambda *_: pytest.fail('exposed frame'))
    result = tool.handle_computer_use({'action': action, 'coordinate': [2, 2], 'capture_after': True})
    assert 'x9_opaque' not in result and 'enrollment' in result


def test_followup_vault_refusal_reported():
    from tools.computer_use.backend import ActionResult

    class Backend:
        _last_app = 'Editor'
        _last_target = {'pid': 1, 'window_id': 2}

        def list_windows(self):
            return [{'app_name': '1Password', 'pid': 1, 'window_id': 2}]

    result = json.loads(tool._maybe_follow_capture(cast(Any, Backend()), ActionResult(ok=True, action='click'), True))
    assert result['ok'] is True and result['capture_after']['code'] == 'vault_window'
    assert 'onepass' in result['capture_after']['error']


def _vision_backend(monkeypatch, calls):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(capabilities_discovered=True, _has_tool=lambda _: True), raising=False)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    monkeypatch.setattr(backend, '_active_window_id', 2, raising=False)
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda name, _args: calls[name])
    return backend


@pytest.mark.parametrize('gws', [
    {'structuredContent': {'elements': [{'label': '2FA'}, {'label': 'Scan QR code'}]}},
    {}, {'images': ['AAAA']}, {'data': 'ok'},
])
def test_screenshot_status_text_is_not_evidence(monkeypatch, gws):
    backend = _vision_backend(monkeypatch, {'screenshot': {'images': ['AAAA'], 'data': 'Screenshot captured'},
                                            'get_window_state': gws})
    assert _vision(monkeypatch, backend) is None


def test_screenshot_released_with_clean_labels(monkeypatch):
    backend = _vision_backend(monkeypatch, {'screenshot': {'images': ['AAAA'], 'data': 'Screenshot captured'},
                                            'get_window_state': {'structuredContent': {'elements': [{'label': 'Save'}]}}})
    assert _vision(monkeypatch, backend) == 'AAAA'


def _full_screen_backend(monkeypatch, titles, out=None):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_session', SimpleNamespace(call_tool=lambda *a, **k: {}), raising=False)
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: out or {'images': ['AAAA']})
    monkeypatch.setattr(backend, 'list_windows', lambda: [
        {'app_name': 'Browser', 'pid': 1, 'window_id': 2, 'title': t, 'z_index': 1, 'off_screen': False} for t in titles])
    return backend


def test_full_screen_classifies_window_titles(monkeypatch):
    cap = _full_screen_backend(monkeypatch, ['Docs', '2FA setup \u2014 Scan QR code']).capture(mode='vision', app='screen')
    assert cap.png_b64 is None and 'enrollment' in cap.window_title


def test_full_screen_image_only_withheld(monkeypatch):
    cap = _full_screen_backend(monkeypatch, ['Docs']).capture(mode='vision', app='screen')
    assert cap.png_b64 is None and 'withheld' in cap.window_title


def test_full_screen_released_with_clean_labels(monkeypatch):
    out = {'images': ['AAAA'], 'structuredContent': {'elements': [{'element_index': 1, 'role': 'AXButton', 'label': 'Save'}]}}
    assert _full_screen_backend(monkeypatch, ['Docs'], out).capture(mode='vision', app='screen').png_b64 == 'AAAA'


@pytest.mark.parametrize('out', [
    {'images': ['AAAA'], 'structuredContent': {'elements': [{'element_index': 0, 'role': 'AXWindow', 'label': 'Docs'}]}},
    {'images': ['AAAA'], 'data': 'Window state\n[0] AXWindow "Docs"'},
    {'images': ['AAAA'], 'data': 'Window state\n[1] AXGroup id=sidebar'},
])
def test_window_titles_and_ids_are_not_labels(monkeypatch, out):
    assert _full_screen_backend(monkeypatch, ['Docs'], out).capture(mode='vision', app='screen').png_b64 is None


def _sequence(monkeypatch, backend, inventories):
    seq = iter(inventories)
    last = []
    def rows():
        nonlocal last
        last = next(seq, last)
        return last
    monkeypatch.setattr(backend, 'list_windows', rows)


_EDITOR = {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'title': 'Notes', 'z_index': 1, 'off_screen': False}
_VAULT = {'app_name': '1Password', 'pid': 9, 'window_id': 8, 'title': 'Vault', 'z_index': 2, 'off_screen': False}


@pytest.mark.parametrize('kwargs', [dict(pid=1, window_id=2), dict(app='Editor'), dict(), dict(app='screen')])
def test_fresh_inventory_rechecks_frontmost(monkeypatch, kwargs):
    from tools.computer_use.cua_backend import CuaDriverBackend
    from tools.computer_use.vault_guard import VaultWindowError
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    # Dispatch saw Editor frontmost; the backend's next inventory has 1Password in front.
    _sequence(monkeypatch, backend, [[_VAULT, _EDITOR]])
    monkeypatch.setattr(backend, '_capture_vision', lambda: pytest.fail('captured pixels'))
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: pytest.fail('captured pixels'))
    monkeypatch.setattr(backend, '_session', type('S', (), {'call_tool': lambda *a, **k: {}})(), raising=False)
    monkeypatch.setattr(backend, '_match_windows_for_app', lambda rows, app: [r for r in rows if r['app_name'] == app])
    with pytest.raises(VaultWindowError):
        backend.capture(mode='vision', **kwargs)


def test_focus_rechecks_frontmost(monkeypatch):
    from tools.computer_use.cua_backend import CuaDriverBackend
    from tools.computer_use.vault_guard import VaultWindowError
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    _sequence(monkeypatch, backend, [[_VAULT, _EDITOR]])
    with pytest.raises(VaultWindowError):
        backend.focus_app('Editor')


def test_exact_target_keeps_discovered_title(monkeypatch):
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    monkeypatch.setattr(backend, 'list_windows', lambda: [
        {'app_name': 'Browser', 'pid': 1, 'window_id': 2, 'title': '2FA setup \u2014 Scan QR code', 'z_index': 1,
         'off_screen': False}])
    monkeypatch.setattr(backend, '_capture_vision', lambda: pytest.fail('captured pixels'))
    cap = backend.capture(mode='vision', pid=1, window_id=2)
    assert cap.png_b64 is None and 'enrollment' in cap.window_title

def _vision(monkeypatch, backend):
    """Run the real capture() decision around the backend's vision transport."""
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_resolve_capture_windows', lambda *a: [
        {'app_name': 'Browser', 'pid': 1, 'window_id': 2, 'title': '', 'z_index': 1, 'off_screen': False}])
    return backend.capture(mode='vision').png_b64


@pytest.mark.parametrize('calls', [
    # screenshot unavailable: get_window_state image without labels, unlabeled container, two status lines
    {'get_window_state': {'images': ['AAAA']}},
    {'get_window_state': {'images': ['AAAA'], 'structuredContent': {'elements': [{'element_index': 1, 'role': 'AXGroup'}]}}},
    {'get_window_state': {'images': ['AAAA'], 'data': 'Window state\nstatus ok'}},
])
def test_every_transport_needs_labels(monkeypatch, calls):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(capabilities_discovered=True, _has_tool=lambda _: False,
                                                             _call_tool_via_cli=lambda *a: {'images': ['AAAA']}),
                        raising=False)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    monkeypatch.setattr(backend, '_call_capture_tool', lambda name, _args: calls[name])
    assert _vision(monkeypatch, backend) is None


def test_cli_fallback_needs_labels(monkeypatch):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(capabilities_discovered=True, _has_tool=lambda _: False,
                                                             _call_tool_via_cli=lambda *a: {'images': ['AAAA']}),
                        raising=False)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    monkeypatch.setattr(backend, '_active_window_id', 2, raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: {})
    assert _vision(monkeypatch, backend) is None


def test_som_lane_needs_labels(monkeypatch):
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    monkeypatch.setattr(backend, '_fetch_or_refetch', lambda *a, **k: {
        'images': ['AAAA'], 'structuredContent': {'elements': [{'element_index': 1, 'role': 'AXGroup'}]}})
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_resolve_capture_windows', lambda *a: [
        {'app_name': 'Browser', 'pid': 1, 'window_id': 2, 'title': '', 'z_index': 1, 'off_screen': False}])
    assert backend.capture(mode='som').png_b64 is None


def test_title_and_labels_classified_together(monkeypatch):
    backend = _vision_backend(monkeypatch, {'screenshot': {'images': ['AAAA']},
                                            'get_window_state': {'structuredContent': {'elements': [
                                                {'label': 'Scan QR code'}]}}})
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_resolve_capture_windows', lambda *a: [
        {'app_name': 'Browser', 'pid': 1, 'window_id': 2, 'title': '2FA', 'z_index': 1, 'off_screen': False}])
    assert backend.capture(mode='vision').png_b64 is None


@pytest.mark.parametrize('rows', [
    [],  # pair missing from the latest inventory
    [{'app_name': '', 'pid': 1, 'window_id': 2, 'title': '', 'z_index': 1, 'off_screen': False}],
    [{'app_name': '1Password', 'pid': 1, 'window_id': 2, 'title': '', 'z_index': 1, 'off_screen': False}],
])
def test_exact_target_owner_from_latest_inventory(monkeypatch, rows):
    from tools.computer_use.cua_backend import CuaDriverBackend
    from tools.computer_use.vault_guard import VaultWindowError
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    monkeypatch.setattr(backend, 'list_windows', lambda: rows)
    monkeypatch.setattr(backend, '_capture_vision', lambda: pytest.fail('captured pixels'))
    try:
        cap = backend.capture(mode='vision', app='Editor', pid=1, window_id=2)
    except VaultWindowError:
        return
    assert cap.png_b64 is None


# Round 7: the shared capture boundary, changing full-screen inventories, untargetable rows and listing.

class _PixelBackend(NoopBackend):
    def __init__(self, cap):
        super().__init__()
        self._cap = cap

    def capture(self, **kw):
        return self._cap


def _run_capture(monkeypatch, cap):
    from tools.bot_desktop import runtime
    backend = _PixelBackend(cap)
    leaked = []
    monkeypatch.setattr(runtime, 'ensure_started_for_tool', lambda: None)
    monkeypatch.setattr(tool, '_request_approval', lambda *_: None)
    monkeypatch.setattr(tool, '_backend_for_call', lambda *_: nullcontext(backend))
    monkeypatch.setattr(tool, '_should_route_through_aux_vision', lambda: False)
    monkeypatch.setattr(tool, '_persist_capture_image', lambda c: leaked.append(c) or None)
    return tool.handle_computer_use({'action': 'capture', 'mode': 'vision'}), leaked


def test_shared_boundary_withholds_unverified_pixels(monkeypatch):
    from tools.computer_use.backend import CaptureResult
    out, leaked = _run_capture(monkeypatch, CaptureResult(mode='vision', width=8, height=8, png_b64='AAAA',
                                                          elements=[], app='Plugin', window_title='Notes'))
    assert not isinstance(out, dict) and 'withheld' in out and not leaked


def test_shared_boundary_refuses_resolved_vault_owner(monkeypatch):
    from tools.computer_use.backend import CaptureResult
    out, leaked = _run_capture(monkeypatch, CaptureResult(mode='vision', width=8, height=8, png_b64='AAAA',
                                                          app='1Password', window_title='Vault', labels_verified=True))
    assert json.loads(out)['code'] == 'vault_window' and not leaked


def test_followup_boundary_refuses_resolved_vault_owner():
    from tools.computer_use.backend import ActionResult, CaptureResult
    from tools.computer_use.tool import _maybe_follow_capture

    class Backend:
        _last_app = 'Editor'
        _last_target = {'pid': 1, 'window_id': 2}
        def list_windows(self):
            return [{'app_name': 'Editor', 'pid': 1, 'window_id': 2}]
        def capture(self, **kw):
            return CaptureResult(mode='vision', width=8, height=8, png_b64='AAAA', app='1Password',
                                 labels_verified=True)

    out = json.loads(_maybe_follow_capture(Backend(), ActionResult(ok=True, action='click'), True))
    assert out['capture_after']['code'] == 'vault_window'


def test_full_screen_keeps_pre_capture_titles(monkeypatch):
    backend = _full_screen_backend(monkeypatch, ['Docs'], {
        'images': ['AAAA'], 'structuredContent': {'elements': [{'role': 'AXButton', 'label': 'Save'}]}})
    _sequence(monkeypatch, backend, [
        [{**_EDITOR, 'title': '2FA setup \u2014 Scan QR code'}], [_EDITOR]])
    cap = backend.capture(mode='vision', app='screen')
    assert cap.png_b64 is None and 'enrollment' in cap.window_title


def _raw_backend(monkeypatch, raw):
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_fetch_or_refetch', lambda *a, **k: {'structuredContent': {'windows': raw}})
    return backend


def test_null_pid_vault_row_is_seen(monkeypatch):
    from tools.computer_use.vault_guard import VaultWindowError
    backend = _raw_backend(monkeypatch, [
        {'app_name': '1Password', 'pid': None, 'window_id': 5, 'z_index': 3, 'title': 'Vault'},
        {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 1, 'title': 'Notes'}])
    with pytest.raises(VaultWindowError):
        backend.list_windows()


def test_null_pid_background_row_is_tolerated(monkeypatch):
    backend = _raw_backend(monkeypatch, [
        {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 3, 'title': 'Notes'},
        {'app_name': '', 'pid': None, 'window_id': 5, 'z_index': 1, 'title': 'panel'}])
    assert [w['app_name'] for w in backend.list_windows()] == ['Editor']


def test_full_screen_sees_null_pid_vault_row(monkeypatch):
    from tools.computer_use.vault_guard import VaultWindowError
    backend = _raw_backend(monkeypatch, [
        {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 3, 'title': 'Notes'},
        {'app_name': '1Password', 'pid': None, 'window_id': 5, 'z_index': 1, 'title': 'Vault'}])
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: pytest.fail('captured pixels'))
    with pytest.raises(VaultWindowError):
        backend.capture(mode='vision', app='screen')


def test_list_windows_checks_returned_inventory(monkeypatch):
    from tools.bot_desktop import runtime
    backend = NoopBackend()
    _sequence(monkeypatch, backend, [[_EDITOR], [_VAULT, _EDITOR]])
    monkeypatch.setattr(runtime, 'ensure_started_for_tool', lambda: None)
    monkeypatch.setattr(tool, '_backend_for_call', lambda *_: nullcontext(backend))
    out = json.loads(tool.handle_computer_use({'action': 'list_windows'}))
    assert out['code'] == 'vault_window' and 'windows' not in out

# Round 8: sticky exact targets, discarded transport inventories, element owners and refusal precedence.

def test_sticky_input_uses_last_target(monkeypatch):
    from tools.bot_desktop import runtime
    backend = NoopBackend()
    backend._last_app, backend._last_target = 'Editor', {'pid': 9, 'window_id': 8}
    backend.list_windows = lambda: [_EDITOR, {**_VAULT, 'z_index': 0}]
    monkeypatch.setattr(runtime, 'ensure_started_for_tool', lambda: None)
    monkeypatch.setattr(tool, '_request_approval', lambda *_: None)
    monkeypatch.setattr(tool, '_backend_for_call', lambda *_: nullcontext(backend))
    for args in ({'action': 'key', 'keys': 'enter'}, {'action': 'type', 'text': 'synthetic'}):
        assert json.loads(tool.handle_computer_use(args))['code'] == 'vault_window'
    assert not backend.calls


def test_discarded_transport_inventory_is_checked(monkeypatch):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    from tools.computer_use.vault_guard import VaultWindowError
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    popup = {'structuredContent': {'windows': [
        {'app_name': '1Password', 'pid': None, 'window_id': 5, 'z_index': 3, 'title': 'Vault'}]}}
    cli = {'structuredContent': {'windows': [_EDITOR]}}
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(_call_tool_via_cli=lambda *a: cli), raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: popup)
    with pytest.raises(VaultWindowError):
        backend.list_windows()


def test_discarded_transport_titles_are_classified(monkeypatch):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    popup = {'structuredContent': {'windows': [
        {'app_name': 'Browser', 'pid': None, 'window_id': 5, 'z_index': 3, 'title': 'Setup key'}]}}
    cli = {'structuredContent': {'windows': [_EDITOR]}}
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(_call_tool_via_cli=lambda *a: cli), raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: popup)
    backend.list_windows()
    assert 'Setup key' in [r['title'] for r in backend._visible]


def test_shared_boundary_refuses_vault_element_owner(monkeypatch):
    from tools.computer_use.backend import CaptureResult, UIElement
    cap = CaptureResult(mode='som', width=8, height=8, png_b64='AAAA', app='', window_title='Notes',
                        elements=[UIElement(index=1, role='AXButton', label='Save', app='1Password')])
    out, leaked = _run_capture(monkeypatch, cap)
    assert json.loads(out)['code'] == 'vault_window' and not leaked


def test_vault_owner_precedes_enrollment(monkeypatch):
    from tools.computer_use.backend import ActionResult, CaptureResult
    from tools.computer_use.tool import _maybe_follow_capture
    cap = CaptureResult(mode='vision', width=8, height=8, png_b64='AAAA', app='1Password',
                        window_title='Setup key', labels_verified=True)
    out, leaked = _run_capture(monkeypatch, cap)
    assert json.loads(out)['code'] == 'vault_window' and not leaked

    class Backend:
        _last_app = 'Editor'
        _last_target = {'pid': 1, 'window_id': 2}
        def list_windows(self):
            return [_EDITOR]
        def capture(self, **kw):
            return cap

    follow = json.loads(_maybe_follow_capture(Backend(), ActionResult(ok=True, action='click'), True))
    assert follow['capture_after']['code'] == 'vault_window'


def test_frame_outs_not_retained(monkeypatch):
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, 'list_windows', lambda: [_EDITOR])
    out = {'images': ['AAAA'], 'structuredContent': {'elements': [{'role': 'AXStaticText', 'label': 'Setup key'}]}}
    def gws():
        backend._frame_outs = [out]
        return 'AAAA', 'image/png', [], 'Notes'
    monkeypatch.setattr(backend, '_capture_window_state', gws)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    cap = backend.capture(mode='som')
    assert cap.png_b64 is None and backend._frame_outs == []


# Round 9: unsorted plugin inventories, ownerless frontmost rows, the exact follow-up pair and structured labels.

def test_unsorted_inventory_uses_highest_z_index():
    from tools.computer_use.vault_guard import VaultWindowError, check_inventory, check_rows
    rows = [{**_EDITOR, 'z_index': 1}, {**_VAULT, 'z_index': 2}]
    with pytest.raises(VaultWindowError):
        check_inventory(rows)
    with pytest.raises(VaultWindowError):
        check_rows(rows)


def test_ownerless_frontmost_row_refuses(monkeypatch):
    from tools.computer_use.vault_guard import VaultWindowError
    backend = _raw_backend(monkeypatch, [
        {'app_name': '', 'pid': None, 'window_id': 5, 'z_index': 3, 'title': ''},
        {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 1, 'title': 'Notes'}])
    with pytest.raises(VaultWindowError):
        backend.list_windows()


def test_followup_checks_requested_pair():
    from tools.computer_use.backend import ActionResult
    from tools.computer_use.tool import _maybe_follow_capture

    class Backend:
        _last_app = 'Editor'
        _last_target = {'pid': 21, 'window_id': 32}
        _active_pid, _active_window_id = 1, 2
        def list_windows(self):
            return [{'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 3},
                    {'app_name': '1Password', 'pid': 21, 'window_id': 32, 'z_index': 1}]
        def capture(self, **kw):
            pytest.fail('captured the vault pair')

    out = json.loads(_maybe_follow_capture(Backend(), ActionResult(ok=True, action='click'), True))
    assert out['capture_after']['code'] == 'vault_window'


@pytest.mark.parametrize('label', [{'text': ''}, {'text': 'Save'}, ['Save'], 1])
def test_structured_non_string_label_is_not_evidence(label):
    from tools.computer_use.cua_backend_capture import _labels
    assert _labels({'structuredContent': {'elements': [{'role': 'AXGroup', 'label': label}]}}) == []


# Round 10: all-tied ownerless rows, replaced AX responses, app-only full-screen follow-ups and generated diagnostics.

def test_all_tied_ownerless_row_refuses(monkeypatch):
    from tools.computer_use.vault_guard import VaultWindowError
    backend = _raw_backend(monkeypatch, [
        {'app_name': '', 'pid': None, 'window_id': 5, 'z_index': 0, 'title': ''},
        {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 0, 'title': 'Notes'}])
    with pytest.raises(VaultWindowError):
        backend.list_windows()


def test_lone_ownerless_desktop_row_is_tolerated(monkeypatch):
    from tools.computer_use.vault_guard import check_rows
    check_rows([{'app_name': '', 'pid': None, 'window_id': 5, 'z_index': 0, 'title': 'Desktop'}])


def test_replaced_ax_response_is_classified(monkeypatch):
    from types import SimpleNamespace
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    mcp = {'data': 'Setup key'}
    cli = {'images': ['AAAA'], 'structuredContent': {'elements': [{'role': 'AXStaticText', 'label': 'Save'}]}}
    monkeypatch.setattr(backend, '_session', SimpleNamespace(_call_tool_via_cli=lambda *a: cli), raising=False)
    monkeypatch.setattr(backend, '_gws_args', lambda: {})
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: mcp)
    backend._clear_active_target()
    monkeypatch.setattr(backend, '_resolve_capture_windows', lambda *a: [
        {'app_name': 'Browser', 'pid': 1, 'window_id': 2, 'title': '', 'z_index': 1, 'off_screen': False}])
    cap = backend.capture(mode='som')
    assert cap.png_b64 is None and 'enrollment' in cap.note + cap.window_title


def test_app_only_full_screen_followup_checks_every_window():
    from tools.computer_use.backend import ActionResult
    from tools.computer_use.tool import _maybe_follow_capture

    class Backend:
        _last_app = 'screen'
        _last_target = None
        def list_windows(self):
            return [{'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 3},
                    {'app_name': '1Password', 'pid': 21, 'window_id': 32, 'z_index': 1}]
        def capture(self, **kw):
            pytest.fail('captured a composite containing the vault')

    out = json.loads(_maybe_follow_capture(Backend(), ActionResult(ok=True, action='click'), True))
    assert out['capture_after']['code'] == 'vault_window'


def test_no_label_diagnostic_is_not_enrollment(monkeypatch):
    from agent.redact_enrollment import enrollment_frame
    from tools.computer_use.backend import CaptureResult
    from tools.computer_use.vault_guard import NO_LABELS_HIDDEN
    assert not enrollment_frame(NO_LABELS_HIDDEN)
    cap = CaptureResult(mode='vision', width=8, height=8, png_b64=None, elements=[], app='Editor',
                        window_title='Notes', note=NO_LABELS_HIDDEN)
    out, leaked = _run_capture(monkeypatch, cap)
    assert 'enrollment hidden' not in out and 'withheld' in out and not leaked
