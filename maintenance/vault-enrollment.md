# Vault enrollment

- Fork patch identity: `vault-enrollment`.

Contract tests: `tests/tools/test_vault_window_guard.py`, `tests/agent/test_redact_enrollment.py`.

An authenticator setup key once reached a transcript because a worker drove the 1Password desktop app: its screen capture and a typed argument carried the key. Two boundaries stop that.

1. Desktop input and capture never reach a 1Password window. A window is identified by the owning application the driver reports (app name, bundle id), never by its title. Before the driver acts, the requested app, the frontmost window and any window tied with it, the resolved target and, for a full-screen composite, every visible window are checked on the inventory of the node that will act. Follow-up captures are checked the same way. An empty inventory, or an exact pid/window pair it does not list, is refused because nothing shows its owner. A window with no reported owner is not refused: cua-driver on Linux reports none for ordinary windows. The approval summary of a `type` action gives a character count, not the text. Use onepass or browser_vault instead, and only the browser route for passkey selection.
2. `otpauth://` and `otpauth-migration://` URIs (also percent-encoded inside another URL) and `secret=` URL query values are masked in model-visible text even when ordinary redaction is disabled. This covers every `redact_sensitive_text` caller and every text part of a `computer_use` result, including multimodal summaries, action payloads and error text, without touching image data.

Free-text setup keys and enrollment pages in other apps, such as a browser setup page, are out of scope: no title, label or Base32 shape separates them reliably from ordinary content. Earlier revisions tried contextual Base32 detection and withholding frames whose text looked like enrollment. Every review round found another text surface or encoding that slipped through, and the label requirement withheld ordinary screenshots, so both were removed.

After upstream changes to window discovery, dispatch or redaction, run `scripts/run_tests.sh tests/tools/test_vault_window_guard.py tests/agent/test_redact_enrollment.py` with synthetic fixtures only. Retire this patch when upstream enforces both boundaries and passes those checks.
