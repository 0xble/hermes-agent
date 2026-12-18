# Telegram typing refresh

Patch identity: `telegram-typing-refresh-4500ms` (retired).

The personal profile
uses `platforms.telegram.typing_indicator: false`. Tool progress and the
cleanup of progress messages are independent display settings.

Use the native refresh and post-send behavior for profiles that enable
typing. Keep the shared chat flood window and never send a typing request
when the indicator is disabled.

Contract tests: `tests/gateway/test_typing_refresh_interval.py`,
  `tests/gateway/test_telegram_typing_retrigger.py`,
  `tests/gateway/test_telegram_chat_outbound_budget.py`.
