"""Synthetic window inventories and enrollment values only. No real driver or vault."""
import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.computer_use_fakes import NoopBackend
from tools.computer_use import tool
from tools.computer_use.backend import ActionResult, CaptureResult, UIElement
from tools.computer_use.vault_guard import NO_WINDOWS, VaultWindowError, check_inventory, check_rows

_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAYAAADED76LAAAADUlEQVR4nGNgGAUgAAABCAABgukLHQAAAABJRU5ErkJggg=="
_URI = "otpauth://totp/Example:demo?secret=ABCDEFGH234567AB&issuer=Example"
_EDITOR = {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'title': 'Notes', 'z_index': 1, 'off_screen': False}
_VAULT = {'app_name': '1Password', 'pid': 9, 'window_id': 8, 'title': 'Vault', 'z_index': 2, 'off_screen': False}


def _install(monkeypatch, backend):
    from tools.bot_desktop import runtime
    monkeypatch.setattr(runtime, 'ensure_started_for_tool', lambda: None)
    monkeypatch.setattr(tool, '_request_approval', lambda *_: None)
    monkeypatch.setattr(tool, '_backend_for_call', lambda *_: nullcontext(backend))
    return backend


@pytest.fixture
def desktop(monkeypatch):
    backend = NoopBackend()
    backend.list_windows = lambda: [_EDITOR]
    return _install(monkeypatch, backend)


def _cua():
    from tools.computer_use.cua_backend import CuaDriverBackend
    backend = object.__new__(CuaDriverBackend)
    backend._clear_active_target()
    return backend


# Requested app, frontmost window and indirect targets, before the driver acts.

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
    backend = NoopBackend()
    backend._last_app = "Editor" if front else "1Password"
    rows = [{"app_name": "1Password", "pid": 21, "window_id": 32}]
    if not front:
        rows.insert(0, {"app_name": "Editor", "pid": 1, "window_id": 2})
    backend.list_windows = lambda: rows
    _install(monkeypatch, backend)
    assert json.loads(tool.handle_computer_use(args))["code"] == "vault_window"
    assert not backend.calls


def test_tied_vault_row(desktop):
    desktop.list_windows = lambda: [{"app_name": "Editor", "z_index": 1}, {"app_name": "1Password", "z_index": 1}]
    for args in [{"action": "capture", "app": "screen"}, {"action": "key", "keys": "a"}]:
        assert json.loads(tool.handle_computer_use(args))["code"] == "vault_window"
    assert not desktop.calls


def test_unsorted_inventory_uses_highest_z_index():
    rows = [{**_EDITOR, 'z_index': 1}, {**_VAULT, 'z_index': 2}]
    with pytest.raises(VaultWindowError):
        check_inventory(rows)
    with pytest.raises(VaultWindowError):
        check_rows(rows)


def test_background_vault_row_allows_window_actions(desktop):
    desktop.list_windows = lambda: [_EDITOR, {**_VAULT, 'z_index': 0}]
    assert 'vault_window' not in tool.handle_computer_use({'action': 'click', 'coordinate': [2, 2]})
    assert json.loads(tool.handle_computer_use({'action': 'capture', 'app': 'screen'}))['code'] == 'vault_window'


def test_placeholder(desktop):
    tool.handle_computer_use({"action": "capture", "app": "Editor", "pid": 0, "window_id": -1})
    assert desktop.calls[0][0] == "capture"


@pytest.mark.parametrize('action', ['capture', 'click', 'focus_app'])
def test_unknown_inventory(desktop, action):
    desktop.list_windows = list
    result = json.loads(tool.handle_computer_use({'action': action, 'app': 'Editor', 'coordinate': [2, 2]}))
    assert result['code'] == 'vault_window' and result['error'] == NO_WINDOWS and not desktop.calls


def test_takeover_during_inventory(desktop, monkeypatch):
    from tools.bot_desktop import lease
    state = SimpleNamespace(epoch=1)
    monkeypatch.setattr(lease, "assert_agent_may_act", lambda: SimpleNamespace(epoch=1))
    monkeypatch.setattr(lease, "get", lambda: state)

    def inventory():
        state.epoch += 1
        return [_EDITOR]

    desktop.list_windows = inventory
    result = tool.handle_computer_use({"action": "click", "coordinate": [2, 2]})
    assert json.loads(result)["code"] == "human_has_control"
    assert not desktop.calls


