"""API-call exception handler for the conversation turn's retry loop: pre-/post-classification
recovery, interpreter-shutdown abandon, classified-error routing, overflow recovery, the
non-retryable client-error exit, max-retries exhaustion (primary transport recovery →
fallback → terminal result) and the interruptible backoff. Nothing here imports
``agent.conversation_loop`` at module level (cycle) — loop-internal helpers resolve lazily so
``patch("agent.conversation_loop.X")`` sites keep intercepting.
"""

from __future__ import annotations

from dataclasses import dataclass
import contextlib
import json
import logging
import os
import ssl
import time
from typing import Any, Dict, Optional

from agent.api_error_summary import is_provider_stream_parse_error
from agent.attended_reset_wait import wait_out_short_reset
from agent.error_classifier import RETRYABLE_CLIENT_REASONS, TRANSIENT_REASONS, FailoverReason, classify_api_error
from agent.retry_budget import record_failed_attempt, retry_refused
from agent.route_verdicts import count_failed_route_attempt, route_visit
from agent.turn_retry_state import RouteAttemptTally
from agent.turn_overflow import recover_from_overflow
from agent.turn_failure_copy import _NONRETRYABLE_LABELS
from agent.turn_recovery import (
    abort_turn_on_interrupt, compute_error_backoff, free_tier_cooldown_ends_turn,
    interruptible_backoff_sleep, log_api_error_attempt,
    max_retries_exhausted_result, nonretryable_client_error_result, recover_after_classification,
    recover_before_classification, route_classified_error, settle_delivered_partial,
)

logger = logging.getLogger("agent.conversation_loop")


def _is_pooled_proxy_route(agent: Any) -> bool:
    """Return true only for a named, explicitly opted-in CLIProxyAPI route.

    ``proxy_request_class`` owns the existing route detection used for the
    CLIProxyAPI scheduling header. Reusing it avoids treating arbitrary custom
    gateways or direct provider URLs as credential pools.
    """
    try:
        from agent.proxy_request_class import _enabled_for_route
        provider = getattr(agent, "requested_provider", "") or getattr(agent, "provider", "") or ""
        base_url = str(getattr(agent, "base_url", "") or "")
        return bool(_enabled_for_route(provider, base_url))
    except (ImportError, AttributeError, TypeError, ValueError):
        logger.debug("Unable to identify pooled proxy route", exc_info=True)
        return False


def _notify_billing_exhausted(agent: Any, classified: Any) -> None:
    """Notify unattended callers only after retries and fallback have been exhausted."""
    if classified.reason != FailoverReason.billing or os.environ.get("HERMES_TEST_ISOLATION"):
        return
    if getattr(agent, "platform", "") not in {"subagent", "cron"}:
        return
    from agent.billing_notice import notify_provider_out_of_credits
    notify_provider_out_of_credits(getattr(agent, "requested_provider", "") or getattr(agent, "provider", ""))


@dataclass
class ApiErrorVerdict:
    """``action``: ``"continue"`` (retry the API call), ``"break"`` (leave the retry loop:
    fallback armed / redirect pending) or ``"return"`` (``result`` is the turn's result dict);
    ``"fallthrough"`` never happens — the handler always ends in an exit. The other fields
    are the retry-loop locals the handler rebinds; ``_provider_overflow_recovery_pending`` is
    merge-only (caller sets True when set)."""

    action: str
    thinking_spinner: Any
    messages: Any
    active_system_prompt: Any
    conversation_history: Any
    approx_tokens: Any
    retry_count: Any
    max_retries: Any
    compression_attempts: Any
    _provider_overflow_recovery_pending: Any
    result: Optional[dict[str, Any]] = None


