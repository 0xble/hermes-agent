"""Synthetic enrollment values only."""
import json

import pytest

from agent import redact
from agent.redact_enrollment import redact_enrollment

SEED = "ABCDEFGH234567AB"
SCRUBS = [redact.redact_sensitive_text, redact.redact_derived_text]


@pytest.fixture(autouse=True)
def _redaction_off(monkeypatch):
    # Enrollment masking must hold even when the user turned ordinary secret redaction off.
    monkeypatch.setattr(redact, "_redact_enabled", lambda: False)


@pytest.mark.parametrize("scrub", SCRUBS)
@pytest.mark.parametrize("text", [
    f"otpauth://totp/Example:demo?secret={SEED}&issuer=Example",
    f"OTPAUTH://TOTP/Example?Secret={SEED.lower()}",
    f"otpauth-migration://offline?data={SEED}",
    f"https://chart.example.test/qr?chl=otpauth%3A%2F%2Ftotp%2FExample%3Fsecret%3D{SEED}",
    f"https://example.test/2fa/setup?user=demo&secret={SEED}",
    f"https://example.test/2fa/setup?user=demo&amp;secret={SEED}",
])
def test_raw_and_serialized(scrub, text):
    for payload in (text, json.dumps({"text": text}), json.dumps({"text": f"line\n{text}\twrapped"})):
        result = scrub(payload)
        assert SEED not in result and SEED.lower() not in result
        if payload.startswith("{"):
            json.loads(result)  # every JSON escape survives masking


def test_json_escaped_ampersand():
    text = '{"url": "https://example.test/setup?user=demo\\u0026secret=' + SEED + '"}'
    result = redact_enrollment(text)
    assert SEED not in result and json.loads(result)["url"].endswith("secret=[REDACTED]")


def test_uri_bounded_by_quotes_and_escapes():
    text = json.dumps({"a": f"otpauth://totp/x?secret={SEED}", "b": "kept"})
    assert json.loads(redact_enrollment(text)) == {"a": "[REDACTED]", "b": "kept"}


@pytest.mark.parametrize("text", [
    "dict(parent.scope, **child, secret=secret) if secret == expected else None",
    'url = base + "?secret=" + value',
    "The authenticator app shows a 6-digit code.",
    "ABCDEFGH234567AB is an ordinary identifier here.",
])
def test_unrelated_text(text):
    assert redact_enrollment(text) == text
    assert redact.redact_sensitive_text(text, code_file=True) == text


def test_registered_value_first():
    value = "firstpart;remainingpart"
    redact.register_vault_redaction_value(value)
    try:
        assert "remainingpart" not in redact.redact_sensitive_text("?secret=" + value)
    finally:
        redact.clear_vault_redaction_values()
