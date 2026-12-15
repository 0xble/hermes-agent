"""Per-response usage accounting for the conversation turn loop.

After every model API call that reported usage, ``bill_response`` bills it once (per-session
token/cost counters, the serving route's row, the state.db token-delta queue and the
observability log line) and ``fold_response_context`` folds a validated response into the
context compressor (``update_from_response`` + the compression-budget rearm latch) and the
usage anchor for display/compression math; ``record_response_usage`` does both. MoA sessions additionally
fold advisor fan-out usage into the reported counts and price the aggregator at its REAL
model/provider. Logger name stays ``agent.conversation_loop`` for caplog parity.
"""

from __future__ import annotations

import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Dict, List

from agent.image_token_cost import calibrate_from_usage
from agent.reasoning_effort import effort_log_label
from agent.usage_anchor import capture_usage_anchor, set_usage_anchor
from agent.usage_pricing import estimate_usage_cost, normalize_usage, with_served_service_tier

logger = logging.getLogger("agent.conversation_loop")


def _agent_session_source(agent: Any) -> str:
    """The surface the agent's own row create would stamp (``_ensure_db_session``), so an
    accounting guard that wins the row-creation race never mints an anonymous session."""
    from agent.session_source import session_source_for
    return session_source_for(getattr(agent, "platform", None))


def _cache_clock_column(event: Any) -> dict[str, str]:
    """``prompt_cache_clock`` kwarg for the token batch: only when this response moved the clock."""
    if event is None:
        return {}
    from agent.prompt_cache_clock import event_to_json
    return {"prompt_cache_clock": event_to_json(event)}


@dataclass
class ResponseUsageOutcome:
    """``compression_attempts`` is the (possibly rearmed-to-zero) budget counter;
    ``rearmed`` tells the loop to also clear its preflight-block latch."""

    compression_attempts: int
    rearmed: bool = False


def note_response_reasoning_tokens(agent: Any, response: Any) -> None:
    """Record *response*'s own reported reasoning count; ``_build_assistant_message`` stamps it on
    every row the response becomes (the replay price of its encrypted reasoning, replayed_reasoning.py).
    Set once per response, before any row is built, so a row never carries an earlier response's count.
    ``response.usage`` is the aggregator's own usage: MoA advisors' thinking never replays."""
    usage = getattr(response, "usage", None)
    agent._last_response_reasoning_tokens = (
        normalize_usage(usage, provider=agent.provider, api_mode=agent.api_mode).reasoning_tokens if usage else 0
    )


def _loop_mod():
    """Lazy ``agent.conversation_loop`` import (avoids an import cycle)."""
    import agent.conversation_loop as _cl

    return _cl


def _fold_moa_usage(agent, canonical_usage):
    """MoA: fold advisor fan-out usage into REPORTED token counts (only aggregator usage is
    returned, so advisor spend would be invisible) and flush the full-turn trace when
    ``moa.save_traces`` is on. Returns ``(client, canonical_usage, advisor_cost)``."""
    _moa_ref_cost = None
    _moa_client = getattr(agent, "client", None)
    if _moa_client is not None and hasattr(_moa_client, "consume_reference_usage"):
        try:
            _ref_usage, _moa_ref_cost = _moa_client.consume_reference_usage()
            if _ref_usage is not None:
                canonical_usage = canonical_usage + _ref_usage
        except Exception as _moa_acct_exc:  # pragma: no cover - defensive
            logger.debug("MoA reference usage accounting failed: %s", _moa_acct_exc)
    if _moa_client is not None and hasattr(_moa_client, "consume_and_save_trace"):
        try:
            # Streaming path: pass the streamed acting text so the trace is self-contained.
            _agg_streamed_text = getattr(agent, "_current_streamed_assistant_text", "") or ""
            _moa_client.consume_and_save_trace(
                agent.session_id, aggregator_output_fallback=_agg_streamed_text or None
            )
        except Exception as _moa_trace_exc:  # pragma: no cover - defensive
            logger.debug("MoA trace flush failed: %s", _moa_trace_exc)
    return _moa_client, canonical_usage, _moa_ref_cost


