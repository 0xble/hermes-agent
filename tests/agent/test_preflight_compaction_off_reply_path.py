"""A request that fits the window must not wait on the summariser before its reply (#7732).

With ``compression.prepare_ahead`` the summary is written in the background after the reply, so a
slow or timing-out summary model (6.5 minutes on a 1M window at 240K tokens) cannot hold the turn.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.prepared_compaction import PreparedCompaction, PreparedSummary, defer_compaction_behind_reply
from agent.turn_preflight import PreflightGateVerdict, run_preflight_compression

_MESSAGES = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "second"}]


def _agent(platform="telegram"):
    return SimpleNamespace(
        compression_enabled=True, platform=platform, _oneshot_session=False, _delegate_depth=0,
        _persist_disabled=False, api_mode="chat_completions", codex_responses_native_compaction=False,
    )


def _compressor(prepared, *, context_length=1_000_000, **overrides):
    values = dict(
        context_length=context_length, threshold_tokens=240_000, last_prompt_tokens=240_436,
        awaiting_real_usage_after_compression=False, _fallback_compression_streak=0,
        _summary_failure_cooldown_until=0.0, _micro_compact_enabled=False, prepared_compaction=prepared,
        protect_first_n=0, protect_last_n=0, should_compress=lambda _t: True,
        get_active_compression_failure_cooldown=lambda: None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_fitting_request_waits_for_the_background_summary_not_the_summariser():
    assert defer_compaction_behind_reply(_agent(), _compressor(PreparedCompaction()), 240_436) is True


def _ready(prepared):
    prepared._entry = MagicMock(spec=PreparedSummary)


def _running(prepared):
    prepared._pending = MagicMock()


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("flag_off", False),
        ("request_near_window", False),
        ("summary_ready", False),  # splices at once, so compacting now is cheap
        ("summary_running", True),
        ("fallback_streak", False),  # no background pass would start: inline stays deterministic
        ("awaiting_real_usage", False),
        ("failure_cooldown", False),
        ("provider_context", False),
        ("cron", False),
        ("below_band", False),
    ],
)
def test_defers_only_when_a_background_summary_will_cover_the_compaction(case, expected):
    prepared = None if case == "flag_off" else PreparedCompaction()
    agent, overrides, pressure = _agent(), {}, 240_436
    if case == "request_near_window":
        pressure = 600_000
    elif case == "summary_ready":
        assert prepared is not None
        _ready(prepared)
    elif case == "summary_running":
        assert prepared is not None
        _running(prepared)
    elif case == "fallback_streak":
        overrides["_fallback_compression_streak"] = 2
    elif case == "awaiting_real_usage":
        overrides["awaiting_real_usage_after_compression"] = True
    elif case == "failure_cooldown":
        overrides["_summary_failure_cooldown_until"] = float("inf")
    elif case == "provider_context":
        assert prepared is not None
        prepared._needs_provider_context = True
    elif case == "cron":
        agent = _agent(platform="cron")
    elif case == "below_band":
        overrides["last_prompt_tokens"] = 1_000
        pressure = 1_000
    compressor = _compressor(prepared, **overrides)
    assert defer_compaction_behind_reply(agent, compressor, pressure) is expected


def _verdict():
    return PreflightGateVerdict(
        action="", pending_moa_prepared_request=None, messages=list(_MESSAGES), active_system_prompt="sys",
        conversation_history=list(_MESSAGES), api_call_count=1, compression_attempts=0, final_response=None,
        failed=False, _turn_exit_reason=None, _compression_timeout_exhausted=False,
        _preflight_compression_blocked=False, _provider_overflow_recovery_pending=False,
        _last_preflight_pressure=None,
    )


def _preflight(monkeypatch, *, prepared, **flags):
    import agent.conversation_loop as loop
    import agent.turn_preflight as preflight

    monkeypatch.setattr(preflight, "ensure_compression_feasibility_checked", lambda *_a, **_k: None)
    monkeypatch.setattr(preflight, "_review_fork_first_request_pending", lambda _agent: False)
    monkeypatch.setattr(preflight, "_reset_retry_state_after_compaction", lambda _agent: None)
    monkeypatch.setattr(preflight, "conversation_history_after_compression", lambda _a, m, _h=None: list(m))
    monkeypatch.setattr(preflight, "automatic_compaction_status_message", lambda *_a, **_k: None)
    monkeypatch.setattr(loop, "_maybe_grow_local_window", lambda *_a, **_k: None)
    monkeypatch.setattr(loop, "_should_skip_model_call_for_reference_handoff", lambda *_a: False)
    compressor = _compressor(prepared)
    compress = MagicMock(return_value=([{"role": "user", "content": "summary"}], "sys"))
    agent = _agent()
    agent.__dict__.update(
        context_compressor=compressor, model="m", session_id="s", _compression_skipped_due_to_lock=None,
        _compression_blocked_transient=None, _last_compression_timed_out=False, _request_pressure_anchored=True,
        iteration_budget=SimpleNamespace(refund=MagicMock()), _persist_session=MagicMock(),
        _emit_status=MagicMock(), _warn_context_overflow_blocked=MagicMock(), _compress_context=compress,
    )
    verdict = run_preflight_compression(
        agent, _verdict(), compressor=compressor, request_pressure_tokens=240_436,
        provider_overflow_preflight=flags.get("provider_overflow_preflight", False),
        defer_preflight=lambda _t: False, moa_prepared_request=None, system_message="sys",
        user_message="ask", max_compression_attempts=3, effective_task_id="task",
        hard_window_preflight=flags.get("hard_window_preflight", False),
    )
    return verdict, compress


def test_preflight_replies_before_the_summary_model_is_called(monkeypatch):
    verdict, compress = _preflight(monkeypatch, prepared=PreparedCompaction())
    assert verdict.action == "fallthrough"
    compress.assert_not_called()
    assert verdict.compression_attempts == 0


@pytest.mark.parametrize("flag", ["provider_overflow_preflight", "hard_window_preflight"])
def test_preflight_compacts_inline_when_the_request_would_not_fit(monkeypatch, flag):
    _verdict_out, compress = _preflight(monkeypatch, prepared=PreparedCompaction(), **{flag: True})
    compress.assert_called_once()


def test_preflight_compacts_inline_without_prepare_ahead(monkeypatch):
    _verdict_out, compress = _preflight(monkeypatch, prepared=None)
    compress.assert_called_once()
