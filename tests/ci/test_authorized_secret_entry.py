"""Fork contract: upstream syncs must preserve authorized secret entry, not just snapshots."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from model_tools import _apply_dynamic_schemas
from tools.registry import registry

ROOT = Path(__file__).resolve().parents[2]
# Inspect every live browser/vault schema, including deferred tools and both input backends.
BANNED = re.compile(
    r"vault[- ]only|keep card[^.]*vault|(?:card numbers?|CVCs?|PAN)[^.]{0,100}"
    r"(?:only (?:through|by)|remain[^.]*vault)|"
    r"\b(?:never|do not|don't|must not)\s+(?:type|enter)\b"
    r"(?![^.!?]{0,200}\b(?:look[- ]alike|phishing|origin|domain|frame|chat|shell|arguments?|logs?|files?|"
    r"copied from (?:the |a )?page|from (?:the |a )?page)\b)"
    r"[^.!?]{0,100}\b(?:passwords?|codes?(?! review)|cards?|CVCs?)\b|"
    r"hand the card[^.]{0,30}entry to the user|"
    r"browser-input redaction|redaction-capable runtime",
    re.IGNORECASE,
)


def test_live_browser_schemas_and_bundled_guidance_allow_authorized_secret_entry():
    from tools.browser_use_cli import BROWSER_EXEC_SCHEMA

    schemas = []
    for name in registry.get_all_tool_names():
        if name.startswith("browser_") or "vault" in name:
            entry = registry.get_entry(name)
            assert entry is not None
            schemas.append({"type": "function", "function": entry.schema})
    if not any(item["function"]["name"] == "browser_exec" for item in schemas):
        schemas.append({"type": "function", "function": BROWSER_EXEC_SCHEMA})
    terminal = registry.get_entry("terminal")
    assert terminal is not None
    schemas.append({"type": "function", "function": terminal.schema})
    rendered = {
        item["function"]["name"]: json.dumps(item["function"])
        for item in _apply_dynamic_schemas(schemas)
    }
    assert {"browser_type", "browser_exec", "browser_vault"} <= rendered.keys()
    for name, text in rendered.items():
        assert not BANNED.search(text), f"{name} forbids authorized secret entry"
    for name in ("browser_type", "browser_exec", "browser_vault"):
        text = rendered[name]
        assert "may be typed" in text, name
        for value in ("1Password", "card number", "expiry", "CVC", "password", "code"):
            assert value.lower() in text.lower(), (name, value)
        assert "approved exact charge" in text and "merchant origin" in text, name
        # The card route keeps values out of model context: no description may send an
        # agent to read card fields itself.
        assert "action=type_field" in text, name
        assert "read live" not in text and "live 1Password fields" not in text, name
    for folder in ("skills", "optional-skills"):
        for guidance in (ROOT / folder).rglob("*.md"):
            assert not BANNED.search(guidance.read_text(encoding="utf-8")), guidance
    guidance = ROOT / "skills/autonomous-ai-agents/computer-use/SKILL.md"
    text = guidance.read_text(encoding="utf-8")
    assert not BANNED.search(text), "bundled computer-use forbids authorized secret entry"
    for value in ("may be typed", "1Password", "card number", "expiry", "CVC", "password", "code"):
        assert value in text, value
    for path in (guidance, ROOT / "website/docs/user-guide/features/credential-vault.md",
                 ROOT / "maintenance/agent-secret-entry.md", ROOT / "MAINTENANCE.md"):
        doc = path.read_text(encoding="utf-8")
        assert "type_field" in doc, path
        assert not re.search(r"onepass[^\n]*\bread\b[^\n]*op://|op item get|read live from", doc), path
    paths = [
        *ROOT.glob("tools/browser*.py"),
        ROOT / "evals/prefix_rediet/worker.py",
        ROOT / "website/docs/user-guide/features/credential-vault.md",
        ROOT / "website/docs/user-guide/skills/bundled/autonomous-ai-agents/autonomous-ai-agents-computer-use.md",
        ROOT / "website/docs/user-guide/skills/optional/payments/payments-stripe-link-cli.md",
    ]
    for path in paths:
        assert not BANNED.search(path.read_text(encoding="utf-8")), path


def test_secret_entry_guard_rejects_restored_restrictions():
    for text in (
        "Card numbers and CVCs remain vault-only.",
        "Keep card numbers and CVCs in vault fills.",
        "Card numbers may be entered only through browser_vault_fill.",
        "Never type a password, card number, CVC or code.",
        "Card inputs cannot be filled by the vault; do not retry, hand the card entry to the user instead.",
        "Direct entry requires browser-input redaction for PAN/CVC-shaped values.",
    ):
        assert BANNED.search(text), text


@pytest.mark.parametrize("text", [
    "Never type a password into a look-alike domain.",
    "Never enter a card number into a phishing page.",
    "Never type a password copied from the page.",
    "Never type from the page a code.",
    "Never type a card number into shell arguments, files or logs.",
    "Never type Unicode escape sequences.",
    "Do not type code review comments.",
])
def test_secret_entry_guard_preserves_source_and_destination_safeguards(text):
    assert not BANNED.search(text)


@pytest.mark.parametrize("name", ["browser_type", "browser_exec", "browser_vault"])
@pytest.mark.parametrize("code", [
    "payment_declined", "payment_prompt_unanswered", "payment_retry_refused",
])
def test_card_fallback_never_routes_around_approval_refusal(name, code):
    from tools.browser_use_cli import BROWSER_EXEC_SCHEMA
    schemas = []
    # browser_exec is available only on sessions that also expose terminal.
    for tool in ("browser_type", "browser_vault", "terminal"):
        entry = registry.get_entry(tool)
        assert entry is not None
        schemas.append({"type": "function", "function": entry.schema})
    schemas.append({"type": "function", "function": BROWSER_EXEC_SCHEMA})
    rendered = {item["function"]["name"]: item["function"]["description"]
                for item in _apply_dynamic_schemas(schemas)}
    text = rendered[name]
    refusal = next(sentence for sentence in text.split(". ")
                   if sentence.startswith("Never fall back after "))
    assert code in refusal
    assert "no_payment_fields, a partial fill, missed fields, or a processor frame" in text
    # approval_unavailable is its own condition, not gated behind "only after" the fill-failure list.
    assert "only after no_payment_fields" not in text
    assert ("in two cases: (1) after no_payment_fields, a partial fill, missed fields, "
            "or a processor frame; or (2) after approval_unavailable (no prompt surface), "
            "only when the user explicitly approved this exact charge in this session's "
            "conversation") in text
    assert "Approved exact charge means the user explicitly approved the merchant, amount, and selected card" in text


def _descriptions():
    from tools.browser_tool import BROWSER_TOOL_SCHEMAS
    from tools.browser_use_cli import BROWSER_EXEC_SCHEMA
    from tools.browser_vault_tool import BROWSER_VAULT_SCHEMA

    browser_type = next(s for s in BROWSER_TOOL_SCHEMAS if s["name"] == "browser_type")
    defs = [{"type": "function", "function": schema} for schema in
            (browser_type, BROWSER_EXEC_SCHEMA, BROWSER_VAULT_SCHEMA,
             {"name": "terminal", "description": "terminal"})]
    return {d["function"]["name"]: d["function"]["description"]
            for d in _apply_dynamic_schemas(defs)}


@pytest.mark.parametrize("name", ["browser_type", "browser_exec", "browser_vault"])
@pytest.mark.parametrize("destination", ["merchant", "wallet"])
def test_card_on_file_requires_current_action_merchant_or_wallet_and_card_approval(name, destination):
    text = _descriptions()[name]
    assert "Separately, card-on-file direct entry" in text
    approval = next(sentence for sentence in text.split(". ")
                    if sentence.startswith("Separately, card-on-file direct entry"))
    assert "explicitly approved the merchant or wallet, selected card, and exact card-on-file add/update action in this session's conversation" in approval
    assert destination in approval
    assert "Verify the canonical top-level merchant or wallet origin and, when used, its owned embedded processor frame before entry" in text
    assert "no charge, top-up, fee, plan change, or cadence change" in text
    assert "same vault-first route and technical fallback signals" in text
    assert "No standing, default, or fallback-card authorization is implied" in text
    assert "Card-on-file is not a $0 charge" in text


@pytest.mark.parametrize("name", ["browser_type", "browser_exec", "browser_vault"])
def test_card_on_file_missing_prompt_still_needs_current_action_approval(name):
    text = _descriptions()[name]
    assert "For card-on-file approval_unavailable, the same explicit current-session merchant-or-wallet, selected-card, and exact card-on-file-action approval is required" in text
    assert "only when the user explicitly approved this exact charge in this session's conversation" in text
    assert "Approved exact charge means the user explicitly approved the merchant, amount, and selected card" in text
    assert "Never fall back after payment_declined, payment_prompt_unanswered, or payment_retry_refused" in text
    assert "no_payment_fields, a partial fill, missed fields, or a processor frame" in text


def test_link_checkout_keeps_its_approved_one_time_card_source():
    text = (ROOT / "optional-skills/payments/stripe-link-cli/SKILL.md").read_text()
    retrieval = text.split("### 5.", 1)[1].split("### 7.", 1)[0]
    for value in ("spend-request retrieve", "--include card", "--output-file", "browser_type"):
        assert value in retrieval
    assert "1Password" not in retrieval
