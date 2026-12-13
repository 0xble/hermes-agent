"""Metadata-only selector regressions; no real password manager is invoked.

``_run`` is a metadata-only onepass call (listing, live field shape); ``_read_live`` is the
only path that returns field values, and names exact ``op://<vault>/<item>/<field>`` refs.
"""
import json
from unittest.mock import Mock, call, patch

import pytest

from agent.vault_backends.onepassword import OnePasswordLoginBackend

PASSWORD = {"id": "password", "type": "CONCEALED", "purpose": "PASSWORD", "populated": True}
OTP = {"id": "tfa", "type": "OTP", "label": "Authenticator", "purpose": "", "populated": True}


def item(item_id="item-a", vault: object = "vault-a", fields=(PASSWORD, OTP)):
    """``onepass item get --field-metadata --json`` row: field shape, never values."""
    return {"item_id": item_id, "title": "Example", "category": "LOGIN", "vault_id": vault,
            "urls": [{"href": "https://example.com/login"}], "additional_information": "",
            "fields": list(fields)}


@pytest.fixture
def later(monkeypatch):
    """Keep a deterministic clock for callers that assert display-cache freshness."""
    from agent.vault_backends import onepassword
    now = [1000.0]
    monkeypatch.setattr(onepassword.time, "monotonic", lambda: now[0])

    def advance():
        now[0] += onepassword._LISTING_TTL_SECONDS + 1
    return advance


@pytest.fixture
def backend():
    secrets = {"ONEPASSWORD_ACCOUNT": "personal"}  # every other name is the service token
    with patch("agent.secret_scope.get_secret",
               side_effect=lambda name, default="": secrets.get(name, "dummy-service-token")):
        backend = OnePasswordLoginBackend()
    backend._listing_key = Mock(return_value=(backend.name, "fixture", "personal", "synthetic"))
    backend._run = Mock()
    backend._read_live = Mock()
    return backend


@pytest.mark.parametrize("method,ref,value", [
    ("resolve_password", "op://{vault}/{item}/password", "dummy-password"),
    ("resolve_otp", "op://{vault}/{item}/tfa?attribute=otp", "123456"),
])
def test_handles_resolve_each_items_vault_by_exact_field(backend, method, ref, value):
    for item_id, vault_id in [("item-a", "vault-a"), ("item-b", "vault-b")]:
        backend._listing_vault_hint = Mock(return_value=vault_id)
        backend._run.reset_mock()
        backend._run.side_effect = [json.dumps(item(item_id, vault_id))]
        backend._read_live.side_effect = lambda refs, **kw: {name: value for name in refs}
        assert getattr(backend, method)("op:" + item_id) == value
        assert backend._run.call_args_list[0].args == (
            "item", "get", item_id, "--vault", vault_id, "--field-metadata", "--json")
        assert list(backend._read_live.call_args.args[0].values()) == [ref.format(vault=vault_id, item=item_id)]


def test_otp_uses_first_otp_field_under_any_label_and_section(backend):
    custom = {"id": "x9", "type": "OTP", "label": "Google 2-step", "purpose": "", "populated": True,
              "section_id": "sec1"}
    backend._listing_vault_hint = Mock(return_value="vault-a")
    backend._run.side_effect = [json.dumps(item(fields=(PASSWORD, custom)))]
    backend._read_live.return_value = {"OTP": "654321\n"}
    assert backend.resolve_otp("op:item-a") == "654321"
    assert backend._read_live.call_args.args[0] == {"OTP": "op://vault-a/item-a/sec1/x9?attribute=otp"}


def test_no_otp_field_means_no_value_read(backend):
    backend._listing_vault_hint = Mock(return_value="vault-a")
    backend._run.side_effect = [json.dumps(item(fields=(PASSWORD,)))]
    assert backend.resolve_otp("op:item-a") is None
    backend._read_live.assert_not_called()


@pytest.mark.parametrize("metadata", [
    None, item("other"), item(vault=""), item(vault=None), item(vault={"id": "vault-a"}),
    dict(item(), fields=None),
])
@pytest.mark.parametrize("method", ["resolve_password", "resolve_otp"])
def test_missing_or_invalid_metadata_never_reads_secret(backend, metadata, method):
    backend._listing_vault_hint = Mock(return_value="vault-a")
    backend._run.return_value = json.dumps(metadata) if metadata is not None else "[]"
    if method == "resolve_password":
        with pytest.raises(RuntimeError):
            backend.resolve_password("op:item-a")
    else:
        assert backend.resolve_otp("op:item-a") is None
    backend._read_live.assert_not_called()


def test_cold_missing_item_uses_one_fresh_listing(backend):
    from agent.vault_backends import onepassword
    onepassword.invalidate_listing_cache()
    backend._run.return_value = "[]"
    assert backend._listing_vault_hint("missing-item") is None
    assert backend._run.call_count == 1


