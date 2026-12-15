# Cron dependency timeouts

Patch identity: `cron-dependency-timeout`.

## Behavior

A detached cron run that times out waiting on a dependency names that dependency (the
gateway handshake or the model proxy) instead of reporting a bare `TimeoutError: timed out`.
A model-proxy outage that stalls several jobs at once opens one shared incident rather than one
per job. A job's own wall-clock timeout still belongs to that job.

A timeout is named a model-proxy outage only when the exception chain carries the HTTP request
that timed out and that request went to the configured loopback proxy. A loopback `base_url`
alone is not proof: a bare `TimeoutError: timed out` from a tool or the job's own code stays a
`timeout` incident for that job.

A 503 (`auth_unavailable` or overloaded) is named a model-proxy outage only with the same kind
of proof: the exception chain carries a request to the configured loopback proxy, or it carries
no request and is the agent's own reported failure (retries exhausted on its model route, raised
by the scheduler through `agent_reported_failure`). A matching 503 whose request went elsewhere,
or a bare one from a tool or the job's own code, stays that job's failure.

The shared incident (`job_id="dependency"`) follows the ordinary alert rule: only an `alerted`
row (a notice actually reached the operator) inside `cron.failure_repeat_alert_hours` quiets the
other jobs. A `detected` row is never withheld, so an undelivered first notice cannot silence
the outage. No single job's recovery resolves the shared row, so an open one that has seen no
failure for `DEPENDENCY_OUTAGE_GAP_SECONDS` re-opens as `detected` on the next failure and pages
again as a new outage.

A recurring job whose agent reported such a 503 status from its configured loopback model proxy,
in a turn whose tool tally shows no dispatched tool, is re-run on the bounded model-unreachable ladder (5, 15, 30
minutes) in `cron/unreachable_retry.py`, and its failure notice waits for the ladder. The route's
status decides: a structured status code wins, else the outermost explicit status field, so a
wrapped upstream 503 under another status or a 503 inside an ID alerts. A bare leading code
counts only with a separator or its own standard reason phrase (`502 Bad Gateway: ...`). An
agent-reported failure with an explicit status takes this gate even when its text carries DNS or
network wording, and only an agent-reported failure with no status falls back to the transport
class. A provider response with an HTTP status keeps that status and its body in the agent's
failure summary (`agent/api_error_summary.py`) even when the body quotes an upstream DNS error,
so a loopback 503 is not rewritten into the offline hint. The turn may already have
made model calls, so a re-run can spend model tokens again but cannot repeat a tool. A 503 that
wraps an upstream credit or billing wall, a turn that ran any tool, a turn on a runtime whose
tools bypass the tally (the codex app-server, including a codex turn that failed over), and jobs the ladder already
excludes (pre-run script, monitor source, scoped manual run, run-now) keep the immediate alert. An untallied runtime is excluded from every ladder, including the
transport and locked-session-store classes, because no cause can prove its native tools did not run.
Before this, one overloaded minute on the shared proxy failed a daily payroll check until the
next day (2026-12-07 to 12-09).

Source surfaces: `cron/dependency_timeout.py`, `cron/incidents.py`, `cron/scheduler.py`,
`cron/unreachable_retry.py`, `agent/api_error_summary.py`,
`cron/scheduler_authority.py`, `hermes_cli/gateway_client.py`,
`hermes_cli/gateway_runtime_discovery.py`. Landed from
https://github.com/0xble/hermes-agent/pull/1271.

## Retirement

Retire when upstream names the stalled dependency in detached cron failures and deduplicates a
shared dependency outage into one incident. Roll back by reverting this logical patch.

Contract tests: `tests/cron/test_dependency_timeout.py`,
  `tests/cron/test_unreachable_retry.py::test_agent_reported_model_route_503_is_rerun_only_before_any_tool`,
  `tests/cron/test_unreachable_retry.py::test_a_503_not_reported_by_the_agent_route_is_not_rerun`,
  `tests/cron/test_unreachable_retry.py::test_retry_requires_loopback_and_explicit_503`,
  `tests/cron/test_unreachable_retry.py::test_structured_status_outranks_status_text`,
  `tests/cron/test_unreachable_retry.py::test_runtime_without_tool_tally_is_not_rerun`,
  `tests/cron/test_unreachable_retry.py::test_agent_reported_http_status_with_network_text_takes_the_503_gate`,
  `tests/cron/test_unreachable_retry.py::test_agent_reported_network_failure_without_status_keeps_transport_retry`,
  `tests/cron/test_unreachable_retry.py::test_quoted_status_field_is_the_outer_status`,
  `tests/cron/test_unreachable_retry.py::test_untallied_runtime_never_enters_any_ladder`,
  `tests/cron/test_unreachable_retry.py::test_proxy_503_quoting_upstream_dns_text_survives_the_summarizer`,
  `tests/agent/test_summarize_api_error.py::test_http_status_response_quoting_dns_text_keeps_status_and_body`.