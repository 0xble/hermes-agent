# Vault enrollment

- Fork patch identity: `vault-enrollment`.

Contract tests: `tests/tools/test_vault_window_guard.py`, `tests/agent/test_redact_enrollment.py`.

Keep desktop input and capture away from 1Password. Check the requested app, the frontmost window on the selected node and the resolved target, including follow-up captures. Use the browser route for passkey selection. Enrollment material must be masked even when ordinary redaction is disabled.

After upstream changes to window discovery, dispatch or redaction, run `scripts/run_tests.sh tests/tools/test_vault_window_guard.py tests/agent/test_redact_enrollment.py` with synthetic fixtures only. Retire this patch when upstream enforces both boundaries and passes those checks.