def log_response_service_tier(agent: Any, response: Any, api_kwargs: dict[str, Any]) -> None:
    """Audit the negotiated wire tier, not the session's preferred Fast mode.

    Missing echoes are unknown, never proof that the requested tier was served.
    Runs before validation/accounting so usage-less and retried responses count too.
    """
    if getattr(agent, "api_mode", None) not in {"codex_responses", "chat_completions"}:
        return
    extra = api_kwargs.get("extra_body")
    requested = (extra.get("service_tier", api_kwargs.get("service_tier"))
                 if isinstance(extra, dict) else api_kwargs.get("service_tier"))
    requested = requested.strip().lower() if isinstance(requested, str) else ""
    usage = with_served_service_tier(normalize_usage(None), response)
    served = (usage.raw_usage or {}).get("service_tier")
    logger.info(
        "speed tier: session=%s model=%s provider=%s route=%s requested=%s served=%s",
        getattr(agent, "session_id", None) or "unknown",
        api_kwargs.get("model") or getattr(agent, "model", "unknown"),
        getattr(agent, "provider", None) or "unknown", agent.api_mode,
        requested or "none", served or "unreported",
    )


def _note_response_usage(agent: Any, usage: Any = None) -> None:
    if not getattr(agent, "_request_usage_ledger_owned_by_auxiliary", False):
        from hermes_cli.observability.request_usage_ledger import note_response
        note_response(agent, usage)


def _fold_route_usage(agent: Any, usage: Any = None, cost_usd: Any = None, *, api_calls: int = 1) -> None:
    """Per-serving-route usage for agents that opt in with ``_route_usage = {}`` (cache-parity forks, whose
    parent attributes their spend per model). The session counters stay aggregate for budgets."""
    routes = getattr(agent, "_route_usage", None)
    if not isinstance(routes, dict):
        return
    row = routes.setdefault((agent.model, agent.provider, agent.base_url), {"api_calls": 0})
    row["api_calls"] += api_calls
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
        row[key] = row.get(key, 0) + int(getattr(usage, key, 0) or 0)
    if cost_usd is not None:
        row["estimated_cost_usd"] = (row.get("estimated_cost_usd") or 0.0) + float(cost_usd)


def settle_moa_reference_usage(agent: Any) -> None:
    """Bill MoA advisor spend still pending on the facade to the MoA route. Advisors bill during
    preparation, but ``bill_response`` folds them only into a usage-bearing aggregator response:
    a usage-less or failed aggregator, or a switch off the MoA route, must not drop that spend from
    the session counters (review budgets read them) or the route's usage row. Idempotent: the
    facade's pending totals are consumed."""
    client = getattr(agent, "client", None)
    consume = getattr(client, "consume_reference_usage", None)
    if not callable(consume):
        return
    try:
        usage, cost = consume()
    except Exception:
        logger.debug("MoA reference usage settlement failed", exc_info=True)
        return
    if not usage or not (usage.total_tokens or cost):
        return
    agent.session_prompt_tokens += usage.prompt_tokens
    agent.session_completion_tokens += usage.output_tokens
    agent.session_total_tokens += usage.total_tokens
    agent.session_input_tokens += usage.input_tokens
    agent.session_output_tokens += usage.output_tokens
    agent.session_cache_read_tokens += usage.cache_read_tokens
    agent.session_cache_write_tokens += usage.cache_write_tokens
    agent.session_reasoning_tokens += usage.reasoning_tokens
    cost_usd = float(cost) if isinstance(cost, (int, float)) else None
    if cost_usd is not None:
        agent.session_estimated_cost_usd += cost_usd
    # Advisor requests are not acting-route API calls: tokens only.
    _fold_route_usage(agent, usage, cost_usd, api_calls=0)
    if agent._session_db and agent.session_id:
        try:
            if not agent._session_db_created:
                agent._ensure_db_session()
            agent._session_db.queue_token_counts(
                agent.session_id, source=_agent_session_source(agent),
                input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens,
                reasoning_tokens=usage.reasoning_tokens, estimated_cost_usd=cost_usd,
                cost_status="estimated" if cost_usd is not None else None,
                billing_provider=agent.provider, billing_base_url=agent.base_url, model=agent.model,
                api_call_count=0, task=getattr(agent, "_turn_route_task", "") or "",
            )
        except Exception:  # silent loss here undercounts analytics
            logger.debug("MoA advisor token persistence failed (session=%s)", agent.session_id, exc_info=True)