def handle_api_error(
    agent: Any, *, api_error: Any, _retry: Any, thinking_spinner: Any, messages: Any,
    api_messages: Any, api_kwargs: Any, system_message: Any, active_system_prompt: Any,
    conversation_history: Any, approx_tokens: Any, retry_count: Any, max_retries: Any,
    compression_attempts: Any, max_compression_attempts: Any, api_call_count: Any,
    api_request_id: Any, api_start_time: Any, effective_task_id: Any, turn_id: Any,
    current_turn_user_idx: Any = None, route_attempts: Optional[RouteAttemptTally] = None,
) -> ApiErrorVerdict:
    """Recover from ``api_error`` in the original order. Every fallback activation must leave
    the retry loop with ``restart_with_rebuilt_messages`` armed (``"break"``) so the pre-API
    preflight re-runs against the fallback's context window (#84733)."""
    _provider_overflow_recovery_pending = False
    failed_on_route = count_failed_route_attempt(agent, route_attempts)

    def _verdict(action: str, result: Optional[dict[str, Any]] = None) -> ApiErrorVerdict:
        if action == "return" and isinstance(result, dict) and result.get("failed"):
            # Every terminal exit, classified early returns included (on_session_end).
            result = result | {"failure_attempts": failed_on_route}
        return ApiErrorVerdict(
            action=action, thinking_spinner=thinking_spinner, messages=messages,
            active_system_prompt=active_system_prompt, conversation_history=conversation_history,
            approx_tokens=approx_tokens, retry_count=retry_count, max_retries=max_retries,
            compression_attempts=compression_attempts,
            _provider_overflow_recovery_pending=_provider_overflow_recovery_pending, result=result,
        )

    # Stop spinner silently — retry status is buffered and only flushed when every
    # retry+fallback is exhausted.
    if thinking_spinner:
        thinking_spinner.stop("")
        thinking_spinner = None
    if agent.thinking_callback:
        agent.thinking_callback("")

    _recovered = False
    if getattr(agent, "_turn_independent_attempt_active", False) is not True:
        _recovered, active_system_prompt = recover_before_classification(
            agent, api_error, messages=messages, api_messages=api_messages, api_kwargs=api_kwargs,
            active_system_prompt=active_system_prompt,
        )
    if _recovered:
        # Pre-classification recovery still means the physical provider request failed.
        # Record it here because the classified hook below is intentionally bypassed.
        agent._invoke_api_request_error_hook(
            task_id=effective_task_id, turn_id=turn_id, api_request_id=api_request_id,
            api_call_count=api_call_count, api_start_time=api_start_time, api_kwargs=api_kwargs,
            error_type=type(api_error).__name__, error_message=str(api_error),
            status_code=getattr(api_error, "status_code", None), retry_count=retry_count,
            max_retries=max_retries, retryable=True, reason="pre_classification_recovery",
        )
        return _verdict("continue")

    status_code = getattr(api_error, "status_code", None)
    error_context = agent._extract_api_error_context(api_error)

    # A Nous 402/403 carries the same x-nous-credits-* headers as a success, and a usage-window plan's
    # "ran out for this model" / "payment paused" state is only visible on the blocking response itself
    # (the stream path captures headers after the stream opens, which a 402 never does). Fail-open.
    # Usage-window responses only: every other account keeps main's behaviour (no capture here).
    if status_code in (402, 403) and getattr(agent, "provider", "") == "nous":
        try:
            from agent.credits_tracker import response_is_usage_window
            response = getattr(api_error, "response", None)
            if response_is_usage_window(response):
                agent._capture_credits(response, refused=True)
        except Exception:
            logger.debug("credits ▸ header capture on %s failed (fail-open)", status_code, exc_info=True)

    # Process is exiting mid-flight: retries/rotation/fallbacks are futile and the
    # retry trace spams the shell. One log line.
    from agent.interpreter_shutdown import interpreter_shutting_down

    if interpreter_shutting_down(api_error):
        logger.warning(
            "%sInterpreter is shutting down — abandoning turn "
            "during API call #%d (%s)",
            agent.log_prefix, api_call_count, api_error,
        )
        with contextlib.suppress(Exception):
            from agent.shared_primary_cooldown import settle_primary_probe_on_exit
            settle_primary_probe_on_exit(agent, reason="shutdown", reset_at=None)
        _shutdown_summary = "Turn abandoned: the process was shutting down before the model call could complete."
        return _verdict("return", {
            "final_response": _shutdown_summary, "messages": messages, "api_calls": api_call_count,
            "completed": False, "failed": True, "error": _shutdown_summary,
            "failure_reason": "interpreter_shutdown", "failure_retryable": False,
        })

    _compressor = getattr(agent, "context_compressor", None)
    _ctx_len = getattr(_compressor, "context_length", 200000) if _compressor else 200000
    classified = classify_api_error(
        api_error, provider=getattr(agent, "provider", "") or "",
        model=getattr(agent, "model", "") or "", approx_tokens=approx_tokens,
        context_length=_ctx_len, num_messages=len(api_messages) if api_messages else 0,
        base_url=str(getattr(agent, "base_url", "") or ""),
        api_key=getattr(agent, "api_key", None),
    )
    logger.debug(
        "Error classified: reason=%s status=%s retryable=%s compress=%s rotate=%s fallback=%s",
        classified.reason.value, classified.status_code,
        classified.retryable, classified.should_compress,
        classified.should_rotate_credential, classified.should_fallback,
    )
    # The provider's own words for the switch notice, should this error end in a fallback.
    summarize = getattr(agent, "_summarize_api_error", None)
    from agent.fallback_notice import record_fallback_trigger
    record_fallback_trigger(agent, classified.reason, str(summarize(api_error) if callable(summarize) else api_error))
    agent._invoke_api_request_error_hook(
        task_id=effective_task_id, turn_id=turn_id, api_request_id=api_request_id,
        api_call_count=api_call_count, api_start_time=api_start_time, api_kwargs=api_kwargs,
        error_type=type(api_error).__name__, error_message=str(api_error), status_code=status_code,
        retry_count=retry_count, max_retries=max_retries, retryable=classified.retryable,
        reason=classified.reason.value,
    )

    # A CLIProxyAPI pool may select a healthy credential on the next request. Retry
    # the exact route once before the normal billing/fallback path; this does not
    # relax the same-model pin and is deliberately excluded for direct providers.
    if (
        classified.reason == FailoverReason.billing
        and not _retry.pooled_proxy_billing_retry_attempted
        and _is_pooled_proxy_route(agent)
    ):
        _retry.pooled_proxy_billing_retry_attempted = True
        logger.info("billing error from pooled proxy, retrying once on same route")
        return _verdict("continue")

    # A retry-owner Kanban worker owns CPA's typed pre-send defer: no in-turn retry, rotation or
    # fallback (another route would leave the admitted family). The run ends as a neutral requeue
    # and the next claim resumes the durable checkpoint (agent/kanban_defer.py).
    if getattr(agent, "_quota_retry_owner", None) is not None:
        from agent.kanban_defer import typed_defer
        defer = typed_defer(api_error)
        if defer is not None:
            logger.info("kanban turn deferred by CPA: %s (retry after %s)", defer["code"], defer["retry_after"])
            return _verdict("return", {
                "final_response": None, "messages": messages, "api_calls": api_call_count,
                "completed": False, "failed": True, "error": f"deferred before send: {defer['code']}",
                "failure_reason": "quota_deferred", "failure_retryable": False, "quota_defer": defer,
            })

    if getattr(agent, "_turn_independent_attempt_active", False) is True:
        from agent.fallback_endpoint_domain import note_endpoint_failure
        note_endpoint_failure(agent, classified)
        _delivered = settle_delivered_partial(agent, messages, current_turn_user_idx)
        return _verdict("return", max_retries_exhausted_result(
            agent, api_error, classified, attempts=1,
            is_rate_limited=classified.reason == FailoverReason.rate_limit,
            error_msg=str(api_error).lower(), api_kwargs=api_kwargs, api_messages=api_messages,
            messages=messages, conversation_history=conversation_history, api_call_count=api_call_count,
            approx_tokens=approx_tokens, provider=agent.provider, base_url=agent.base_url,
            model=agent.model, delivered=_delivered,
        ))

    _recovered, recovered_with_pool = recover_after_classification(
        agent, api_error, classified, _retry, status_code=status_code, error_context=error_context,
        messages=messages, api_messages=api_messages,
    )
    if _recovered:
        return _verdict("continue")

    retry_count += 1
    elapsed_time = time.time() - api_start_time
    # Liveness/watchdog label only (never shown in chat), so the classifier's
    # "not retryable" verdict is named on the logged attempt line below instead.
    agent._touch_activity(f"API error recovery (attempt {retry_count}/{max_retries})")

    error_type, error_msg, _provider, _base, _model = log_api_error_attempt(
        agent, api_error, retry_count=retry_count, max_retries=max_retries, status_code=status_code,
        elapsed_time=elapsed_time, api_messages=api_messages, approx_tokens=approx_tokens,
        retryable=bool(classified.retryable),
    )

    if agent._interrupt_requested:
        # Preserve a pending redirect: the user is steering, not stopping — rebuild the
        # turn from the correction instead of aborting.
        if agent.clear_interrupt(preserve_redirect=True):
            with contextlib.suppress(Exception):
                from agent.shared_primary_cooldown import settle_primary_probe_on_exit
                settle_primary_probe_on_exit(agent, reason="interrupt")
            _retry.restart_with_redirected_messages = True
            return _verdict("break")
        with contextlib.suppress(Exception):
            from agent.shared_primary_cooldown import settle_primary_probe_on_exit
            settle_primary_probe_on_exit(agent, reason="interrupt")
        return _verdict("return", abort_turn_on_interrupt(
            agent, messages, conversation_history, api_call_count,
            abort_message="Interrupt detected during error handling, aborting retries.",
            interrupt_text=f"Operation interrupted: handling API error ({error_type}: {agent._clean_error_message(str(api_error))}).",
        ))

    # Unattended sessions hold a transient outage on the same route for a bounded window before
    # fallback. Decided once per error (it stamps the outage start) and shared by every gate below.
    from agent.fallback_cooldown import hold_noninteractive_transient_retry, provider_declared_wait_seconds
    hold_noninteractive_transient = hold_noninteractive_transient_retry(
        agent, classified, error_message=error_msg,
        declared_wait=provider_declared_wait_seconds(api_error, error_context),
    )
    # Count this failure in the turn-wide outage ledger before any routing: an eager transport
    # fallback below returns before the settle path, and its failures belong to the same outage.
    from agent.turn_recovery_autorecover import record_transient_outage_attempt
    record_transient_outage_attempt(agent, classified)

    _ce = route_classified_error(
        agent, api_error, classified, _retry, error_msg=error_msg, error_context=error_context,
        recovered_with_pool=recovered_with_pool, base_url=_base, model=_model, messages=messages,
        api_messages=api_messages, system_message=system_message,
        active_system_prompt=active_system_prompt, conversation_history=conversation_history,
        retry_count=retry_count, max_retries=max_retries, compression_attempts=compression_attempts,
        max_compression_attempts=max_compression_attempts, api_call_count=api_call_count,
        effective_task_id=effective_task_id,
        hold_noninteractive_transient=hold_noninteractive_transient,
    )
    status_code = _ce.status_code
    messages = _ce.messages
    active_system_prompt = _ce.active_system_prompt
    conversation_history = _ce.conversation_history
    retry_count = _ce.retry_count
    max_retries = _ce.max_retries
    compression_attempts = _ce.compression_attempts
    is_rate_limited = _ce.is_rate_limited
    _wrapped_output_cap_budget = _ce.wrapped_output_cap_budget
    _is_zai_coding_overload = _ce.is_zai_coding_overload
    if _ce.provider_overflow_recovery_pending:
        _provider_overflow_recovery_pending = True
    if _ce.action != "fallthrough":
        return _verdict(_ce.action, _ce.result)

    _ov = recover_from_overflow(
        agent, api_error, classified, _retry, status_code=status_code, error_msg=error_msg,
        wrapped_output_cap_budget=_wrapped_output_cap_budget, messages=messages,
        api_messages=api_messages, system_message=system_message,
        active_system_prompt=active_system_prompt, conversation_history=conversation_history,
        approx_tokens=approx_tokens, compression_attempts=compression_attempts,
        max_compression_attempts=max_compression_attempts, api_call_count=api_call_count,
        effective_task_id=effective_task_id,
    )
    messages = _ov.messages
    active_system_prompt = _ov.active_system_prompt
    conversation_history = _ov.conversation_history
    approx_tokens = _ov.approx_tokens
    compression_attempts = _ov.compression_attempts
    is_context_length_error = _ov.is_context_length_error
    if _ov.provider_overflow_recovery_pending:
        _provider_overflow_recovery_pending = True
    if _ov.action != "fallthrough":
        return _verdict(_ov.action, _ov.result)

    _ue = settle_unrecovered_error(
        agent, api_error=api_error, classified=classified, _retry=_retry, status_code=status_code,
        error_msg=error_msg, error_context=error_context,
        is_context_length_error=is_context_length_error,
        is_rate_limited=is_rate_limited, _is_zai_coding_overload=_is_zai_coding_overload,
        _provider=_provider, _base=_base, _model=_model, messages=messages,
        api_messages=api_messages, api_kwargs=api_kwargs, active_system_prompt=active_system_prompt,
        conversation_history=conversation_history, approx_tokens=approx_tokens,
        retry_count=retry_count, max_retries=max_retries, compression_attempts=compression_attempts,
        api_call_count=api_call_count, current_turn_user_idx=current_turn_user_idx,
        hold_noninteractive_transient=hold_noninteractive_transient, outage_recorded=True,
    )
    active_system_prompt = _ue.active_system_prompt
    retry_count = _ue.retry_count
    max_retries = _ue.max_retries
    compression_attempts = _ue.compression_attempts
    return _verdict(_ue.action, _ue.result)


