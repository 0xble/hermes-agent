"""Launch-home identity checks compare through the cached home key, not a per-turn resolve (#145022)."""
from pathlib import Path

import hermes_constants
from agent import secret_scope
from tools.environments import local


def _warm(monkeypatch, tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    hermes_constants.reset_hermes_home_key_cache()
    monkeypatch.setattr(hermes_constants, "get_routing_process_hermes_home", lambda: home)
    return home


def test_warm_identity_checks_make_no_resolve_calls(monkeypatch, tmp_path):
    home = _warm(monkeypatch, tmp_path)
    assert secret_scope._is_process_home(home) and not local._is_routed_home(home)  # warms the cache
    calls = []
    real = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **k: calls.append(self) or real(self, *a, **k))
    for _ in range(3):
        assert secret_scope._is_process_home(home)
        assert not local._is_routed_home(home)
    assert calls == []


def test_other_home_is_distinguished(monkeypatch, tmp_path):
    _warm(monkeypatch, tmp_path)
    other = tmp_path / "o"
    other.mkdir()
    assert not secret_scope._is_process_home(other)
    assert local._is_routed_home(other)