@dataclass
class BilledUsage:
    """What ``bill_response`` measured, for ``fold_response_context`` to reuse."""

    usage_dict: dict[str, Any]
    context_prompt_tokens: Any
    aggregator_usage: Any


def record_response_usage(
    agent: Any, response: Any, *, messages: list[dict[str, Any]], api_call_count: int,
    api_duration: float, compression_attempts: int, max_compression_attempts: int,
) -> ResponseUsageOutcome:
    """Bill ``response`` and fold its usage into compressor and anchor state, in one step.
    The turn loop calls the two halves separately (``check_api_response``)."""
    billed = bill_response(agent, response, api_duration=api_duration)
    return fold_response_context(
        agent, billed, messages=messages, api_call_count=api_call_count,
        compression_attempts=compression_attempts, max_compression_attempts=max_compression_attempts,
    )


def fold_response_context(
    agent: Any, billed: BilledUsage | None, *, messages: list[dict[str, Any]], api_call_count: int,
    compression_attempts: int, max_compression_attempts: int,
) -> ResponseUsageOutcome:
    """Compressor, anchor and context-probe state from a billed response. No-usage responses
    only consume a pending compaction verdict."""
    compressor = agent.context_compressor
    if billed is None:
        if getattr(compressor, "awaiting_real_usage_after_compression", False):
            # No usage -> cannot adjudicate the prior compaction; consume the
            # pending verdict so later readings aren't charged to it and
            # preflight deferral isn't latched indefinitely.
            compressor.update_from_response({})
        _note_usage_less = getattr(compressor, "note_usage_less_response", None)
        if callable(_note_usage_less):
            _note_usage_less()
        return ResponseUsageOutcome(compression_attempts=compression_attempts)
    compression_attempts, rearmed = _fold_context_state(
        agent, messages, billed.usage_dict, api_call_count=api_call_count,
        context_prompt_tokens=billed.context_prompt_tokens, aggregator_usage=billed.aggregator_usage,
        compression_attempts=compression_attempts, max_compression_attempts=max_compression_attempts,
    )
    return ResponseUsageOutcome(compression_attempts=compression_attempts, rearmed=rearmed)


