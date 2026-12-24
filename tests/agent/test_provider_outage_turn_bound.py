"""Turn-wide bound for an all-routes connect/TTFB outage, and true totals in the banner.

Regression for the 2026-12-05/06 egress outage: every route went through a local proxy
(127.0.0.1:8317) whose upstream dial timed out (~540 s per attempt, under the 900 s local
prefill grace), so routes x retries x auto-recovery cycles took a turn ~2 h to fail
(p50 8,062 s over 78 sessions). Contracts here:

* ``agent.auto_recovery_max_wall_seconds`` bounds the WHOLE transient-outage loop of one turn (same-route retries, primary-transport rebuild,
  fallback repeats and ladder cycles), accumulated in ``agent._recovery_totals`` from the
  first transient failure, across fresh per-attempt ``TurnRetryState`` re-entries;
* the terminal result carries those true totals, never the last cycle's count;
* a local endpoint declaring ``capabilities.concurrent_requests`` (a proxy/gateway fronting
  hosted models, not a single-slot local inference server) gets cloud TTFB/stale patience,
  not the 900 s local prefill grace; a plain local endpoint keeps the grace.
"""
import math
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.error_classifier import classify_api_error
from agent.turn_api_error import settle_unrecovered_error
from agent.turn_retry_state import TurnRetryState

PROXY_URL = "http://127.0.0.1:8317/v1"
DIAL_TIMEOUT = "dial tcp 198.18.1.30:443: operation timed out"


class _Err(Exception):
    def __init__(self, status_code, message, headers=None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.response = SimpleNamespace(headers=headers or {})
        self.body = None


class _Agent:
    log_prefix = ""
    verbose = False
    provider = "custom:claude-proxy"
    platform = "cli"
    _credential_pool = None
    _current_streamed_assistant_text = ""
    _interrupt_requested = False
    sleep_outcome = None

    def __init__(self, *, cycles=5, max_wall_s=300.0, primary_recovers=False):
        self.statuses, self.waits, self.activated = [], [], []
        self._retry_status_buffer = []
        self._auto_recovery_cycles = cycles
        self._auto_recovery_max_wall_s = max_wall_s
        self._recovery_totals = None
        self._primary_recovers = primary_recovers
        self.primary_recovery_calls = 0

    def _has_pending_fallback(self):
        return False

    def _try_activate_fallback(self, **kwargs):
        self.activated.append(True)
        return False

    def _try_recover_primary_transport(self, *a, **k):
        self.primary_recovery_calls += 1
        return self._primary_recovers

    def _has_content_after_think_block(self, text):
        return bool(text.strip())

    def _emit_diagnostic_status(self, text):
        self.statuses.append(str(text))

    def _buffer_diagnostic_status(self, text):
        self._retry_status_buffer.append(("status", str(text)))

    def _flush_status_buffer(self):
        self.statuses.extend(text for kind, text in self._retry_status_buffer if kind == "status")
        self._retry_status_buffer.clear()

    def _emit_diagnostic_wait(self, text):
        self.waits.append(str(text))

    def _summarize_api_error(self, error):
        return str(error)

    def _client_log_context(self):
        return ""

    def clear_interrupt(self, **kwargs):
        return False

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class _Clock:
    """Drive request timestamps and outage accounting from the same elapsed seconds."""

    def __init__(self):
        self.now = 0.0

    def time(self):
        return 1_700_000_000.0 + self.now

    def monotonic(self):
        # Keep the ledger origin nonzero, as it is on a running machine.
        return 1_000.0 + self.now


@pytest.fixture
def clock(monkeypatch):
    from agent import turn_recovery_autorecover as ladder

    manual = _Clock()
    monkeypatch.setattr(ladder, "time", manual)
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 0.0)
    return manual