def test_sticky_input_uses_last_target(monkeypatch):
    backend = NoopBackend()
    backend._last_app, backend._last_target = 'Editor', {'pid': 9, 'window_id': 8}
    backend.list_windows = lambda: [_EDITOR, {**_VAULT, 'z_index': 0}]
    _install(monkeypatch, backend)
    for args in ({'action': 'key', 'keys': 'enter'}, {'action': 'type', 'text': 'synthetic'}):
        assert json.loads(tool.handle_computer_use(args))['code'] == 'vault_window'
    assert not backend.calls


def test_list_windows_checks_returned_inventory(monkeypatch):
    backend = NoopBackend()
    seq = iter([[_EDITOR], [_VAULT, _EDITOR]])
    backend.list_windows = lambda: next(seq)
    _install(monkeypatch, backend)
    out = json.loads(tool.handle_computer_use({'action': 'list_windows'}))
    assert out['code'] == 'vault_window' and 'windows' not in out


# Follow-up captures.

@pytest.mark.parametrize("owner", ["Qt6Application", "1Password"])
def test_followup_capture_reuses_exact_window_identity(owner):
    class GenericWindowBackend:
        _last_app = "Qt6Application"
        _last_target = {"pid": 7675, "window_id": 42}

        def __init__(self):
            self.capture_calls = []

        def list_windows(self):
            return [{"app_name": owner, **self._last_target}]

        def capture(self, mode="som", app=None, pid=None, window_id=None):
            self.capture_calls.append({"mode": mode, "app": app, "pid": pid, "window_id": window_id})
            return CaptureResult(mode=mode, width=0, height=0, png_b64=None, elements=[], app="Qt6Application",
                                 window_title="FreeCAD")

    backend = GenericWindowBackend()
    tool._maybe_follow_capture(cast(Any, backend), ActionResult(ok=True, action="click"), True)
    expected = [] if owner == "1Password" else [{"mode": "som", "app": None, "pid": 7675, "window_id": 42}]
    assert backend.capture_calls == expected


def test_followup_inventory_fence(desktop):
    def takeover():
        raise RuntimeError('lost lease')
    tool._maybe_follow_capture(desktop, ActionResult(ok=True, action='click'), True, takeover)
    assert not desktop.calls


def test_followup_vault_refusal_reported():
    class Backend:
        _last_app = 'Editor'
        _last_target = {'pid': 1, 'window_id': 2}

        def list_windows(self):
            return [{'app_name': '1Password', 'pid': 1, 'window_id': 2}]

    result = json.loads(tool._maybe_follow_capture(cast(Any, Backend()), ActionResult(ok=True, action='click'), True))
    assert result['ok'] is True and result['capture_after']['code'] == 'vault_window'
    assert 'onepass' in result['capture_after']['error']


