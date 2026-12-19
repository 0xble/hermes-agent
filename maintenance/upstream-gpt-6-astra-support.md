# GPT-6 Astra backport retirement

Fork patch identity: `upstream-gpt-6-astra-support`.
Contract tests: `tests/agent/test_gpt62_support.py`, `tests/hermes_cli/test_openai_cost_safe_defaults.py`.

The release contains the original commits for model discovery, pricing, reasoning effort,
developer prompts and the Astra picker entry (`6ce54ebe2053`). The backport is retired.
Keep this record for the historical commit trailers. Reapplying the earlier picker logic
would discard the release’s verified context variants and duplicate the pricing rules.