def _settle_once(agent, err, retry, retry_count, terminal_kwargs):
    classified = classify_api_error(err, provider=agent.provider)

    def _capture(*args, **kwargs):
        terminal_kwargs.append(kwargs)
        return {"failed": True}

    with patch("agent.conversation_loop._credential_refresh_profile", lambda a: None), \
            patch("agent.conversation_loop._arm_fallback_restart", lambda a, m, s, r: s), \
            patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", lambda agent, *a, **k: agent.sleep_outcome), \
            patch("agent.turn_api_error.max_retries_exhausted_result", _capture), \
            patch("agent.turn_api_error.nonretryable_client_error_result", lambda *a, **k: {"failed": True, "nonretryable": True}):
        return settle_unrecovered_error(
            agent, api_error=err, classified=classified, _retry=retry, status_code=err.status_code,
            error_msg=str(err).lower(), is_context_length_error=False, is_rate_limited=False,
            _is_zai_coding_overload=False, _provider=agent.provider, _base=PROXY_URL, _model="m",
            messages=[], api_messages=[], api_kwargs=None, active_system_prompt=None,
            conversation_history=None, approx_tokens=0, retry_count=retry_count, max_retries=3,
            compression_attempts=0, api_call_count=1,
        )


def _drive_outage(agent, clock, *, attempt_cost_s=60.0, max_attempts=60):
    """Drive the real settle path the way the loop does: retry_count 1..3 per cycle, the same
    TurnRetryState across a ladder ``continue``, and a fresh one when the outer loop restarts
    (``break``: fallback/steer re-entry), until terminal."""
    terminal_kwargs: list[dict] = []
    retry = TurnRetryState()
    retry_count = 0
    attempts = 0
    verdict = None
    for _ in range(max_attempts):
        clock.now += attempt_cost_s  # this attempt burned attempt_cost_s before failing
        agent._current_api_request_started_at = clock.time() - attempt_cost_s  # stamped by the loop
        attempts += 1
        retry_count += 1
        verdict = _settle_once(agent, _Err(503, DIAL_TIMEOUT), retry, retry_count, terminal_kwargs)
        if verdict.action == "return":
            break
        if verdict.action == "break":
            retry = TurnRetryState()  # outer-loop re-entry resets the per-attempt state
            retry_count = 0
        elif verdict.action == "continue":
            retry_count = 0
        else:  # fallthrough: same-cycle backoff retry
            retry_count = verdict.retry_count
    return verdict, attempts, terminal_kwargs


def test_all_routes_connect_timeout_fails_within_turn_bound(clock):
    """60 s per attempt, 300 s wall bound: the turn must terminate at the bound (plus the
    one in-flight attempt that crosses it), not after routes x retries x 5 ladder cycles."""
    agent = _Agent(cycles=5, max_wall_s=300.0)
    verdict, attempts, terminal_kwargs = _drive_outage(agent, clock, attempt_cost_s=60.0)

    assert verdict is not None and verdict.action == "return", "turn never terminated"
    assert attempts <= 6, f"bound is 300s at 60s/attempt, drove {attempts} attempts"
    assert clock.now <= 300.0 + 60.0
    assert len(terminal_kwargs) == 1
    assert terminal_kwargs[0]["recovery_attempts"] == attempts, "banner must carry TRUE totals"
    assert terminal_kwargs[0]["recovery_wall_s"] == pytest.approx(attempts * 60.0, abs=1.0)
    agent._flush_status_buffer()
    assert any("gave up" in s and f"{attempts} attempts" in s for s in agent.statuses), agent.statuses


def test_no_retry_starts_past_the_bound_after_a_backoff(clock, monkeypatch):
    """A failure at t=299 s with a 30 s backoff must settle the outage now: sleeping 1 s and then
    starting another attempt would put a fresh connect timeout entirely past the bound."""
    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 30.0)
    agent = _Agent(cycles=5, max_wall_s=300.0)
    terminal_kwargs: list[dict] = []
    clock.now = 299.0
    agent._current_api_request_started_at = clock.time() - 299.0
    verdict = _settle_once(agent, _Err(503, DIAL_TIMEOUT), TurnRetryState(), 1, terminal_kwargs)

    assert verdict.action == "return", f"a retry was scheduled past the bound: {verdict.action}"
    assert terminal_kwargs[0]["recovery_attempts"] == 1
    assert terminal_kwargs[0]["recovery_wall_s"] == pytest.approx(299.0, abs=1.0)