def exceeds_retry_wait_cap(agent: Any, api_error: Any) -> bool:
    """True when the provider's declared cooldown is longer than the agent's
    ``max_retry_wait_seconds`` (set per route by the routing owner, e.g. a reviewer with
    fallback routes). Without a cap, or without a declared cooldown, retries are unchanged."""
    cap = getattr(agent, "_max_retry_wait_s", None)
    if cap is None:
        return False
    from agent.retry_utils import provider_retry_after_seconds
    retry_after = provider_retry_after_seconds(api_error)
    return retry_after is not None and retry_after > cap


def quota_reset_outlasts_retry_wait(api_error: Any, classified: Any) -> bool:
    """True when a quota wall (a billing verdict, or a 429 naming a plan usage window) resets
    later than one capped retry wait (``RETRY_AFTER_CAP_S``) can reach. Each retry would sleep the
    full cap and meet the same wall, so the route is spent for this turn: move to the next chain
    entry now, or end the turn naming the reset. A reset inside the cap is still waited out."""
    from agent.retry_utils import RETRY_AFTER_CAP_S, provider_retry_after_seconds
    from agent.turn_recovery import _usage_window_as_quota_wall
    reason = getattr(getattr(classified, "reason", None), "value", None)
    reason, reset_in = _usage_window_as_quota_wall(
        api_error, classified, reason, provider_retry_after_seconds(api_error))
    return reason == "billing" and reset_in is not None and reset_in > RETRY_AFTER_CAP_S


