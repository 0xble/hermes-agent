"""Busy-ack env vars must be blanked per test, or a developer's ``~/.hermes/.env`` leaks in.

``HERMES_GATEWAY_BUSY_ACK_ENABLED=false`` in a local env made busy-steer tests that expect an ack
fail only on that machine. The hermetic fixture blanks every name in ``_HERMES_BEHAVIORAL_VARS``.
"""

from gateway.run import _DISPLAY_ENV_BRIDGE
from tests._fixtures.env_filter import _HERMES_BEHAVIORAL_VARS

# Bridged from ``display.busy_steer_ack_enabled`` inline in gateway/run.py, not via the table.
_STEER_ACK_ENV = "HERMES_GATEWAY_BUSY_STEER_ACK_ENABLED"


def test_every_busy_display_env_var_is_blanked_between_tests():
    busy = {name for name in _DISPLAY_ENV_BRIDGE.values() if name.startswith("HERMES_GATEWAY_BUSY_")}
    assert "HERMES_GATEWAY_BUSY_ACK_ENABLED" in busy
    assert (busy | {_STEER_ACK_ENV}) <= set(_HERMES_BEHAVIORAL_VARS)
