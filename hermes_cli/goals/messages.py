"""User and relay records that establish what the goal owner actually requested."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

from hermes_cli.goals.judge import JUDGE_USER_MESSAGES_BLOCK_TEMPLATE, _USER_TYPED_KINDS
from hermes_cli.goals_authority import _is_user_typed
from hermes_cli.goals_relay_receipts import _relay_receipt_id, _relay_sender

logger = logging.getLogger(__name__)


# Runtime-injected user-role messages: never evidence of what the user said. Provenance
# (display_kind, compression flags) is the primary test; this list catches legacy rows written
# before the runtime typed every injection.
_SYNTHETIC_USER_PREFIXES = (
    "[Continuing toward", "[ASYNC DELEGATION", "[IMPORTANT:", "[System note", "[System:", "[CONTEXT COMPACTION",
    "[PRIOR CONTEXT", "[STILL IN PROGRESS", "[Cron delivery", "[Your active task list", "[Relay from",
    "[Goal set]", "[/loop wakeup",
)

_RELAY_HEADER_RE = re.compile(
    r"^\[relay from=hermes:(?P<profile>[^/\s\]]+)/(?P<session>[^\s\]]+) "
    r"receipt=[^\s\]]+(?: task=[^\s\]]+)?\]$"
)
_ANY_RELAY_HEADER_RE = re.compile(
    r"^\[relay from=[^\s\]]+ receipt=[^\s\]]+(?: task=[^\s\]]+)?\]$"
)
_USER_MESSAGES_MAX = 20
_USER_MESSAGES_MAX_CHARS = 8000

# Sessions whose user rows are written by agents or schedulers, never typed by a person.
_NON_HUMAN_SESSION_SOURCES = frozenset({"subagent", "cron", "tool", "kanban", "oneshot", "dryrun"})


def _authenticated_relay_sender(db: Any, relay: dict[str, Any], goal_session_id: str,
                                profile: str, receipts: dict[str, dict[str, Any]]) -> Optional[str]:
    """The sender session of a relay row when relay's ledger proves this exact delivery, else None.

    Requires a typed-shaped row (no runtime display_kind, not a synthetic/continuation prompt), a
    Hermes header naming this profile, a ledger receipt with the same sender delivered to this goal
    session at this exact row, and a sender that is a human topic session."""
    content = str(relay.get("content") or "")
    if str(relay.get("display_kind") or "") not in _USER_TYPED_KINDS or relay.get("compressed_summary"):
        return None
    if content.lstrip().startswith(_SYNTHETIC_USER_PREFIXES):
        return None
    sender = _relay_sender(content)
    if sender is None or not profile or sender[0] != profile or sender[1] == goal_session_id:
        return None
    receipt = receipts.get(_relay_receipt_id(content))
    if not receipt or str(receipt.get("status") or "") not in ("delivered", "replied"):
        return None
    if receipt.get("sender") != f"hermes:{profile}/{sender[1]}":
        return None
    if receipt.get("target") != f"hermes:{profile}/{goal_session_id}":
        return None
    # The header is agent-writable text, so only a receipt bound to this exact transcript row proves
    # delivery; an unbound (legacy) receipt could be replayed under a forged header. Fail closed.
    row_id = receipt.get("target_user_row")
    if row_id is None or str(row_id) != str(relay.get("id")):
        return None
    try:
        record = db.sessions.get(sender[1])
        info = {} if record is None else {"source": record.source, "model_config": record.model_config}
    except Exception:
        return None
    if not info or str(info.get("source") or "") in _NON_HUMAN_SESSION_SOURCES:
        return None
    # Delegate children inherit the gateway source (e.g. telegram); the creation marker is the proof.
    # Continuations copy model_config verbatim, so a delegate child's continuation carries it too.
    raw_config = info.get("model_config")
    config: Any = raw_config
    if isinstance(raw_config, str) and raw_config:
        try:
            config = json.loads(raw_config)
        except ValueError:
            return None
    if isinstance(config, dict) and config.get("_delegate_from"):
        return None
    return sender[1]


def _unwrap_steer(content: str) -> str:
    """The steer payload without the OUT-OF-BAND markers, so its own edge lines can be inspected."""
    text = content.strip()
    try:
        from agent.prompt_builder import STEER_MARKER_CLOSE, STEER_MARKER_OPEN
    except Exception:  # pragma: no cover - prompt builder ships with the runtime
        return text
    if text.startswith(STEER_MARKER_OPEN):
        text = text[len(STEER_MARKER_OPEN):]
        if text.rstrip().endswith(STEER_MARKER_CLOSE):
            text = text.rstrip()[: -len(STEER_MARKER_CLOSE)]
    return text.strip()


def _is_agent_origin(content: str) -> bool:
    """Whether a complete relay header line (any sender kind) appears anywhere in the row.

    The gateway's edge-line rule is not enough here: the busy queue joins rapid follow-ups with a
    bare newline, so a relay and Brian's next message can share one row with the header mid-text,
    and nothing marks where the relay ends. Such a row is never authority, so fail closed."""
    for text in (str(content or ""), _unwrap_steer(str(content or ""))):
        for line in text.splitlines():
            if _ANY_RELAY_HEADER_RE.fullmatch(line.strip()):
                return True
    try:
        from gateway.response_filters import is_agent_origin_text
        return bool(is_agent_origin_text(content))
    except Exception:  # pragma: no cover - gateway ships with the runtime
        return False


def _active_profile_name() -> str:
    """The turn's profile as relay addresses name it: the bound session profile, else HERMES_HOME's."""
    try:
        from gateway.session_context import bound_session_env
        if profile := bound_session_env("HERMES_SESSION_PROFILE"):
            return str(profile)
    except Exception:
        pass
    try:
        from hermes_cli.profiles import get_active_profile_name
        return str(get_active_profile_name() or "")
    except Exception:
        return ""


def _user_message_rows(session_id: str, since: float, *, until: float = 0.0,
                       limit: int = 500) -> list[dict[str, Any]]:
    """Newest-first typed user rows in ``[since, until)`` (``until`` 0 means now). Page raw rows
    until the typed bound is satisfied, so runtime rows cannot evict an approval from the window."""
    from hermes_cli.goals.manager import _get_session_db

    db = _get_session_db()
    if not session_id or db is None:
        return []

    def reader(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [row.as_dict() for row in db.messages.messages_by_role(*args, **kwargs)]
    try:
        wanted = max(int(limit), 1)
        page_size = 500
        before_id = 0
        typed: list[dict[str, Any]] = []
        while len(typed) < wanted:
            kwargs: dict[str, Any] = {"since": since, "limit": page_size, "before_id": before_id,
                                    "current_only": True}
            if until > 0:
                kwargs["until"] = until
            page = reader(session_id, "user", **kwargs)
            typed.extend(row for row in page if _is_user_typed(row))
            if len(page) < page_size:
                break
            before_id = int(page[-1]["id"])
        return typed[:wanted]
    except Exception as exc:
        logger.debug("goal judge: user message read failed: %s", exc)
        return []


def _relay_rows(db: Any, session_id: str, since: float, *, limit: Optional[int] = None) -> list[dict[str, Any]]:
    """Keyset-page relay deliveries in the goal window, scanning all rows by default.

    Relay deliveries are sparse among user rows, so a raw-row cap can hide an older valid delivery
    behind hundreds of newer notifications. The default scans the complete bounded goal window.
    """
    wanted = None if limit is None else max(int(limit), 1)
    page_size = 500
    before_id = 0
    relays: list[dict[str, Any]] = []
    while wanted is None or len(relays) < wanted:
        try:
            page = [row.as_dict() for row in db.messages.messages_by_role(
                session_id, "user", since=since, limit=page_size, before_id=before_id or None, current_only=True)]
        except Exception as exc:
            logger.debug("goal judge: relay row read failed: %s", exc)
            break
        relays.extend(row for row in page if _relay_sender(str(row.get("content") or "")) is not None)
        if len(page) < page_size:
            break
        before_id = int(page[-1]["id"])
    return relays if wanted is None else relays[:wanted]


def _render_user_messages_block(session_id: Optional[str], since: float) -> str:
    """Render bounded authoritative user messages, including typed messages from relay senders."""
    from hermes_cli.goals.manager import _get_session_db, _relay_ledger_receipts, _user_message_rows

    if not session_id or since <= 0:
        return ""
    db = _get_session_db()
    if db is None:
        return ""
    entries: list[tuple[float, int, str]] = []
    seen: set[tuple[str, Any]] = set()
    current_rows = _user_message_rows(session_id, since)
    for row in current_rows:
        content = row.get("content")
        if isinstance(content, str) and content.strip():
            key = (session_id, row.get("id"))
            if key not in seen:
                seen.add(key)
                entries.append((float(row.get("timestamp") or 0), int(row.get("id") or 0),
                                f"- Brian (this session):\n{content}"))

    active_profile = _active_profile_name()
    relay_rows = _relay_rows(db, session_id, since)
    receipts = _relay_ledger_receipts(
        _relay_receipt_id(str(r.get("content") or "")) for r in relay_rows
        if _relay_sender(str(r.get("content") or "")) is not None)
    for relay in relay_rows:
        sender_session = _authenticated_relay_sender(db, relay, session_id, active_profile, receipts)
        if sender_session is None:
            continue
        # Only what the user typed in the sender session before this delivery can be what it carries.
        relay_at = float(relay.get("timestamp") or 0)
        if relay_at <= 0:
            continue
        title = None
        try:
            title = db.sessions.get_title(sender_session)
        except Exception:
            pass
        label = title or sender_session
        for row in _user_message_rows(sender_session, since, until=relay_at):
            content = row.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            key = (sender_session, row.get("id"))
            if key in seen:
                continue
            seen.add(key)
            entries.append((float(row.get("timestamp") or 0), int(row.get("id") or 0),
                            f"- Brian (in session {label}):\n{content}"))
    if not entries:
        return ""
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    # Pack newest-first and stop at the first message that does not fit: skipping it could keep an
    # older approval while dropping a newer refusal. Never excerpt an authority message.
    kept: list[str] = []
    chars = 0
    for _timestamp, _id, text in entries[:_USER_MESSAGES_MAX]:
        if chars + len(text) > _USER_MESSAGES_MAX_CHARS:
            label = text.split("\n", 1)[0]
            kept.append(f"{label}\n[message of {len(text)} characters omitted as too long to judge; "
                        "it and every older message are not shown and grant no authority]")
            break
        kept.append(text)
        chars += len(text)
    kept.reverse()
    return JUDGE_USER_MESSAGES_BLOCK_TEMPLATE.format(user_message_lines="\n".join(kept)) if kept else ""