# Gateway/capacity statuses a pending fallback may take over from after one short retry. Other
# 4xx never qualify (a 400/401/403 body may echo user or tool text), 429 is judged on its Retry-After.
# A generic 500/502/504 remains on the established retry path; only explicit capacity statuses
# (503/529), or the classifier's overloaded verdict, enter this provider-outage shortcut.
_FAST_FAILOVER_5XX = frozenset({503, 529})
_FAST_FAILOVER_5XX_REASONS = frozenset({
    FailoverReason.overloaded, FailoverReason.server_error, FailoverReason.timeout, FailoverReason.rate_limit,
})
_FAST_FAILOVER_TRANSPORT_NAMES = frozenset({
    "ConnectError", "ConnectTimeout", "ReadTimeout", "PoolTimeout", "ReadError", "WriteError",
    "RemoteProtocolError", "ServerDisconnectedError", "APIConnectionError", "APITimeoutError",
    "SSLEOFError", "SSLZeroReturnError", "SSLSyscallError", "IncompleteRead", "RemoteDisconnected",
})


def _has_transport_exception(api_error: Any) -> bool:
    """Whether the error, or one in its cause chain, is a connection/timeout/EOF exception type.

    Decided by exception class only: a message that merely says "connection reset" proves nothing.
    """
    seen: set[int] = set()
    node = api_error
    for _ in range(5):
        if node is None or id(node) in seen:
            break
        seen.add(id(node))
        if isinstance(node, (ConnectionError, TimeoutError, EOFError, ssl.SSLEOFError, ssl.SSLZeroReturnError)):
            return True
        if any(base.__name__ in _FAST_FAILOVER_TRANSPORT_NAMES for base in type(node).__mro__):
            return True
        node = getattr(node, "__cause__", None) or getattr(node, "__context__", None)
    return False


def fast_failover_on_provider_outage(agent: Any, classified: Any, api_error: Any) -> bool:
    """Whether a pending fallback should get one short retry before activation.

    Provider-capacity and transport failures are unlikely to recover during a provider-declared
    multi-minute cooldown.  A configured fallback can make progress, so keep one bounded probe of
    the primary and then move on.  With no pending fallback this is false, preserving the existing
    Retry-After and recovery-ladder behavior.

    This layer decides from the HTTP status, the exception type and the error classifier's reason,
    and does not read error text itself.  The upstream classifier may read the message for
    status-less errors and for 429 (and for a structured proxy ``auth_unavailable``), so its reason
    can depend on text there.  A 4xx other than 429 is never an outage here: a real 401/403 keeps
    its refresh/terminal path, and a 400 keeps its request-validation path.
    """
    if not agent._has_pending_fallback() or getattr(agent, "_turn_independent_attempt_active", False):
        return False
    status = getattr(classified, "status_code", None)
    status = status if isinstance(status, int) and not isinstance(status, bool) else None
    if status is not None and 400 <= status < 500 and status != 429:
        return False
    reason = getattr(classified, "reason", None)
    if reason is FailoverReason.overloaded:
        return True
    if status == 429:
        from agent.retry_utils import provider_retry_after_seconds
        retry_after = provider_retry_after_seconds(api_error)
        return reason is FailoverReason.rate_limit and retry_after is not None and retry_after > 5.0
    if status in _FAST_FAILOVER_5XX:
        return reason in _FAST_FAILOVER_5XX_REASONS
    if status is None:
        return reason is FailoverReason.timeout and _has_transport_exception(api_error)
    return False