def bill_response(agent: Any, response: Any, *, api_duration: float) -> BilledUsage | None:
    """Bill one provider response exactly once: request ledger, session counters, cost, the
    serving route's usage row, state.db and the API-call log line. Runs before any branch can
    switch routes, so budgets and per-route accounting always see the serving route's spend.
    Returns the measured usage, or None when the response reported none."""
    # Count every completed provider attempt, including providers that omit usage.
    # Token/cost accounting below stays gated on real usage, but the request itself
    # must remain observable.
    agent.session_api_calls += 1
    if not (hasattr(response, 'usage') and response.usage):
        logger.info(
            "API call #%d: model=%s provider=%s in=? out=? total=? latency=%.1fs usage=unavailable effort=%s",
            agent.session_api_calls, agent.model, agent.provider or "unknown", api_duration,
            effort_log_label(getattr(agent, "reasoning_config", None)),
        )
        _note_response_usage(agent, None)
        _fold_route_usage(agent)
        settle_moa_reference_usage(agent)
        return None

    canonical_usage = with_served_service_tier(
        normalize_usage(response.usage, provider=agent.provider, api_mode=agent.api_mode), response)
    _note_response_usage(agent, canonical_usage)
    # Aggregator-only usage kept for pricing: advisor tokens are priced at each advisor's
    # OWN model rate and added as dollars below.
    aggregator_usage = canonical_usage
    _moa_client, canonical_usage, _moa_ref_cost = _fold_moa_usage(agent, canonical_usage)
    prompt_tokens = canonical_usage.prompt_tokens
    completion_tokens = canonical_usage.output_tokens
    total_tokens = canonical_usage.total_tokens
    # Gemini long decode sums every hop's re-sent prefix into prompt_tokens (billing, session totals);
    # the context actually in the window is the first hop's prompt: compaction and the meter read that.
    _initial_prompt = getattr(response.usage, "initial_prompt_tokens", None)
    context_prompt_tokens = _initial_prompt if isinstance(_initial_prompt, int) and _initial_prompt > 0 else None
    # The canonical buckets follow the same split, so engines reading them never see cache_read > prompt.
    _initial_cached = getattr(response.usage, "initial_cached_tokens", 0) if context_prompt_tokens else None
    context_cache_read = _initial_cached if isinstance(_initial_cached, int) else None
    # Canonical token + cache buckets for context engines; legacy keys stay for back-compat.
    usage_dict = {
        "prompt_tokens": context_prompt_tokens or prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": (context_prompt_tokens + completion_tokens) if context_prompt_tokens else total_tokens,
        "input_tokens": (context_prompt_tokens - context_cache_read) if context_cache_read is not None else canonical_usage.input_tokens,
        "output_tokens": canonical_usage.output_tokens,
        "cache_read_tokens": canonical_usage.cache_read_tokens if context_cache_read is None else context_cache_read,
        "cache_write_tokens": canonical_usage.cache_write_tokens,
        "reasoning_tokens": canonical_usage.reasoning_tokens,
    }

    agent.session_prompt_tokens += prompt_tokens
    agent.session_completion_tokens += completion_tokens
    agent.session_total_tokens += total_tokens
    agent.session_input_tokens += canonical_usage.input_tokens
    agent.session_output_tokens += canonical_usage.output_tokens
    agent.session_cache_read_tokens += canonical_usage.cache_read_tokens
    agent.session_cache_write_tokens += canonical_usage.cache_write_tokens
    agent.session_reasoning_tokens += canonical_usage.reasoning_tokens
    # Rolling history for status-bar averages (last 10).
    with suppress(Exception):
        hist = getattr(agent, "_api_latency_history", None)
        if hist is not None:
            hist.append(float(api_duration))
        ohist = getattr(agent, "_api_output_history", None)
        if ohist is not None:
            ohist.append(int(canonical_usage.output_tokens or 0))

    _cache_pct = ""
    if canonical_usage.cache_read_tokens and prompt_tokens:
        _cache_pct = f" cache={canonical_usage.cache_read_tokens}/{prompt_tokens} ({100*canonical_usage.cache_read_tokens/prompt_tokens:.0f}%)"
    # write= is the money (cache writes cost 50x a read); id= is what a provider needs to look the
    # request up; upstream= is who actually served it when the route reports that (OpenRouter's
    # `provider`). Diagnosing the 1,393-agent run's cache misses took a DB join and a live probe
    # because none of the three were on this line.
    if canonical_usage.cache_write_tokens:
        _cache_pct += f" write={canonical_usage.cache_write_tokens}"
    _rid = getattr(response, "id", None)
    _ident = f" id={_rid}" if isinstance(_rid, str) and _rid else ""
    _upstream = getattr(response, "provider", None)
    if isinstance(_upstream, str) and _upstream:
        _ident += f" upstream={_upstream}"
    logger.info(
        "API call #%d: model=%s provider=%s in=%d out=%d total=%d latency=%.1fs%s%s effort=%s",
        agent.session_api_calls, agent.model, agent.provider or "unknown",
        prompt_tokens, completion_tokens, total_tokens,
        api_duration, _cache_pct, _ident, effort_log_label(getattr(agent, "reasoning_config", None)),
    )
    # nous.anthropic_wire=auto: the session's wire is decided once, from this first response.
    if agent.session_api_calls == 1 and (agent.provider or "") == "nous":
        with suppress(Exception):
            from agent.nous_wire import maybe_switch_wire_after_first_response
            maybe_switch_wire_after_first_response(agent, response, agent.session_api_calls)

    # MoA: agent.model/provider are the virtual preset/"moa" with no pricing entry, silently
    # dropping aggregator spend. Price at the REAL model/provider from the aggregator slot.
    _agg_cost_model, _agg_cost_provider, _agg_cost_base_url = agent.model, agent.provider, agent.base_url
    _agg_slot = getattr(_moa_client, "last_aggregator_slot", None) if _moa_client is not None else None
    if _agg_slot and _agg_slot.get("model"):
        _agg_cost_model = _agg_slot["model"]
        _agg_cost_provider = _agg_slot.get("provider") or agent.provider
        _agg_cost_base_url = _agg_slot.get("base_url") or agent.base_url
    from agent.prompt_cache_clock import record_cache_response
    _cache_event = record_cache_response(
        agent, aggregator_usage, model=agent.model, provider=agent.provider, base_url=agent.base_url,
        api_mode=agent.api_mode)
    cost_result = estimate_usage_cost(
        _agg_cost_model, aggregator_usage, provider=_agg_cost_provider,
        base_url=_agg_cost_base_url, api_key=getattr(agent, "api_key", ""),
    )
    # Cost delta = aggregator + MoA advisor cost (already priced per-advisor at each
    # advisor's own model rate), so state.db's estimated_cost_usd matches the folded
    # token counts.
    _cost_delta = None
    if cost_result.amount_usd is not None:
        _cost_delta = float(cost_result.amount_usd)
        agent.session_estimated_cost_usd += _cost_delta
    if _moa_ref_cost is not None:
        try:
            _moa_cost = float(_moa_ref_cost)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            _moa_cost = None
        if _moa_cost is not None:
            agent.session_estimated_cost_usd += _moa_cost
            _cost_delta = (_cost_delta or 0.0) + _moa_cost
    agent.session_cost_status = cost_result.status
    agent.session_cost_source = cost_result.source
    _fold_route_usage(agent, canonical_usage, _cost_delta)
    # A provider-billed delta is persisted as "actual" only when it is exactly that billed
    # amount; folded MoA advisor estimates make the delta an estimate again.
    _persist_status = cost_result.status
    if _persist_status == "actual" and _moa_ref_cost is not None:
        _persist_status = "estimated"

    # Persist per-call token deltas for any session_id so non-CLI runs can't lose
    # accounting; gateway/session-store writes use absolute totals and safely overwrite
    # these deltas. Enqueued, not written (a cold state.db UPDATE here stalled the tool
    # loop); drained at finalize via _persist_session.
    # Keep spare fallback budgets aligned with the same canonical usage object that
    # is persisted to state.db; direct primary use never sets this marker.
    from agent.turn_usage_spare import record_spare_fallback_usage
    record_spare_fallback_usage(agent, canonical_usage)

    if agent._session_db and agent.session_id:
        try:
            # Ensure the row exists: under concurrent SQLite load the initial
            # _ensure_db_session() may fail, and UPDATE on a missing row affects 0 rows.
            if not agent._session_db_created:
                agent._ensure_db_session()
            agent._session_db.queue_token_counts(
                agent.session_id,
                source=_agent_session_source(agent),
                input_tokens=canonical_usage.input_tokens,
                output_tokens=canonical_usage.output_tokens,
                cache_read_tokens=canonical_usage.cache_read_tokens,
                cache_write_tokens=canonical_usage.cache_write_tokens,
                reasoning_tokens=canonical_usage.reasoning_tokens,
                estimated_cost_usd=_cost_delta,
                cost_status=_persist_status,
                cost_source=cost_result.source,
                billing_provider=agent.provider,
                billing_base_url=agent.base_url,
                billing_mode="subscription_included"
                if cost_result.status == "included" else None,
                model=agent.model,
                api_call_count=1,
                task=getattr(agent, "_turn_route_task", "") or "",
                **_cache_clock_column(_cache_event),
            )
        except Exception as e:  # silent loss here undercounts analytics
            logger.debug(
                "Token persistence failed (session=%s, tokens=%d): %s",
                agent.session_id, total_tokens, e, exc_info=True,
            )

    if agent.verbose_logging:
        logging.debug(f"Token usage: prompt={usage_dict['prompt_tokens']:,}, completion={usage_dict['completion_tokens']:,}, total={usage_dict['total_tokens']:,}")

    # Report cache stats for any provider that returns ``prompt_tokens_details.cached_tokens``,
    # not only when we inject cache_control markers.
    cached = canonical_usage.cache_read_tokens
    written = canonical_usage.cache_write_tokens
    prompt = usage_dict["prompt_tokens"]
    if (cached or written) and not agent.quiet_mode:
        hit_pct = (cached / prompt * 100) if prompt > 0 else 0
        agent._vprint(
            f"{agent.log_prefix}   💾 Cache: "
            f"{cached:,}/{prompt:,} tokens "
            f"({hit_pct:.0f}% hit, {written:,} written)"
        )
    return BilledUsage(usage_dict, context_prompt_tokens, aggregator_usage)