def test_permission_error_naming_vault_does_not_retry_or_relist(backend):
    backend._listing_vault_hint = Mock(return_value="vault-a")
    backend._run.side_effect = RuntimeError("permission denied reading vault vault-a")
    with pytest.raises(RuntimeError, match="permission denied"):
        backend.get_meta("op:item-a")
    assert backend._listing_vault_hint.call_args_list == [call("item-a")]


def test_moved_item_retries_once_with_a_fresh_listing(backend):
    backend._listing_vault_hint = Mock(side_effect=["vault-old", "vault-new"])
    backend._run.side_effect = [
        RuntimeError("onepass failed: item_not_found: item 'item-a' was not found in live metadata"),
        json.dumps(item(vault="vault-new")),
    ]
    backend._read_live.return_value = {"P0": "dummy-password"}
    assert backend.resolve_password("op:item-a") == "dummy-password"
    assert backend._listing_vault_hint.call_args_list[0].kwargs == {}
    assert backend._listing_vault_hint.call_args_list[1].kwargs == {"fresh": True}
    assert backend._run.call_args_list[0].args == (
        "item", "get", "item-a", "--vault", "vault-old", "--field-metadata", "--json")
    assert backend._run.call_args_list[1].args == (
        "item", "get", "item-a", "--vault", "vault-new", "--field-metadata", "--json")
    assert backend._read_live.call_args.args[0] == {"P0": "op://vault-new/item-a/password"}


@pytest.mark.parametrize("method", ["resolve_password", "resolve_otp"])
def test_refresh_failure_does_not_reuse_old_vault(backend, method):
    backend._listing_vault_hint = Mock(return_value="vault-a")
    backend._run.return_value = json.dumps(item())
    assert backend.get_meta("op:item-a") is not None
    backend.discard_fill_metadata("op:item-a")
    backend._run.reset_mock()
    backend._run.side_effect = [RuntimeError("metadata unavailable")]
    if method == "resolve_password":
        with pytest.raises((RuntimeError, ValueError)):
            backend.resolve_password("op:item-a")
    else:
        assert backend.resolve_otp("op:item-a") is None
    backend._read_live.assert_not_called()


@pytest.mark.parametrize("handle", ["bw:item-a", "op:", "op:--help", "op:vault-a:item-a"])
def test_invalid_handles_fail_before_cli(backend, handle):
    with pytest.raises(ValueError):
        backend.resolve_password(handle)
    assert backend.resolve_otp(handle) is None
    backend._run.assert_not_called()
    backend._read_live.assert_not_called()


def test_fill_metadata_expires_before_secret_read(backend, monkeypatch):
    from agent.vault_backends import onepassword
    now = [1000.0]
    monkeypatch.setattr(onepassword.time, "monotonic", lambda: now[0])
    backend._listing_vault_hint = Mock(return_value="vault-a")
    backend._run.side_effect = [json.dumps(item()), json.dumps(item())]
    backend._read_live.return_value = {"P0": "dummy-password"}
    assert backend.get_meta("op:item-a") is not None
    now[0] += onepassword._FILL_METADATA_TTL_SECONDS + 1
    assert backend.resolve_password("op:item-a") == "dummy-password"
    assert backend._run.call_count == 2


def test_missing_vault_fails_closed_for_all_cli_accounts(backend):
    backend._listing_vault_hint = Mock(return_value=None)
    backend._run.side_effect = [json.dumps([item(vault="")])]
    with pytest.raises(RuntimeError):
        backend.resolve_password("op:item-a")
    backend._run.assert_not_called()
    backend._read_live.assert_not_called()


def test_fresh_backend_uses_one_cold_listing_then_verified_vault(backend):
    backend._listing_vault_hint = Mock(return_value="vault-new")
    backend._run.side_effect = [json.dumps(item(vault="vault-new"))]
    backend._read_live.return_value = {"P0": "dummy-password"}
    assert backend.resolve_password("op:item-a") == "dummy-password"
    assert backend._run.call_args_list[0].args == (
        "item", "get", "item-a", "--vault", "vault-new", "--field-metadata", "--json")


def test_otp_is_never_served_from_a_cache(backend):
    """Each code is a fresh live read; a second call reads again rather than reusing the first."""
    backend._listing_vault_hint = Mock(return_value="vault-a")
    backend._run.side_effect = [json.dumps(item()), json.dumps(item())]
    backend._read_live.side_effect = [{"OTP": "111111"}, {"OTP": "222222"}]
    assert backend.resolve_otp("op:item-a") == "111111"
    assert backend.resolve_otp("op:item-a") == "222222"
    assert backend._read_live.call_count == 2