def test_followup_checks_requested_pair():
    class Backend:
        _last_app = 'Editor'
        _last_target = {'pid': 21, 'window_id': 32}
        _active_pid, _active_window_id = 1, 2

        def list_windows(self):
            return [{'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 3},
                    {'app_name': '1Password', 'pid': 21, 'window_id': 32, 'z_index': 1}]

        def capture(self, **kw):
            pytest.fail('captured the vault pair')

    out = json.loads(tool._maybe_follow_capture(cast(Any, Backend()), ActionResult(ok=True, action='click'), True))
    assert out['capture_after']['code'] == 'vault_window'


def test_app_only_full_screen_followup_checks_every_window():
    class Backend:
        _last_app = 'screen'
        _last_target = None

        def list_windows(self):
            return [{'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 3},
                    {'app_name': '1Password', 'pid': 21, 'window_id': 32, 'z_index': 1}]

        def capture(self, **kw):
            pytest.fail('captured a composite containing the vault')

    out = json.loads(tool._maybe_follow_capture(cast(Any, Backend()), ActionResult(ok=True, action='click'), True))
    assert out['capture_after']['code'] == 'vault_window'


# The shared capture boundary every backend crosses.

class _PixelBackend(NoopBackend):
    def __init__(self, cap):
        super().__init__()
        self._cap = cap

    def capture(self, **kw):
        return self._cap


def _run_capture(monkeypatch, cap):
    backend = _install(monkeypatch, _PixelBackend(cap))
    leaked = []
    monkeypatch.setattr(tool, '_should_route_through_aux_vision', lambda: False)
    monkeypatch.setattr(tool, '_persist_capture_image', lambda c: leaked.append(c) or None)
    return tool.handle_computer_use({'action': 'capture', 'mode': 'vision'}), leaked, backend


@pytest.mark.parametrize('cap', [
    CaptureResult(mode='vision', width=8, height=8, png_b64='AAAA', app='1Password', window_title='Vault'),
    CaptureResult(mode='som', width=8, height=8, png_b64='AAAA', app='', window_title='Notes',
                  elements=[UIElement(index=1, role='AXButton', label='Save', app='1Password')]),
])
def test_shared_boundary_refuses_resolved_vault_owner(monkeypatch, cap):
    out, leaked, _ = _run_capture(monkeypatch, cap)
    assert json.loads(out)['code'] == 'vault_window' and not leaked


def test_followup_boundary_refuses_resolved_vault_owner():
    class Backend:
        _last_app = 'Editor'
        _last_target = {'pid': 1, 'window_id': 2}

        def list_windows(self):
            return [{'app_name': 'Editor', 'pid': 1, 'window_id': 2}]

        def capture(self, **kw):
            return CaptureResult(mode='vision', width=8, height=8, png_b64='AAAA', app='1Password')

    out = json.loads(tool._maybe_follow_capture(cast(Any, Backend()), ActionResult(ok=True, action='click'), True))
    assert out['capture_after']['code'] == 'vault_window'


# Output text: every text surface is scrubbed, image data is not.

def test_multimodal_followup_text_is_scrubbed(monkeypatch):
    cap = CaptureResult(mode='som', width=8, height=8, png_b64=_PNG_B64, image_mime_type='image/png',
                        png_bytes_len=70, app='Editor', window_title=f'Notes {_URI}',
                        elements=[UIElement(index=1, role='AXButton', label='Save')])
    backend = _install(monkeypatch, _PixelBackend(cap))
    backend.click = lambda **kw: ActionResult(ok=True, action='click', message=f'clicked {_URI}', meta={'url': _URI})
    monkeypatch.setattr(tool, '_should_route_through_aux_vision', lambda: False)
    monkeypatch.setattr(tool, '_persist_capture_image', lambda c: None)
    out = tool.handle_computer_use({'action': 'click', 'coordinate': [2, 2], 'capture_after': True})
    assert isinstance(out, dict) and out['_multimodal']
    assert 'ABCDEFGH234567AB' not in json.dumps(out)
    assert '[REDACTED]' in out['content'][0]['text'] and '[REDACTED]' in out['text_summary']
    assert out['content'][1]['image_url']['url'].endswith(_PNG_B64)


def test_error_text_is_scrubbed(desktop):
    def fail(**kw):
        raise RuntimeError(f'driver echoed {_URI}')
    desktop.click = fail
    out = json.loads(tool.handle_computer_use({'action': 'click', 'coordinate': [2, 2]}))
    assert 'failed' in out['error'] and 'ABCDEFGH234567AB' not in out['error']


def test_typed_text_is_not_echoed_in_the_approval_summary():
    summary = tool._summarize_action('type', {'text': 'ABCD EFGH 2345 67AB'})
    assert 'ABCD' not in summary and '19 characters' in summary


# cua-driver backend: every lane checks the inventory it acts on.

def test_resolved_target_owner():
    backend = _cua()
    with pytest.raises(VaultWindowError):
        backend._set_active_target({"pid": 1, "window_id": 2, "app_name": "1Password", "title": "Vault"})
    assert backend._active_pid is None
    # Linux cua-driver reports no owner for ordinary windows; that is not a refusal.
    backend._set_active_target({"pid": 1, "window_id": 2, "app_name": "", "title": "Docs"})
    assert backend._active_pid == 1


def _sequence(monkeypatch, backend, inventories):
    seq = iter(inventories)
    last = []

    def rows(**_):
        nonlocal last
        last = next(seq, last)
        return last
    monkeypatch.setattr(backend, 'list_windows', rows)


@pytest.mark.parametrize('kwargs', [dict(pid=1, window_id=2), dict(app='Editor'), dict(), dict(app='screen')])
def test_fresh_inventory_rechecks_frontmost(monkeypatch, kwargs):
    backend = _cua()
    # Dispatch saw Editor frontmost; the backend's next inventory has 1Password in front.
    _sequence(monkeypatch, backend, [[_VAULT, _EDITOR]])
    monkeypatch.setattr(backend, '_capture_vision', lambda: pytest.fail('captured pixels'))
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: pytest.fail('captured pixels'))
    monkeypatch.setattr(backend, '_session', SimpleNamespace(call_tool=lambda *a, **k: {}), raising=False)
    monkeypatch.setattr(backend, '_match_windows_for_app', lambda rows, app: [r for r in rows if r['app_name'] == app])
    with pytest.raises(VaultWindowError):
        backend.capture(mode='vision', **kwargs)


def test_focus_rechecks_frontmost(monkeypatch):
    backend = _cua()
    _sequence(monkeypatch, backend, [[_VAULT, _EDITOR]])
    with pytest.raises(VaultWindowError):
        backend.focus_app('Editor')


def test_exact_target_owner_from_latest_inventory(monkeypatch):
    backend = _cua()
    monkeypatch.setattr(backend, '_capture_vision', lambda: pytest.fail('captured pixels'))
    monkeypatch.setattr(backend, 'list_windows', lambda **_: [_EDITOR])
    assert 'not an identified window' in backend.capture(mode='vision', app='Editor', pid=7, window_id=7).window_title
    monkeypatch.setattr(backend, 'list_windows', lambda **_: [{**_EDITOR, 'z_index': 3}, _VAULT])
    with pytest.raises(VaultWindowError):  # the vault window behind Editor, by its exact pair
        backend.capture(mode='vision', app='Editor', pid=9, window_id=8)


def test_full_screen_rechecks_after_the_grab(monkeypatch):
    backend = _cua()
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(call_tool=lambda *a, **k: {}), raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: {'images': [_PNG_B64]})
    # Editor alone before the composite; 1Password came forward while it was taken.
    _sequence(monkeypatch, backend, [[_EDITOR], [_EDITOR, {**_VAULT, 'z_index': 0}]])
    with pytest.raises(VaultWindowError):
        backend.capture(mode='vision', app='screen')