def test_wall_bound_overrides_ladder_cycles_and_skips_rebuild(clock):
    """With cycles=99 the 300 s outage bound still ends the turn, and the primary-transport
    rebuild (which restarts the whole retry cycle) is not offered once the bound is spent."""
    agent = _Agent(cycles=99, max_wall_s=300.0, primary_recovers=True)
    verdict, attempts, terminal_kwargs = _drive_outage(agent, clock, attempt_cost_s=100.0)

    assert verdict.action == "return"
    assert attempts == 3
    assert terminal_kwargs[0]["recovery_attempts"] == 3
    assert agent.primary_recovery_calls == 0, "rebuild must not restart a bound-spent cycle"


def test_unbounded_config_keeps_the_existing_ladder(clock):
    """0 removes the bound: the turn runs the configured retries and ladder cycles as before."""
    agent = _Agent(cycles=2, max_wall_s=0)
    verdict, attempts, _ = _drive_outage(agent, clock, attempt_cost_s=60.0)
    assert verdict.action == "return"
    assert attempts == 3 * (1 + 2), "3 retries in the first cycle and in each of 2 ladder cycles"


def test_nontransient_error_opens_no_outage_ledger(clock):
    agent = _Agent()
    terminal_kwargs: list[dict] = []
    verdict = _settle_once(agent, _Err(401, "Incorrect API key provided"), TurnRetryState(), 1, terminal_kwargs)
    assert verdict.action == "return"
    assert agent._recovery_totals is None


@pytest.mark.parametrize("agent_cfg, expected", [
    ({}, 300.0),  # minutes, not hours
    ({"auto_recovery_max_wall_seconds": 90}, 90.0),
    ({"auto_recovery_max_wall_seconds": 0}, math.inf),
    ({"auto_recovery_max_wall_seconds": "junk"}, 300.0),
])
def test_wall_bound_reads_config_yaml(tmp_path, monkeypatch, agent_cfg, expected):
    """The bound comes from a real config.yaml ``agent.*`` (no env override): 0 removes it and
    an unparseable value keeps the default."""
    from agent.turn_recovery_autorecover import auto_recovery_max_wall_seconds

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(tmp_path / "managed"))
    body = "".join(f"  {key}: {value}\n" for key, value in agent_cfg.items())
    (tmp_path / "config.yaml").write_text(f"agent:\n{body}" if body else "model: test/model\n", encoding="utf-8")
    assert auto_recovery_max_wall_seconds(SimpleNamespace()) == expected


@pytest.mark.parametrize("providers, expected", [
    # Local proxy fronting hosted models: declares concurrency -> no local prefill grace.
    ({"claude-proxy": {"api": PROXY_URL, "capabilities": {"concurrent_requests": True}}}, False),
    # Plain local inference server: keeps the grace.
    ({"ollama": {"api": PROXY_URL}}, True),
    ({"ollama": {"api": PROXY_URL, "capabilities": {"concurrent_requests": False}}}, True),
    # A declaration on a different endpoint says nothing about this one.
    ({"other": {"api": "http://10.0.0.2:8317/v1", "capabilities": {"concurrent_requests": True}}}, True),
    # Nothing configured: today's behaviour (grace) is preserved.
    ({}, True),
])
def test_local_proxy_declaring_concurrency_gets_no_prefill_grace(providers, expected):
    from agent.process_transport import waits_like_local

    with patch("hermes_cli.config.load_config_readonly", return_value={"providers": providers}):
        assert waits_like_local(PROXY_URL, "custom:claude-proxy") is expected
    # A hosted endpoint never waited like local in the first place.
    assert waits_like_local("https://api.anthropic.com/v1", "anthropic") is False


