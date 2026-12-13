"""A request that fits the window must not wait on the summariser before its reply (#7732).

With ``compression.prepare_ahead`` the summary is written in the background after the reply, so a
slow or timing-out summary model (6.5 minutes on a 1M window at 240K tokens) cannot hold the turn.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.prepared_compaction import PreparedCompaction, PreparedSummary
from agent.turn_preflight import PreflightGateVerdict, run_preflight_compression

_MESSAGES = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "second"}]


def _verdict():
    return PreflightGateVerdict(
        action="", pending_moa_prepared_request=None, messages=list(_MESSAGES), active_system_prompt="sys",
        conversation_history=list(_MESSAGES), api_call_count=1, compression_attempts=0, final_response=None,
        failed=False, _turn_exit_reason=None, _compression_timeout_exhausted=False,
        _preflight_compression_blocked=False, _provider_overflow_recovery_pending=False,
        _last_preflight_pressure=None,
    )


def _run(monkeypatch, *, prepared, context_length=1_000_000, pressure=240_436, platform="telegram", **flags):
    import agent.conversation_loop as loop
    import agent.turn_preflight as preflight

    monkeypatch.setattr(preflight, "ensure_compression_feasibility_checked", lambda *_a, **_k: None)
    monkeypatch.setattr(preflight, "_review_fork_first_request_pending", lambda _agent: False)
    monkeypatch.setattr(preflight, "_reset_retry_state_after_compaction", lambda _agent: None)
    monkeypatch.setattr(preflight, "conversation_history_after_compression", lambda _a, m, _h=None: list(m))
    monkeypatch.setattr(preflight, "automatic_compaction_status_message", lambda *_a, **_k: None)
    monkeypatch.setattr(loop, "_maybe_grow_local_window", lambda *_a, **_k: None)
    monkeypatch.setattr(loop, "_should_skip_model_call_for_reference_handoff", lambda *_a: False)
    compressor = SimpleNamespace(
        context_length=context_length, threshold_tokens=240_000, protect_first_n=0, protect_last_n=0,
        should_compress=lambda _t: True, get_active_compression_failure_cooldown=lambda: None,
        prepared_compaction=prepared,
    )
    compress = MagicMock(return_value=([{"role": "user", "content": "summary"}], "sys"))
    agent = SimpleNamespace(
        compression_enabled=True, context_compressor=compressor, model="m", session_id="s", platform=platform,
        _compression_skipped_due_to_lock=None, _compression_blocked_transient=None,
        _last_compression_timed_out=False, _request_pressure_anchored=True, _oneshot_session=False,
        iteration_budget=SimpleNamespace(refund=MagicMock()), _persist_session=MagicMock(),
        _emit_status=MagicMock(), _warn_context_overflow_blocked=MagicMock(), _compress_context=compress,
    )
    verdict = run_preflight_compression(
        agent, _verdict(), compressor=compressor, request_pressure_tokens=pressure,
        provider_overflow_preflight=flags.get("provider_overflow_preflight", False),
        defer_preflight=lambda _t: False, moa_prepared_request=None, system_message="sys",
        user_message="ask", max_compression_attempts=3, effective_task_id="task",
        hard_window_preflight=flags.get("hard_window_preflight", False),
    )
    return verdict, compress


def test_fitting_request_replies_before_compaction_when_summary_is_prepared_in_background(monkeypatch):
    verdict, compress = _run(monkeypatch, prepared=PreparedCompaction())
    assert verdict.action == "fallthrough"
    compress.assert_not_called()
    assert verdict.compression_attempts == 0


@pytest.mark.parametrize("case", ["flag_off", "request_near_window", "summary_ready", "overflow", "cron"])
def test_compaction_stays_inline_when_it_cannot_move_off_the_reply_path(monkeypatch, case):
    prepared = None if case == "flag_off" else PreparedCompaction()
    kwargs: dict = {}
    if case == "request_near_window":
        kwargs["pressure"] = 700_000
    if case == "summary_ready":
        assert prepared is not None
        prepared._entry = MagicMock(spec=PreparedSummary)
    if case == "overflow":
        kwargs["provider_overflow_preflight"] = True
    if case == "cron":
        kwargs["platform"] = "cron"
    verdict, compress = _run(monkeypatch, prepared=prepared, **kwargs)
    compress.assert_called_once()
    assert verdict.action != "fallthrough" or case == "overflow"
