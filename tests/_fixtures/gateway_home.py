"""Keep the gateway's import-time home pinned to each test's home."""

import sys

import pytest


@pytest.fixture(autouse=True)
def _gateway_home_follows_the_test(_hermetic_environment, monkeypatch):
    """Point ``gateway.run._hermes_home`` at this test's home. It is read once when ``gateway.run`` is first
    imported; a module collected earlier imports it under the launch home, and the default gateway home
    (``_gateway_config_home``: config reads, ``session_local.profile_env_scope``'s ``.env`` scope) would then
    read the real home. Only when ``gateway.run`` is already loaded; monkeypatch restores it on teardown."""
    run = sys.modules.get("gateway.run")
    if run is not None and hasattr(run, "_hermes_home"):
        from hermes_constants import get_hermes_home
        monkeypatch.setattr(run, "_hermes_home", get_hermes_home())
