"""Subagent capability inheritance (follow-up to #94036/#97292).

The trusted-proxy capability map is endpoint-scoped trust: children inherit
it only on the parent's exact route; provider- or endpoint-changing
delegation overrides stay default-deny.
"""

from types import SimpleNamespace

import pytest

from agent.subagents.config import _inherit_parent_endpoint
from agent.subagents.spawn import _inherit_parent_capabilities


def _parent(capabilities):
    return SimpleNamespace(
        provider="custom:proxy",
        base_url="https://trusted-proxy.corp/v1",
        capabilities=capabilities,
    )


def test_same_route_child_inherits_capability_map():
    parent = _parent({"openai_native_compaction": True})
    assert _inherit_parent_capabilities(parent, None, None) == {
        "openai_native_compaction": True
    }


def test_provider_override_stays_default_deny():
    parent = _parent({"openai_native_compaction": True})
    assert _inherit_parent_capabilities(parent, "openai", None) is None


def test_base_url_override_stays_default_deny():
    parent = _parent({"openai_native_compaction": True})
    assert (
        _inherit_parent_capabilities(parent, None, "https://other.example/v1")
        is None
    )


def test_non_dict_parent_capabilities_yield_none():
    parent = _parent(None)
    assert _inherit_parent_capabilities(parent, None, None) is None


def test_inherited_map_is_sanitized_to_str_bool():
    parent = _parent(
        {"openai_native_compaction": True, "bad": "yes", 3: True, "n": 0}
    )
    assert _inherit_parent_capabilities(parent, None, None) == {
        "openai_native_compaction": True
    }


def test_keyless_live_endpoint_never_inherits_another_hosts_key():
    parent = _parent({})
    parent._client_kwargs = {"base_url": "https://fallback.example/v1"}
    parent.client = SimpleNamespace(base_url="https://fallback.example/v1/", api_key=None)
    with pytest.raises(ValueError, match="credential"):
        _inherit_parent_endpoint(parent, parent.base_url, "primary-only")
    parent.client.api_key = "live-only"
    assert _inherit_parent_endpoint(parent, parent.base_url, "primary-only") == ("https://fallback.example/v1", "live-only")