def _fold_context_state(
    agent: Any, messages: list[dict[str, Any]], usage_dict: dict[str, Any], *,
    api_call_count: int, context_prompt_tokens: Any, aggregator_usage: Any,
    compression_attempts: int, max_compression_attempts: int,
) -> tuple[int, bool]:
    """Compressor, usage-anchor and context-probe state from one response's usage."""
    rearmed = False
    compressor = agent.context_compressor
    # Capture the boundary latch before update_from_response() consumes it: only the real
    # prompt count right after a compaction rearms the budget.
    _completed_compaction_pending = bool(
        getattr(compressor, "_verify_compaction_cleared_threshold", False)
    )
    compressor.update_from_response(usage_dict)
    # Usage-anchored accounting: snapshot exact provider usage against the durable
    # transcript (main-loop ONLY; MoA uses pre-fold aggregator usage). The display meter
    # anchors on the turn's FIRST response: later same-turn responses inflate
    # prompt_tokens with replayed thinking. Display-only; compression math uses real usage.
    # The provider just priced this request exactly: if the delta since the previous anchor
    # introduced images, the residual is their real per-image cost (learned before re-anchoring).
    calibrate_from_usage(agent, messages, context_prompt_tokens or aggregator_usage.prompt_tokens)
    _new_anchor = capture_usage_anchor(
        context_prompt_tokens or aggregator_usage.prompt_tokens, aggregator_usage.output_tokens, messages
    )
    if _new_anchor is not None:
        set_usage_anchor(agent, _new_anchor, turn_base=api_call_count == 1)
    _compression_threshold = int(getattr(compressor, "threshold_tokens", 0) or 0)
    if _loop_mod()._should_rearm_compression_budget(
        compression_attempts, completed_compaction_pending=_completed_compaction_pending,
        prompt_tokens=usage_dict["prompt_tokens"], threshold_tokens=_compression_threshold,
    ):
        logger.info(
            "Compression budget rearmed after provider-confirmed "
            "recovery: prompt=%s < threshold=%s (attempts were %s/%s)",
            f"{usage_dict['prompt_tokens']:,}",
            f"{_compression_threshold:,}",
            compression_attempts,
            max_compression_attempts,
        )
        compression_attempts = 0
        # Confirmed recovery also clears the loop's stale insufficient-progress verdict
        # (``_preflight_compression_blocked``), else a later pressure spike grows unchecked.
        rearmed = True

    # Stash canonical usage for on_turn_complete(); keep the latest call's.
    agent._last_turn_usage = dict(usage_dict)
    # The parent's CURRENT prompt size for headroom math (delegate summary budgets): the
    # aggregator's own prompt, never the MoA-folded total (advisor prompts are not in this context).
    agent._last_prompt_size_tokens = int(context_prompt_tokens or aggregator_usage.prompt_tokens or 0)

    # Persist only provider-confirmed context lengths, not probe tiers.
    if getattr(compressor, "_context_probed", False):
        ctx = compressor.context_length
        if getattr(compressor, "_context_probe_persistable", False):
            from agent.model_metadata import save_provider_context_length

            save_provider_context_length(agent.model, agent.base_url, ctx, agent.provider)
            agent._safe_print(f"{agent.log_prefix}💾 Cached context length: {ctx:,} tokens for {agent.model}")
        compressor._context_probed = False
        compressor._context_probe_persistable = False
    return compression_attempts, rearmed
