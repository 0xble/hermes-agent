import json

import pytest

from agent import redact


@pytest.mark.parametrize("template", [
    "otpauth://totp/example?secret={}&issuer=demo", "?secret={}&ok=yes",
    "setup-key: {}", "{} (authenticator)", "2FA\nAXTextField {}", "TOTP: {}",
])
@pytest.mark.parametrize("scrub", [redact.redact_sensitive_text, redact.redact_derived_text])
def test_enrollment(monkeypatch, template, scrub):
    monkeypatch.setattr(redact, "_redact_enabled", lambda: False)
    for seed in ("ABCDEFGH234567AB", "abcdefgh234567ab" * 2):
        result = scrub(json.dumps({"text": template.format(seed)}))
        assert seed not in result and "otpauth://" not in result
        assert json.loads(result)["text"] in {template.format("[REDACTED]"), "[REDACTED]", "?secret=***&ok=yes"}


def test_unrelated_text():
    from agent.redact_enrollment import redact_enrollment
    text = "ABCDEFGH234567AB " + "-" * 200 + " TOTP ABCDEFGH234567A"
    assert redact_enrollment(text) == text