# --- integration: the real run_conversation loop across a fallback chain --------------------

class APITimeoutError(Exception):
    """Named like the OpenAI SDK transport error, so the classifier and fast failover see a timeout."""


_ROUTES = [("custom:claude-proxy", "opus"), ("custom:claude-proxy", "sonnet"), ("custom:openai-proxy", "muse")]


def _chain_agent(platform: str):
    from unittest.mock import MagicMock

    from run_agent import AIAgent

    fallback = [{"provider": p, "model": m, "base_url": PROXY_URL} for p, m in _ROUTES[1:]]
    with patch("model_tools.get_tool_definitions", return_value=[]), \
            patch("model_tools.check_toolset_requirements", return_value={}), \
            patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()):
        agent = AIAgent(
            api_key="proxy-key-abcdef12", base_url=PROXY_URL, provider=_ROUTES[0][0], model=_ROUTES[0][1],
            platform=platform, quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model=fallback,
        )
    agent.client = MagicMock()
    agent._api_max_retries = 3
    agent._auto_recovery_cycles = 5
    agent._auto_recovery_max_wall_s = 300.0
    return agent


@pytest.mark.parametrize("platform", ["cli", "subagent"])
def test_all_routes_connect_timeout_turn_fails_within_bound_through_the_real_loop(platform):
    """Every route dial-times out after 60 s. The real loop walks primary -> fallbacks -> ladder.
    No attempt may start past the 300 s bound except the first attempt on a route not yet tried,
    so the turn ends within bound + one attempt per route, and the result counts every physical
    attempt on every route and the whole wall time. Unbounded, this turn ran 3 routes x 3
    retries x (1 + 5 ladder cycles) attempts."""
    from unittest.mock import MagicMock

    import agent.turn_recovery_autorecover as ladder

    agent = _chain_agent(platform)
    clock = _Clock()
    calls: list[tuple[str, float]] = []

    def fake_api_call(api_kwargs):
        calls.append((agent.model, clock.now))
        clock.now += 60.0
        agent._current_api_request_started_at = clock.time() - 60.0  # the dial burned 60 s
        if len(calls) > 200:
            raise AssertionError("retry loop did not terminate")
        raise APITimeoutError(f"Request timed out. {DIAL_TIMEOUT}")

    def fake_backoff(agent_, wait, *args, **kwargs):
        clock.now += wait

    fb_client = MagicMock()
    fb_client.api_key, fb_client.base_url = "proxy-key-abcdef12", PROXY_URL
    fb_client._custom_headers = fb_client.default_headers = None
    with patch("agent.retry_utils.jittered_backoff", side_effect=lambda attempt, **k: min(2.0 ** attempt, 60.0)), \
            patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call), \
            patch.object(agent, "_persist_session"), patch.object(agent, "_save_trajectory"), \
            patch.object(agent, "_cleanup_task_resources"), \
            patch.object(ladder, "time", clock), \
            patch("agent.fallback_cooldown._monotonic", clock.monotonic), \
            patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=fake_backoff), \
            patch("agent.turn_interrupt_exit.interruptible_backoff_sleep", side_effect=fake_backoff), \
            patch("agent.agent_runtime_helpers.time.sleep"), \
            patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()), \
            patch("agent.auxiliary_client.resolve_provider_client", return_value=(fb_client, "m")), \
            patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m), \
            patch("agent.model_metadata.get_model_context_length", return_value=200000):
        result = agent.run_conversation("hello")

    assert result["completed"] is False
    assert {model for model, _ in calls} == {model for _, model in _ROUTES}, "every route got its attempt"
    late = [(i, model) for i, (model, started) in enumerate(calls) if started >= 300.0]
    assert all(model not in {m for m, _ in calls[:i]} for i, model in late), f"repeat attempt past the bound: {calls}"
    turn_wall_s = clock.now - _Clock().now
    assert turn_wall_s <= 300.0 + len(_ROUTES) * 60.0, f"turn took {turn_wall_s:.0f}s: {calls}"
    assert result["recovery_attempts"] == len(calls), "true totals: every attempt on every route"
    assert result["recovery_wall_s"] == pytest.approx(turn_wall_s, abs=1.0)