def _is_local_validation_error(api_error: Any) -> bool:
    """ValueError/TypeError are local bugs, except: UnicodeEncodeError (surrogate recovery
    path), json.JSONDecodeError / provider stream-parse ValueErrors (transient provider/network failure, must retry),
    ssl.SSLError (inherits OSError *and* ValueError — a TLS failure is not a local bug)
    and "NoneType is not iterable" TypeErrors (upstream shape mismatches, e.g. Codex
    response.completed.output=null — retryable so the fallback path runs)."""
    if not isinstance(api_error, (ValueError, TypeError)):
        return False
    if isinstance(api_error, (UnicodeEncodeError, json.JSONDecodeError, ssl.SSLError)):
        return False
    _text = str(api_error).lower()
    if is_provider_stream_parse_error(api_error):
        return False  # corrupted provider SSE chunk (jiter), transient — not a local bug (#65147)
    return not (isinstance(api_error, TypeError) and "nonetype" in _text and "not iterable" in _text)


def rebuild_primary_before_fallback(agent: Any, api_error: BaseException) -> bool:
    """False when the socket never opened (httpx ``ConnectError``/``ConnectTimeout`` in the cause
    chain; the SDK wrapper is shared with read-side failures) and a fallback is pending: a rebuilt
    client on the same dead endpoint repeats the failure after a 3-8 s sleep, so the chain goes
    first (#165075). With no chain pending, the rebuild is the only recovery left."""
    seen: set[int] = set()
    exc: Optional[BaseException] = api_error
    while exc is not None and id(exc) not in seen:
        if type(exc).__name__ in ("ConnectError", "ConnectTimeout"):
            return not agent._has_pending_fallback()
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return True


def _rebuild_primary_once(agent: Any, api_error: Any, _retry: Any, retry_count: int, max_retries: int) -> bool:
    """Rebuild the primary client once per API call block; True opens a fresh attempt cycle."""
    if _retry.primary_recovery_attempted or not agent._try_recover_primary_transport(
        api_error, retry_count=retry_count, max_retries=max_retries,
    ):
        return False
    _retry.primary_recovery_attempted = True
    # Fresh attempt cycle: re-open fallback state so a follow-on 429 can still activate fallback_providers.
    _retry.has_retried_429 = False
    agent._fallback_index = 0
    agent._fallback_activated = False
    return True


@dataclass
class UnrecoveredErrorVerdict:
    """``action``: ``"continue"`` (retry), ``"break"`` (fallback armed / redirect pending) or
    ``"return"`` (``result`` is the terminal result dict). Rebinds ``active_system_prompt``,
    ``retry_count``, ``max_retries`` (an unattended transient hold extends it so the retry loop
    keeps running until the window ends) and ``compression_attempts``."""

    action: str
    active_system_prompt: Any
    retry_count: Any
    compression_attempts: Any
    result: Optional[dict[str, Any]] = None
    max_retries: Any = None


