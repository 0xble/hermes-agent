"""Persisted-turn receipt projection for gateway turn completion."""

from __future__ import annotations

from session_rules.turns import _DB_PERSISTED_MARKER


# run_conversation result keys the gateway projection carries verbatim so a finite viewer's
# `-z --usage-file` ledger (hermes_cli/oneshot._USAGE_KEYS) reads what the in-process path did.
_LEDGER_PASSTHROUGH_KEYS = (
    "estimated_cost_usd", "cost_status", "cost_source", "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens", "total_tokens", "provider", "turn_exit_reason", "service_tier",
)

# Beside ``failure_reason`` and ``error``: what ``agent.error_surface.build_error_surface_from_result`` reads,
# so the authority's ``message.complete`` carries the same error card the TUI path builds;
# ``usage_window_message`` also marks a window-plan refusal for the chat rewording.
_FAILURE_DESCRIPTOR_KEYS = (
    "auth_kind", "free_tier", "free_plan_limit", "failure_retryable", "failure_resets_at",
    "usage_window_message", "primary_auth_failure")


def _observed_turn_persist_message(run_message, override, live_text):
    """Retain the clean native-image input when an observed group wraps its live view.

    The durable user row for an observed-group turn: the clean text, or for a native image turn the
    pre-wrap content-part list (a str override cannot replace list content, so the wrapped list would be
    persisted and re-wrapped every turn). A clean override still swaps the live text's leading copy."""
    if not isinstance(run_message, list):
        return override if override is not None else live_text
    first = run_message[0] if run_message else None
    if (isinstance(override, str) and isinstance(first, dict) and first.get("type") == "text"
            and isinstance(live_text, str) and str(first.get("text", "")).startswith(live_text)):
        return [{**first, "text": override + first["text"][len(live_text):]}, *run_message[1:]]
    return run_message


def _persisted_turn(agent, agent_history, result, compressions) -> dict | None:
    """``message.complete.persisted_turn`` for this turn, the receipt the TUI gateway's own turns
    publish: clients bind the streamed reply to its stored row instead of comparing words. The
    agent copies ``conversation_history`` into its message list, so an untouched pre-turn prefix
    is the same dicts (transcript rows here carry no ``_row_id`` to compare)."""
    from agent.persisted_turn_receipt import persisted_turn_receipt
    if not isinstance(result, dict):
        return None
    status = ("interrupted" if result.get("interrupted")
              else "error" if result.get("failed") or result.get("error") else "complete")
    return persisted_turn_receipt(
        result.get("messages"), getattr(agent, "_persist_user_message_idx", None), agent_history,
        result.get("final_response"), status,
        compression_unchanged=type(compressions) is int and compressions == getattr(
            getattr(agent, "context_compressor", None), "compression_count", None),
        prefix_row_matches=lambda before, after: before is after)


def _agent_persisted_flag(result, agent) -> bool:
    """Whether the runtime that ran this turn already wrote its rows to SQLite. An explicit
    ``agent_persisted`` in *result* (codex app-server) wins; otherwise the agent must actually
    hold the session DB handle the gateway injected at turn START. Defaulting to the runner's
    CURRENT ``_session_db`` instead let a handle that recovered mid-turn (retry-backoff window
    closing, a pinned handle re-resolved) claim a turn that was built with none: the agent's
    flush no-ops without a handle, the gateway then skips its own transcript write, and the
    turn never reaches state.db while sessions.json keeps touching (#140823)."""
    explicit = result.get("agent_persisted")
    if explicit is not None:
        return bool(explicit)
    if agent is None or getattr(agent, "_session_db", None) is None:
        return False
    # A DB handle is not evidence of a successful flush: on a persistence failure the gateway owns the
    # retryable user row only when the agent never wrote it. The turn-start flush stamps the row it wrote
    # (``_db_persisted``), and a later tool-round failure must not get a second copy of that row.
    if str(result.get("failure_reason") or "").startswith("session_persistence_failed:"):
        idx, messages = getattr(agent, "_persist_user_message_idx", None), result.get("messages") or []
        user_row = messages[idx] if isinstance(idx, int) and 0 <= idx < len(messages) else None
        return isinstance(user_row, dict) and bool(user_row.get(_DB_PERSISTED_MARKER))
    return True