@pytest.mark.parametrize(("capabilities", "stale_line", "expected_stale"), [
    # Proxy fronting hosted models: the cloud stale budget (180 s, floored per model), not 900 s.
    ("    capabilities:\n      concurrent_requests: true\n", "", None),
    # Single-slot local server: keeps the 900 s local prefill grace.
    ("", "", 900.0),
])
def test_concurrent_local_proxy_watchdog_uses_cloud_patience(capabilities, stale_line, expected_stale):
    """The real streaming watchdog resolution reads the provider entry from config.yaml: a loopback
    proxy declaring ``concurrent_requests`` is cut at cloud patience when its upstream dial hangs."""
    from agent.chat_completion_helpers import _StreamingCall
    from hermes_constants import get_hermes_home
    from run_agent import AIAgent

    (get_hermes_home() / "config.yaml").write_text(
        f"providers:\n  claude-proxy:\n    base_url: {PROXY_URL}\n{capabilities}{stale_line}"
    )
    with patch("model_tools.get_tool_definitions", return_value=[]), \
            patch("model_tools.check_toolset_requirements", return_value={}):
        agent = AIAgent(provider="custom:claude-proxy", model="claude-sonnet-5-5", api_key="fixture",
                        base_url=PROXY_URL, enabled_toolsets=[], quiet_mode=True, skip_context_files=True,
                        skip_memory=True)
    call = _StreamingCall(agent, {"model": agent.model, "messages": [{"role": "user", "content": "hi"}]}, None)
    call._resolve_stale_timeout()
    if expected_stale is None:
        assert call._stream_stale_timeout < 900.0
    else:
        assert call._stream_stale_timeout == expected_stale


@pytest.mark.parametrize(("capabilities", "local_grace"), [
    ("    capabilities:\n      concurrent_requests: true\n", False),
    ("", True),
])
@pytest.mark.parametrize("api_mode", ["chat_completions", "codex_responses"])
def test_concurrent_local_proxy_non_stream_stale_uses_cloud_patience(capabilities, local_grace, api_mode, monkeypatch):
    """The buffered (worker and inline cron) stale budgets follow the same rule as the stream
    watchdog: a proxy declaring ``concurrent_requests`` gets a finite cloud budget, while a
    single-slot local server keeps no kill at all. The model has no reasoning
    stale floor, so only the local/cloud split decides the budget."""
    from agent.chat_completion_helpers import _resolve_direct_stale_timeout
    from hermes_constants import get_hermes_home
    from run_agent import AIAgent

    for key in ("HERMES_API_CALL_STALE_TIMEOUT", "HERMES_STREAM_STALE_TIMEOUT", "HERMES_CODEX_HARD_TIMEOUT_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    (get_hermes_home() / "config.yaml").write_text(
        f"providers:\n  claude-proxy:\n    base_url: {PROXY_URL}\n{capabilities}"
    )
    with patch("model_tools.get_tool_definitions", return_value=[]), \
            patch("model_tools.check_toolset_requirements", return_value={}):
        agent = AIAgent(provider="custom:claude-proxy", model="local-model", api_key="fixture",
                        base_url=PROXY_URL, api_mode=api_mode, enabled_toolsets=[], quiet_mode=True,
                        skip_context_files=True, skip_memory=True, platform="cron")
    api_kwargs = {"model": agent.model, "messages": [{"role": "user", "content": "hi"}]}
    worker = agent._compute_non_stream_stale_timeout(api_kwargs)
    inline = _resolve_direct_stale_timeout(agent, api_kwargs)
    if local_grace:
        assert worker == inline == float("inf")
    else:
        assert math.isfinite(worker) and math.isfinite(inline)
        assert inline <= 900.0