def settle_unrecovered_error(  # health: allow CC -- preserves the ordered recovery gates and fallback handoff in one transaction.
    agent: Any, *, api_error: Any, classified: Any, _retry: Any, status_code: Any, error_msg: Any,
    is_context_length_error: Any, is_rate_limited: Any, _is_zai_coding_overload: Any,
    _provider: Any, _base: Any, _model: Any, messages: Any, api_messages: Any, api_kwargs: Any,
    active_system_prompt: Any, conversation_history: Any, approx_tokens: Any, retry_count: Any,
    max_retries: Any, compression_attempts: Any, api_call_count: Any, error_context: Any = None,
    current_turn_user_idx: Any = None, hold_noninteractive_transient: Optional[bool] = None,
    outage_recorded: bool = False,
) -> UnrecoveredErrorVerdict:
    """Decide the fate of an API error that every recovery chain declined: local validation /
    non-retryable client errors (provider stale-credential self-heal first, then fallback, then a
    terminal result), max-retries exhaustion (primary transport recovery -> fallback -> terminal
    result), else the interruptible error backoff. ``FailoverReason.billing`` (402) is deliberately
    treated as non-retryable (#31273).

    ``hold_noninteractive_transient`` is the caller's once-per-error window decision; ``None``
    (direct callers) computes it here. ``outage_recorded`` likewise says the caller already
    counted this failure in the turn-wide outage ledger."""
    from agent.conversation_loop import _arm_fallback_restart, _credential_refresh_profile
    from agent.provider_route_hooks import ask_on_error_path
    from agent.fallback_cooldown import (
        hold_noninteractive_transient_retry, noninteractive_transient_retry_remaining,
        settle_noninteractive_retry_budget,
    )

    def _verdict(action: str, result: Optional[dict[str, Any]] = None) -> UnrecoveredErrorVerdict:
        return UnrecoveredErrorVerdict(
            action=action, active_system_prompt=active_system_prompt, retry_count=retry_count,
            compression_attempts=compression_attempts, result=result, max_retries=max_retries,
        )

    def _settle_primary_exit() -> None:
        with contextlib.suppress(Exception):
            from agent.shared_primary_cooldown import settle_primary_probe_on_exit
            settle_primary_probe_on_exit(
                agent, reason=classified.reason,
                reset_at=error_context.get("reset_at") if isinstance(error_context, dict) else None,
            )

    def _wait_out() -> Optional[UnrecoveredErrorVerdict]:
        nonlocal active_system_prompt, retry_count, compression_attempts
        w = wait_out_short_reset(
            agent, api_error, classified, _retry, error_context=error_context, messages=messages,
            conversation_history=conversation_history, api_call_count=api_call_count,
            api_messages=api_messages, active_system_prompt=active_system_prompt)
        if w is None:
            return None
        active_system_prompt = w.get("active_system_prompt", active_system_prompt)
        if "active_system_prompt" in w:  # Both in-place and rebuilt retries reopen the chain.
            retry_count = compression_attempts = 0
        elif w["action"] == "return":
            _settle_primary_exit()
        return _verdict(w["action"], w.get("result"))

    if hold_noninteractive_transient is None:
        hold_noninteractive_transient = hold_noninteractive_transient_retry(
            agent, classified, error_message=error_msg,
        )
    # ``FailoverReason.billing`` (402) is deliberately NOT excluded: pool rotation and
    # eager fallback already gave up, so retrying only burns paid requests on a depleted
    # balance. Mirrors 401/403.
    is_local_validation_error = _is_local_validation_error(api_error)
    # ``recover_after_classification`` sets ``image_shrink_retry_attempted`` BEFORE it runs the shrink,
    # so an image-size rejection reaching this point with the flag set had nothing left to shrink (the
    # excess is text on a host whose cap is payload-scoped, or an unshrinkable image). Re-sending the
    # byte-identical body ``max_retries`` times changes nothing: treat it as a client error and try
    # the fallback chain now, as the format_error verdict these 400s carried before did (#112473).
    shrink_spent = classified.reason == FailoverReason.image_too_large and bool(
        getattr(_retry, "image_shrink_retry_attempted", False)
    )
    # Same shape for the reasoning-disable rung: the retry already went out without the disable,
    # so a second reasoning-field rejection means the route refuses the configured reasoning
    # controls themselves — nothing left to drop, so take the fallback chain now instead of
    # replaying the identical request ``max_retries`` times (#114460).
    reasoning_spent = (
        classified.reason == FailoverReason.reasoning_mandatory
        and getattr(_retry, "reasoning_mandatory_retry_visit", None) == route_visit(agent)
    )
    _hook_declines_fallback = bool((getattr(classified, "error_context", None) or {}).get("hook_declines_fallback"))
    is_client_error = (
        is_local_validation_error
        or shrink_spent
        or reasoning_spent
        or (
            not hold_noninteractive_transient
            and not classified.retryable
            and not classified.should_compress
            and (classified.reason not in RETRYABLE_CLIENT_REASONS or _hook_declines_fallback)
        )
    ) and not is_context_length_error

    if is_client_error:
        # A Codex ChatGPT-account entitlement 400 names the model: with nothing to rotate the
        # slug is dead for this account, so record it before the fallback walk runs (#106475).
        from agent.fallback_cooldown import _mark_entitlement_rejected_model
        _mark_entitlement_rejected_model(agent, api_error)
        # Provider self-heal BEFORE fallback: some providers surface a stale credential as a
        # non-auth error (the profile's ``is_stale_credential_error``), not a 401. Fresh
        # credential + client rebuild, one retry, SAME provider.
        if (
            not _retry.provider_stale_refresh_attempted
            and (profile := _credential_refresh_profile(agent)) is not None
            and ask_on_error_path(
                profile, "is_stale_credential_error", False,
                status_code=status_code, message=str(getattr(api_error, "message", "") or api_error),
            )
        ):
            _retry.provider_stale_refresh_attempted = True
            if agent._try_refresh_provider_runtime_credentials(reason="stale"):
                agent._buffer_vprint("🔐 " + (ask_on_error_path(profile, "credential_refresh_notice", "", reason="stale") or (
                    f"{profile.display_name or profile.name} credential renewed after a "
                    "stale-credential error. Retrying request...")))
                retry_count = 0
                return _verdict("continue")
        # ``should_fallback=False`` marks a deterministic failure no other provider can fix (the
        # model's own malformed tool-call JSON, #12770; MoA preset/adapter faults, #55933): skip
        # the cascade. An UNCLASSIFIED local ValueError/TypeError keeps its historical fallback;
        # a recognised verdict that opts out wins even when the exception is a ValueError subclass.
        # A provider error-classifier hook that declined fallback vetoes every eager reason below.
        _unclassified_local = is_local_validation_error and classified.reason == FailoverReason.unknown
        if not _hook_declines_fallback and (
            classified.should_fallback or _unclassified_local or shrink_spent or reasoning_spent
        ):
            # Announce the fallback only when a chain exists, else "trying fallback..." lies
            # before a silent abort.
            if agent._has_pending_fallback():
                _label = _NONRETRYABLE_LABELS.get(classified.reason, f"Non-retryable error (HTTP {status_code})")
                agent._buffer_diagnostic_status(f"⚠️ {_label} — trying fallback...")
            reset_at = error_context.get("reset_at") if isinstance(error_context, dict) else None
            if (
                (not getattr(_retry, "shared_cooldown_arm_attempted", False) or agent._has_pending_fallback())
                and agent._try_activate_fallback(reason=classified.reason, reset_at=reset_at)
            ):
                # Direct ``return _verdict("break")`` is load-bearing: the restart handler
                # re-runs the pre-API preflight against the fallback's context window.
                active_system_prompt = _arm_fallback_restart(agent, api_messages, active_system_prompt, _retry)
                retry_count = compression_attempts = 0
                return _verdict("break")
        # A quota wall that reopens within the attended wait budget is waited out, not reported (#7049).
        if classified.reason == FailoverReason.billing and (_w := _wait_out()) is not None:
            return _w
        # Terminal from here: collapse the continuation trail once, before the persist.
        _notify_billing_exhausted(agent, classified)
        _settle_primary_exit()
        _delivered = settle_delivered_partial(agent, messages, current_turn_user_idx)
        return _verdict("return", nonretryable_client_error_result(
            agent, api_error, classified, status_code=status_code, api_kwargs=api_kwargs,
            api_messages=api_messages, messages=messages, conversation_history=conversation_history,
            api_call_count=api_call_count, approx_tokens=approx_tokens, provider=_provider,
            base_url=_base, model=_model, delivered=_delivered, current_turn_user_idx=current_turn_user_idx,
        ))

    over_wait_cap = exceeds_retry_wait_cap(agent, api_error)
    if not over_wait_cap and quota_reset_outlasts_retry_wait(api_error, classified):
        logger.info("%sQuota wall resets past the retry wait cap: not waiting on this route", agent.log_prefix)
        over_wait_cap = True
    # Host-wide retry budget (gRPC A6 throttling): a failed retry charges this endpoint's shared
    # bucket, and once it is spent no process on the host retries the endpoint, so an outage costs
    # one attempt per turn instead of several. Same exit as ``over_wait_cap``.
    record_failed_attempt(agent, classified, retry_count=retry_count)
    if not over_wait_cap and retry_refused(agent, classified):
        agent._buffer_diagnostic_status("⚠️ Provider is failing for every session — not retrying it now")
        over_wait_cap = True
    if over_wait_cap:
        # The route owner would rather move on than sit out this cooldown: settle now as an
        # exhausted attempt so its own fallback runs in seconds instead of after the wait. The
        # transport rebuild, the auto-recovery ladder and the unattended same-provider hold
        # below would each restart or park the attempt, so all three are skipped too.
        max_retries = retry_count
        hold_noninteractive_transient = False

    # Turn-wide outage bound: count every transient failure from the first, across routes,
    # retries, rebuilds and ladder cycles. Once spent, the current route gets no repeat attempt,
    # rebuild or unattended hold (an untried fallback route still gets its one attempt) and the
    # ladder declines, so an all-routes connect outage ends in minutes, not routes x retries x
    # cycles x per-attempt timeout.
    from agent.turn_recovery_autorecover import (
        outage_bound_exceeded, outage_remaining_seconds, record_outage_attempt, recovery_totals,
    )
    outage_open = classified.reason in TRANSIENT_REASONS
    bound_spent = False
    if outage_open:
        if not outage_recorded:
            record_outage_attempt(agent)
        bound_spent = outage_bound_exceeded(agent)
    if bound_spent:
        retry_count = max(retry_count, max_retries)
        hold_noninteractive_transient = False

    # Capacity/transport outages should not spend the provider's long Retry-After when another
    # configured route can serve the turn. Keep one short same-provider retry for a transient blip,
    # then let the normal exhaustion path activate the fallback. No pending fallback means the
    # existing provider cooldown and auto-recovery behavior remain unchanged. An unattended
    # same-provider window in progress owns the retry cadence: it already bounds the wait before the
    # fallback runs, and a 5s cap on every retry inside it would only multiply the attempts on an
    # overloaded primary. A Retry-After that outlasts the window never opens it (no hold), so that
    # case keeps the fast path.
    fast_failover = (
        not over_wait_cap
        and not hold_noninteractive_transient
        and fast_failover_on_provider_outage(agent, classified, api_error)
    )
    if fast_failover:
        # Keep ``max_retries`` intact: the fallback restart budget also governs the rebuilt
        # message handoff, including its independent-endpoint allowance. Only the provider's
        # same-route retry budget is shortened here.
        # The retry is spent per route visit: a fallback activation starts a new visit, so a
        # fallback that also fails with a capacity error gets its own short retry.
        if _retry.fast_failover_retry_visit == route_visit(agent):
            retry_count = max_retries
        else:
            _retry.fast_failover_retry_visit = route_visit(agent)

    # An attended session on the free model does not sit through a long cooldown: end the attempt
    # cycle now (fallback, else the reset time and the ways forward); the copy counts attempts made.
    attempts_made = min(retry_count, max_retries)
    if is_rate_limited and retry_count < max_retries and free_tier_cooldown_ends_turn(agent, api_error, _base):
        logger.info("%sFree-tier cooldown outlasts the attended wait — ending retries after attempt %s",
                    agent.log_prefix, retry_count)
        retry_count = max_retries

    # Unattended transient hold / spent window: extend or restore the retry budget (see helper).
    max_retries, skip_to_fallback = settle_noninteractive_retry_budget(
        agent, classified, _retry, retry_count=retry_count, max_retries=max_retries,
        hold=hold_noninteractive_transient, over_wait_cap=over_wait_cap, error_message=error_msg,
    )

    wait_time = 0.0
    if retry_count < max_retries:
        wait_time = compute_error_backoff(
            agent, api_error, retry_count=retry_count, max_retries=max_retries,
            is_rate_limited=is_rate_limited, is_zai_coding_overload=_is_zai_coding_overload,
            base_url=_base, model=_model, retry_wait_cap=5.0 if fast_failover else None, classified=classified,
        )
        if hold_noninteractive_transient:
            # Never back off past the window: the attempt after it ends must be the one that falls back.
            wait_time = min(wait_time, noninteractive_transient_retry_remaining(agent))
        if outage_open and wait_time >= outage_remaining_seconds(agent):
            # The retry would start at or past the outage bound: settle as spent instead.
            bound_spent = True
            retry_count = max_retries

    if retry_count >= max_retries:
        # Before fallback, rebuild the primary client once per API call block for transient
        # transport errors (stale pool, TCP reset). A socket that never opened defers the rebuild
        # behind a pending fallback chain; it is still owed when no fallback activates. A spent
        # unattended window or capped wait does not buy the dead route another recovery cycle.
        primary_recovery_allowed = (
            not over_wait_cap and not skip_to_fallback and not fast_failover and not bound_spent
            and not _retry.primary_recovery_attempted
        )
        defer_rebuild = primary_recovery_allowed and not rebuild_primary_before_fallback(agent, api_error)
        if (not defer_rebuild and primary_recovery_allowed
                and _rebuild_primary_once(agent, api_error, _retry, retry_count, max_retries)):
            retry_count = 0
            return _verdict("continue")
        if not _hook_declines_fallback:
            if agent._has_pending_fallback():
                agent._buffer_diagnostic_status(f"⚠️ Max retries ({max_retries}) exhausted — trying fallback...")
            reset_at = error_context.get("reset_at") if isinstance(error_context, dict) else None
            # An empty-chain rate-limit arm already happened in classified-error routing.
            # Do not arm again on terminal exhaustion, including after a durable-write failure.
            if ((not getattr(_retry, "shared_cooldown_arm_attempted", False) or agent._has_pending_fallback())
                    and agent._try_activate_fallback(reason=classified.reason, reset_at=reset_at)):
                # Direct ``return _verdict("break")`` is load-bearing: the restart handler
                # re-runs the pre-API preflight against the fallback's context window.
                active_system_prompt = _arm_fallback_restart(agent, api_messages, active_system_prompt, _retry)
                retry_count = compression_attempts = 0
                return _verdict("break")
        if defer_rebuild and _rebuild_primary_once(agent, api_error, _retry, retry_count, max_retries):
            retry_count = 0
            return _verdict("continue")
        # Fallback first (above); only with nothing left to move to does the bounded auto-recovery
        # ladder park the turn on a transient outage instead of ending it (#85426, #107307).
        from agent.turn_recovery_autorecover import auto_recover_after_exhaustion
        _ladder = None if over_wait_cap else auto_recover_after_exhaustion(
            agent, api_error, classified, _retry, messages=messages,
            conversation_history=conversation_history, api_call_count=api_call_count,
        )
        if _ladder is not None:
            if _ladder["action"] == "continue":
                retry_count = 0
            elif _ladder["action"] == "return":
                _settle_primary_exit()
            return _verdict(_ladder["action"], _ladder.get("result"))
        # Last resort for a user-started chat: a briefly-out route comes back on its own (#7049).
        if (_w := _wait_out()) is not None:
            return _w
        _notify_billing_exhausted(agent, classified)
        _settle_primary_exit()
        _delivered = settle_delivered_partial(agent, messages, current_turn_user_idx)
        _totals = {}
        if outage_open:
            _attempts, _wall_s = recovery_totals(agent)
            _totals = {"recovery_attempts": int(_attempts), "recovery_wall_s": _wall_s}
        return _verdict("return", max_retries_exhausted_result(
            agent, api_error, classified, attempts=attempts_made, is_rate_limited=is_rate_limited,
            error_msg=error_msg, api_kwargs=api_kwargs, api_messages=api_messages,
            messages=messages, conversation_history=conversation_history,
            api_call_count=api_call_count, approx_tokens=approx_tokens, provider=_provider,
            base_url=_base, model=_model, delivered=_delivered, **_totals,
        ))

    # Same preserve-redirect rule as the invalid-response wait: a steering correction
    # must survive backoff, not die as "Operation interrupted".
    _interrupted = interruptible_backoff_sleep(
        agent, wait_time, _retry, messages=messages, conversation_history=conversation_history,
        api_call_count=api_call_count,
        abort_message="Interrupt detected during retry wait, aborting.",
        interrupt_text=f"Operation interrupted: retrying API call after error (retry {retry_count}/{max_retries}).",
        activity_label=f"error retry backoff ({retry_count}/{max_retries})",
    )
    if _interrupted is not None:
        return _verdict("return", _interrupted)
    if _retry.restart_with_redirected_messages:
        # Leave the retry loop — the caller rebuilds this iteration from the correction
        # instead of re-firing the stale request.
        return _verdict("break")
    return _verdict("fallthrough")


def recover_with_pool_unless_declined(
    agent: Any, classified: Any, has_retried_429: bool, *, status_code: Any, error_context: Any,
) -> tuple[bool, bool]:
    """Pool rotation unless a provider error-classifier hook explicitly declined rotation."""
    if (getattr(classified, "error_context", None) or {}).get("hook_declines_rotation"):
        return False, has_retried_429
    return agent._recover_with_credential_pool(
        status_code=status_code, has_retried_429=has_retried_429, classified_reason=classified.reason,
        error_context=error_context, billing_unverified=classified.billing_unverified)
