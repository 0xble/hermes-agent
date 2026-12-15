# Proxy request class

Fork patch identity: `proxy-request-class`. This fork-only patch supplies the CLIProxyAPI scheduling contract; a static `extra_headers` entry cannot distinguish human and background calls. No upstream equivalent was identified at `3371c03df62106a4c93a545787a471e328883d08`. Upstream [#69233](https://github.com/NousResearch/hermes-agent/pull/69233) addresses named identity for static headers, not this dynamic classification.

Read [turn-origin provenance](turn-origin-provenance.md) when adapting ingress. Preserve named provider identity across auxiliary resolution and client reuse: two entries may share a URL and credential but have different opt-ins. The scheduling hint is not authorization and does not change local admission, health, or fallback policy. Keep the [provider setup documentation](../website/docs/user-guide/configuring-models.md) and [wire regressions](../tests/agent/test_proxy_request_class.py) in sync with the proxy contract.

In-turn compression follows the parent turn’s class because it blocks the reply; standalone compression is background. Title upgrades remain background even when they inherit the profile and route context of an interactive turn. A human steer or interrupt carried over from a background turn runs interactively.

Retire when upstream can emit the same dynamic, route-scoped header without redirect leakage, or CLIProxyAPI no longer consumes it. Unset `hermes_request_class` to disable without reverting the commit.

Managed Kanban card work (`kanban_card_scope`) adds `X-Hermes-Kanban-Card: <card id>` to every unattended request in that scope, including retries, fallbacks, auxiliaries and copied-context delegates, whatever its request class. The card header is the only signal that separates card work from chat delegates and cron, which are also background, so the proxy's Kanban-only reserve keys on it. Caller-supplied copies of either header are replaced, and a redirect to another URL strips both. An operator's prompt on a live card session stays interactive with no card header. `kanban.background_request_class: true` separately opts card turns into the `background` class, which is proxy pacing and deferral; the gateway freezes that opt-in in the admitted claim's policy, keyed on the dispatcher's `kanban_card_v1` marker. Keep it off until pacing has been verified. Standalone dispatch is not covered.

Contract tests: `tests/agent/test_proxy_request_class.py`, `tests/agent/test_proxy_request_class.py::test_origin_contract_on_wire_and_redirect`, `tests/gateway/test_session_kanban.py`, and `tests/gateway/test_session_kanban_turn_recovery.py`.

The origin contract test pins the header for Kanban, goal-loop, cron, subagent and side-question turns, and that a redirect never carries it.

## Upstream sync

Base commit: the accepted release baseline in `MAINTENANCE.md` (`5c1abd257d0cc1b531ffee6e50bef0621aa49dc4` when the Kanban origin was added on 2026-12-03). Upstream had no request-class code at that baseline or at upstream `main` `f46aa83e73d30eda6dadecb5283882a78cceb11b`.

On every sync, conflict-review these files by hand, even when they merge cleanly, then run the contract tests:

- `agent/proxy_request_class.py`: origin and fork classification, redirect stripping, route opt-in.
- `gateway/session_context.py`: the accepted turn origins. An origin missing here normalizes to `unknown` and silently runs interactive.
- `gateway/session_kanban.py`: the Kanban opt-in and the worker's origin binding.
- `gateway/session_managed_worker.py`: the dispatcher-marker flag the owner forwards to the worker.
- `agent/conversation_loop.py`: origin normalization at turn start.
- Redirect guard call sites in `agent/agent_runtime_helpers.py`, `agent/auxiliary_client.py` and `agent/anthropic_adapter.py`.

## Verification

Run `scripts/run_tests.sh tests/agent/test_proxy_request_class.py tests/gateway/test_vision_preprocess.py tests/gateway/test_local_viewer_events_submit.py tests/hermes_cli/test_gateway_agent.py tests/hermes_cli/test_quiet_turn_author.py tests/tui_gateway/test_quiet_wakeup_silence.py tests/acp_adapter/test_server.py`. Check that unknown origins and user-facing calls stay interactive, only opted-in routes receive the header, and redirects do not forward it. Qualify the exact PR head with the Repository gate.

## Latest qualification

- Exact-head qualification: `scripts/check --only health` passed with 0 blocking and 0 advisory findings; the final SHA and gate result are recorded in the PR body.
- Exact-head local gate returned `GATE: PASS` with a case-sensitive `TMPDIR`; hosted run 44525535848 remains the PR gate reference.