def _raw_backend(monkeypatch, raw):
    backend = _cua()
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda name, *_: (
        {'structuredContent': {'windows': raw}} if name == 'list_windows' else pytest.fail('captured pixels')))
    return backend


def test_null_pid_vault_row_is_seen(monkeypatch):
    backend = _raw_backend(monkeypatch, [
        {'app_name': '1Password', 'pid': None, 'window_id': 5, 'z_index': 3, 'title': 'Vault'},
        {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 1, 'title': 'Notes'}])
    with pytest.raises(VaultWindowError):
        backend.list_windows()


def test_full_screen_sees_null_pid_vault_row(monkeypatch):
    backend = _raw_backend(monkeypatch, [
        {'app_name': 'Editor', 'pid': 1, 'window_id': 2, 'z_index': 3, 'title': 'Notes'},
        {'app_name': '1Password', 'pid': None, 'window_id': 5, 'z_index': 1, 'title': 'Vault'}])
    assert [w['app_name'] for w in backend.list_windows()] == ['Editor']
    with pytest.raises(VaultWindowError):
        backend.capture(mode='vision', app='screen')


def test_discarded_transport_inventory_is_checked(monkeypatch):
    backend = _cua()
    popup = {'structuredContent': {'windows': [
        {'app_name': '1Password', 'pid': None, 'window_id': 5, 'z_index': 3, 'title': 'Vault'}]}}
    cli = {'structuredContent': {'windows': [_EDITOR]}}
    monkeypatch.setattr(backend, '_session_id', 's', raising=False)
    monkeypatch.setattr(backend, '_session', SimpleNamespace(_call_tool_via_cli=lambda *a: cli), raising=False)
    monkeypatch.setattr(backend, '_call_capture_tool', lambda *_: popup)
    with pytest.raises(VaultWindowError):
        backend.list_windows()


def test_linux_ownerless_tied_rows_still_capture(monkeypatch):
    """cua-driver on Linux reports no app_name and equal z_index for ordinary windows (the gnome-shell helper case);
    owner identity refuses only a 1Password owner, so these stay usable."""
    windows = [
        {"app_name": "", "pid": 100, "window_id": 1, "is_on_screen": None, "title": "@!1921,0;BDHF", "z_index": 0},
        {"app_name": "", "pid": 200, "window_id": 2, "is_on_screen": None,
         "title": "Guides \u2014 OMC Docs - Google Chrome", "z_index": 0},
    ]
    check_rows(windows)
    check_inventory(windows)
    backend = _raw_backend(monkeypatch, windows)
    backend.node = SimpleNamespace(platform='linux')
    monkeypatch.setattr('tools.computer_use.cua_backend_capture._linux_x11_active_window_id', lambda: None)
    assert [w["pid"] for w in backend.list_windows()] == [100, 200]
    calls = []
    monkeypatch.setattr(backend, '_capture_window_state', lambda: calls.append(1) or (None, None, [], ''))
    monkeypatch.setattr(backend, '_gws_args', dict)
    backend.capture(mode='ax')
    assert calls and backend._active_pid == 200
