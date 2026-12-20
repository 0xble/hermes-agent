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
        _interrupt_requested=False,
        _compression_feasibility_checked=True,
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


# case -> (expected, prepared state setup, agent override, compressor overrides, request tokens)
_CASES = {
    "flag_off": (False, "none", {}, {}, 240_436),
    "request_near_window": (False, "idle", {}, {}, 600_000),
    "unchecked_summarizer": (False, "idle", {"_compression_feasibility_checked": False}, {}, 240_436),
    "summary_ready": (False, "ready", {}, {}, 240_436),  # splices at once, so compacting now is cheap
    "summary_running": (True, "running", {}, {}, 240_436),
    "fallback_streak": (False, "idle", {}, {"_fallback_compression_streak": 2}, 240_436),
    "awaiting_real_usage": (False, "idle", {}, {"awaiting_real_usage_after_compression": True}, 240_436),
    "failure_cooldown": (False, "idle", {}, {"_summary_failure_cooldown_until": float("inf")}, 240_436),
    "provider_context": (False, "provider_context", {}, {}, 240_436),
    "cron": (False, "idle", {"platform": "cron"}, {}, 240_436),
    "below_band": (False, "idle", {}, {"last_prompt_tokens": 1_000}, 1_000),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_defers_only_when_a_background_summary_will_cover_the_compaction(case):
    expected, state, agent_overrides, overrides, pressure = _CASES[case]
    prepared = None if state == "none" else PreparedCompaction()
    if state == "ready":
        _ready(prepared)
    elif state == "running":
        _running(prepared)
    elif state == "provider_context":
        prepared._needs_provider_context = True
    agent = _agent()
    agent.__dict__.update(agent_overrides)
    assert defer_compaction_behind_reply(agent, _compressor(prepared, **overrides), pressure) is expected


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


def test_running_pass_does_not_defer_a_session_that_compacts_inline():
    # A tool batch can start a pass in a cron/subagent/one-shot session; no turn-end pass follows, so it compacts inline.
    prepared = PreparedCompaction()
    _running(prepared)
    for platform in ("cron", "subagent"):
        assert defer_compaction_behind_reply(_agent(platform), _compressor(prepared), 240_436) is False


def test_refused_turn_end_pass_returns_the_next_compaction_to_inline():
    from agent.prepared_compaction import maybe_prepare

    prepared = PreparedCompaction()
    agent = _agent()
    compressor = _compressor(
        prepared, _plan_compaction_window=lambda m: (m, None, 3, 3),  # empty window: no pass can start
    )
    agent.context_compressor = compressor
    assert defer_compaction_behind_reply(agent, compressor, 240_436) is True
    assert maybe_prepare(agent, _MESSAGES, origin="turn-end") is None
    assert defer_compaction_behind_reply(agent, compressor, 240_436) is False


def test_post_tool_deferral_leaves_the_request_alone(monkeypatch):
    import agent.turn_preflight as preflight

    monkeypatch.setattr(preflight, "ensure_compression_feasibility_checked", lambda *_a, **_k: None)
    compressor = _compressor(PreparedCompaction())
    compressor.prune_tool_results_only = MagicMock()
    compressor.should_compress_info = lambda _t: (True, None)
    agent = _agent()
    agent.__dict__.update(
        context_compressor=compressor, tools=None, _usage_anchor=None, _safe_print=MagicMock(),
        _warn_context_overflow_blocked=MagicMock(), _compress_context=MagicMock(),
    )
    messages = list(_MESSAGES)
    verdict = preflight.compress_after_tool_results(
        agent, messages=messages, system_message="sys", user_message="ask", active_system_prompt="sys",
        conversation_history=[], compression_attempts=0, max_compression_attempts=3, effective_task_id="t",
        final_response=None, turn_exit_reason=None, current_turn_user_idx=0,
    )
    assert verdict.messages is messages and verdict.end_turn is False and verdict.compression_attempts == 0
    agent._compress_context.assert_not_called()
    agent._warn_context_overflow_blocked.assert_not_called()
    compressor.prune_tool_results_only.assert_not_called()


def test_idle_compaction_does_not_wait_on_the_summary(monkeypatch):
    import agent.turn_context as tc
    from agent.turn_context_compaction import CompactionOutcome, _idle_compaction

    compressor = _compressor(
        PreparedCompaction(), summary_target_ratio=0.2, last_compression_rough_tokens=0,
        awaiting_real_usage_after_compression=False,
    )
    agent = _agent()
    agent.__dict__.update(
        context_compressor=compressor, compression_idle_compact_after_seconds=60, _last_activity_ts=0.0,
        _compress_context=MagicMock(), _emit_status=MagicMock(), session_id="s", model="m",
    )
    monkeypatch.setattr(tc, "_preflight_request_tokens", lambda *_a, **_k: 240_436)
    monkeypatch.setattr(tc, "_should_idle_compact", lambda **_k: True)
    out = CompactionOutcome(
        messages=list(_MESSAGES), active_system_prompt="sys", conversation_history=[], current_turn_user_idx=0,
    )
    _idle_compaction(agent, out, "sys", "ask", "task")
    agent._compress_context.assert_not_called()


def test_deferral_with_stale_usage_still_starts_the_turn_end_pass(monkeypatch):
    # A usage-less provider leaves an old reading: the turn-end pass must use the size the request deferred at.
    from agent.prepared_compaction import maybe_prepare

    prepared = PreparedCompaction()
    window = (list(_MESSAGES), None, 0, 2)
    compressor = _compressor(
        prepared, last_prompt_tokens=100_000, _plan_compaction_window=lambda m: window, _session_id="s",
        _durable_read=lambda *_args: (False, None), _drop_blank_echoes=lambda messages: messages,
    )
    compressor._scan_window_handoffs = lambda w, s, e, t: SimpleNamespace(tail_start=e, turns_to_summarize=t)
    compressor._derive_auto_focus_topic = lambda _w: None
    import agent.memory_provider as mp
    import agent.prepared_compaction as pc

    thread = MagicMock()  # the pass is started, not run
    monkeypatch.setattr(mp, "spawn_context_thread", lambda *_a, **_k: thread)
    monkeypatch.setattr(pc, "_worker_copy", lambda c: c)
    monkeypatch.setattr(pc, "_slots", pc.threading.BoundedSemaphore(2))
    agent = _agent()
    agent.context_compressor = compressor
    assert defer_compaction_behind_reply(agent, compressor, 250_000) is True
    assert maybe_prepare(agent, _MESSAGES, origin="turn-end") is thread


def test_deferral_with_stale_usage_and_no_pass_returns_to_inline():
    from agent.prepared_compaction import maybe_prepare

    prepared = PreparedCompaction()
    compressor = _compressor(prepared, last_prompt_tokens=100_000, awaiting_real_usage_after_compression=False)
    agent = _agent()
    agent.context_compressor = compressor
    assert defer_compaction_behind_reply(agent, compressor, 250_000) is True
    compressor.awaiting_real_usage_after_compression = True  # turn end cannot start a pass
    assert maybe_prepare(agent, _MESSAGES, origin="turn-end") is None
    compressor.awaiting_real_usage_after_compression = False
    assert defer_compaction_behind_reply(agent, compressor, 250_000) is False


def test_pass_that_fails_to_start_returns_the_next_compaction_to_inline():
    from agent.prepared_compaction import maybe_prepare

    def _boom(_messages):
        raise RuntimeError("planner failed")

    prepared = PreparedCompaction()
    compressor = _compressor(prepared, _plan_compaction_window=_boom)
    agent = _agent()
    agent.context_compressor = compressor
    assert defer_compaction_behind_reply(agent, compressor, 240_436) is True
    assert maybe_prepare(agent, _MESSAGES, origin="turn-end") is None
    assert defer_compaction_behind_reply(agent, compressor, 240_436) is False


def test_turn_start_compaction_does_not_wait_on_the_summary():
    from agent.turn_context_compaction import CompactionOutcome, _run_preflight_passes

    compressor = _compressor(PreparedCompaction())
    agent = _agent()
    agent.__dict__.update(
        context_compressor=compressor, _emit_status=MagicMock(), _warn_context_overflow_blocked=MagicMock(),
        _compress_context=MagicMock(return_value=([{"role": "user", "content": "summary"}], "sys")),
        session_id="s", model="m",
    )
    messages = list(_MESSAGES)
    out = CompactionOutcome(
        messages=messages, active_system_prompt="sys", conversation_history=[], current_turn_user_idx=0,
    )
    _run_preflight_passes(agent, out, compressor, 240_436, "sys", "task")
    agent._compress_context.assert_not_called()
    agent._warn_context_overflow_blocked.assert_not_called()
    assert out.compressed is False and out.messages is messages
