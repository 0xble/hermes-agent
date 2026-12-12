"""Persisted-turn receipt projection for gateway turn completion."""

from __future__ import annotations

from session_rules.turns import _DB_PERSISTED_MARKER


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
