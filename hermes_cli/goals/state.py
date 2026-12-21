"""Completion contracts and the durable per-session goal state."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from hermes_cli.goals_gate import GoalGate
from hermes_cli.goals_peers import parse_pending_peers
from session_rules.automation import DEFAULT_MAX_TURNS


def normalize_goal_max_turns(value: Any, default: int = DEFAULT_MAX_TURNS) -> int:
    """Normalize a goal budget; zero is the explicit unlimited sentinel."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return int(default)
    return parsed if parsed >= 0 else int(default)


# ── Completion contract ───────────────────────────────────────────────

# The five contract fields, in display order (after OpenAI Codex's "strong goal" guidance: what
# "done" means, how to prove it, what must not regress, what is in bounds, when to stop and ask).
# A bare free-form goal stays fully supported — empty fields are omitted from every prompt.
_CONTRACT_FIELDS = ("outcome", "verification", "constraints", "boundaries", "stop_when")

_CONTRACT_LABELS = {
    "outcome": "Outcome", "verification": "Verification", "constraints": "Constraints",
    "boundaries": "Boundaries", "stop_when": "Stop when blocked",
}

# Inline-input aliases the user may type before a value (`verify: tests pass`, `done when: ...`).
_CONTRACT_ALIASES = {
    "outcome": "outcome", "goal": "outcome", "done": "outcome", "done when": "outcome",
    "verification": "verification", "verify": "verification", "verified by": "verification",
    "evidence": "verification", "proof": "verification",
    "constraints": "constraints", "constraint": "constraints", "preserve": "constraints",
    "must not": "constraints", "do not change": "constraints",
    "boundaries": "boundaries", "boundary": "boundaries", "scope": "boundaries",
    "allowed": "boundaries", "files": "boundaries",
    "stop when": "stop_when", "stop_when": "stop_when", "blocked": "stop_when",
    "stop if blocked": "stop_when", "give up when": "stop_when",
}


@dataclass
class GoalContract:
    """Optional structured completion contract; empty fields are omitted everywhere."""
    outcome: str = ""
    verification: str = ""
    constraints: str = ""
    boundaries: str = ""
    stop_when: str = ""

    def is_empty(self) -> bool:
        return not any(getattr(self, f).strip() for f in _CONTRACT_FIELDS)

    def to_dict(self) -> dict[str, str]:
        return {f: getattr(self, f) for f in _CONTRACT_FIELDS}

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> GoalContract:
        if not isinstance(data, dict):
            return cls()
        return cls(**{f: str(data.get(f) or "").strip() for f in _CONTRACT_FIELDS})

    def render_block(self) -> str:
        """Non-empty fields as a labelled block; empty contract → empty string."""
        return "\n".join(f"- {_CONTRACT_LABELS[f]}: {getattr(self, f).strip()}" for f in _CONTRACT_FIELDS if getattr(self, f).strip())


def parse_contract(text: str) -> tuple[str, GoalContract]:
    """Split user-typed goal text into a headline + contract from inline ``field: value`` lines.

    A headline without an explicit ``outcome:`` IS the outcome — it is not duplicated into the
    contract block (the goal text already carries it), so outcome stays empty in that case.
    """
    if not text:
        return "", GoalContract()
    headline_parts: list[str] = []
    fields: dict[str, list[str]] = {f: [] for f in _CONTRACT_FIELDS}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if ":" in line:
            prefix, _, value = line.partition(":")
            key = _CONTRACT_ALIASES.get(prefix.strip().lower())
            if key is not None and value.strip():
                fields[key].append(value.strip())
                continue
        headline_parts.append(line)
    contract = GoalContract(**{f: " ".join(v).strip() for f, v in fields.items()})
    return " ".join(headline_parts).strip(), contract


def _normalize_item_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _split_text_units(text: str) -> list[str]:
    """Split a text contract field into independently removable items."""
    items = (_normalize_item_text(part.strip().rstrip(";").strip())
             for part in re.split(r"\n+|(?<=[.!?;])(?=\s|$)", text or ""))
    # Filter after stripping separators so a bare ";" never becomes an empty numbered item.
    return [item for item in items if item]


def contract_items(field_name: str, value: Any) -> list[str]:
    """Return the canonical atomic items for one contract or subgoal field.

    Contract text is sentence/separator-delimited; each subgoal list entry is already
    atomic and must never be split into sentences. Item identity is exact after
    whitespace normalization: case, punctuation, and quoted text remain significant.
    """
    if field_name == "subgoals":
        values = value if isinstance(value, list) else [value]
        return [_normalize_item_text(item) for item in values if _normalize_item_text(item)]
    if field_name not in _CONTRACT_FIELDS:
        raise ValueError(f"unknown goal item field: {field_name}")
    values = value if isinstance(value, list) else [value]
    return [item for raw in values for item in _split_text_units(str(raw or ""))]


def _render_extra_criteria(subgoals: list[str]) -> str:
    return "\n".join(f"- Extra criterion {i}: {text}" for i, text in enumerate(subgoals, start=1))


# ── Goal state ────────────────────────────────────────────────────────

@dataclass
class GoalState:
    """Serializable goal state stored per session."""
    goal: str
    status: str = "active"          # active | paused | done | cleared
    turns_used: int = 0
    round: int = 0  # A budget reset revokes queued continuations from the prior round.
    max_turns: int = DEFAULT_MAX_TURNS
    created_at: float = 0.0
    last_turn_at: float = 0.0
    last_verdict: Optional[str] = None        # "done" | "blocked" | "needs_user" | "continue" | "wait" | "skipped"
    last_reason: Optional[str] = None
    paused_reason: Optional[str] = None       # why we auto-paused (budget, etc.)
    # Who paused it: "agent", "user" or "system". With goals.autonomy the agent may resume only
    # its own pause. Never inferred from paused_reason text. Legacy rows load as "".
    paused_by: str = ""
    # Tracked for diagnostics only; judge outages fail open and never pause a goal.
    consecutive_parse_failures: int = 0
    consecutive_transport_failures: int = 0
    # Continuations that ended without a usable final response (gateway re-arm streak).
    consecutive_continuation_failures: int = 0
    # User-added criteria (/goal add). Both the judge and continuation prompts include them.
    subgoals: list[str] = field(default_factory=list)
    # Wait barrier (judge ``wait`` verdict or ``/goal wait``): parks the loop instead of re-poking the
    # agent into busy-work. pid → until exit; session → until that process_registry session's OWN
    # trigger fires (exit OR watch_patterns match — preferred for watchers that signal mid-run);
    # until → wall-clock deadline. While ANY is active evaluate_after_turn returns
    # should_continue=False without burning a turn; cleared lazily when satisfied or by unwait/pause/
    # resume/clear. Defaults empty so old state_meta rows load unchanged.
    waiting_on_pid: Optional[int] = None
    # Whether a PID target was live when this barrier was set. A target that was already
    # finished (or unknown) is stale state, not a fresh event wake when observed by an idle surface.
    waiting_on_pid_live_at_park: Optional[bool] = None
    waiting_on_session: Optional[str] = None
    # Whether a session target was live when this barrier was set. A target that was already
    # finished (or unknown) is stale state, not a fresh event wake when observed by an idle surface.
    waiting_on_session_live_at_park: Optional[bool] = None
    # Verified by the parent, independent of ephemeral process/time barriers.
    pending_peers: list[dict[str, str]] = field(default_factory=list)
    waiting_on_user_message: bool = False
    waiting_until: float = 0.0
    # Live delegation batches when a timed WAIT was set because of them; the barrier lifts as soon
    # as that count drops (a batch returned), not only when the timer runs out.
    waiting_on_delegations: int = 0
    # Requested timed-wait duration, kept stable across judge re-parks so notice dedupe does not
    # depend on the new absolute deadline. Old rows default to zero and remain readable.
    waiting_seconds: int = 0
    waiting_reason: Optional[str] = None
    waiting_since: float = 0.0
    # Failed-turn retries already spent by a shutdown-flushed wake handed to the idle watcher.
    waiting_retry_count: int = 0
    waiting_failed_wake_at: float = 0.0  # Only a failed turn can exhaust a late retry spool.
    # A late retry spool can arrive after the immutable wake has already been admitted.
    spent_retry_wake_at: float = 0.0
    last_wake_control_at: float = 0.0  # Controls that supersede a wake without evaluating a turn.
    # Spool ids already handed to the watcher (capped): fences a spool whose unlink failed.
    handed_off_wakes: list[str] = field(default_factory=list)
    # True for a timed wait an agent or user chose (``goal_set wait``). A typed message does not
    # lift it; the automatic backoff and gap waits leave it False and still yield to input.
    waiting_explicit: bool = False
    contract: GoalContract = field(default_factory=GoalContract)
    # /goal gate add <cmd>: ALL must pass before the judge may declare done.
    gates: list[GoalGate] = field(default_factory=list)
    # Every durable mutation gets a new token, including pause/resume with equal values.
    mutation_id: str = ""
    # Contract edits and completion events are an audit trail. Recorded hard-limit breaches
    # remain binding under autonomy, even after a replacement.
    revisions: list[dict[str, Any]] = field(default_factory=list)
    # Stable identity of the last parked state announced to the user. This is durable so repeated
    # internal wakes and gateway restarts do not replay an unchanged wait notice.
    last_wait_notice_key: Optional[str] = None
    last_continuation_notice_key: Optional[str] = None
    # Deterministic busy-loop backstop. A fingerprint of recorded tool evidence is the progress
    # signal; repeated automatic CONTINUEs with no new evidence and the same reason are parked.
    consecutive_no_progress: int = 0
    # Escalation level for backoff parks within the current no-progress streak. Old rows default 0.
    backoff_level: int = 0
    last_progress_fingerprint: Optional[str] = None
    # Wall-clock timestamp of the last automatic continuation admitted for this goal. This is
    # separate from ``last_turn_at`` because user and external-event turns are allowed to pierce
    # the floor without turning the goal into a sub-minute automatic poller.
    last_automatic_continuation_at: float = 0.0
    # External pause: automatic blocker checks spent (MAX_BLOCKER_CHECKS, then a plain hold), when the
    # next idle verify turn is due, and whether the turn just queued is that verify turn.
    blocker_checks: int = 0
    next_blocker_check_at: float = 0.0
    blocker_verify_pending: bool = False

    # Captured when the blocker is saved, not when its turn or slow judge began.
    blocker_since: float = 0.0
    blocker_seq: int | None = None
    resumed_at: float = 0.0
    # A queued wake belongs to this round even after an in-place change of objective.
    edited_round_key: str = ""
    criteria_initialized: bool = False
    evidence: dict[str, list[str]] = field(default_factory=dict)

    def accepts_reply_at(self, submitted_at: float | None) -> bool:
        """Unsequenced input must have been submitted strictly after this blocker."""
        return bool(self.blocker_since and isinstance(submitted_at, (int, float)) and submitted_at > self.blocker_since)

    def display_subgoals(self) -> list[str]:
        if not self.evidence:
            return list(self.subgoals)
        return [("✓ " if self.evidence.get(text, [""])[0] == "done" else "○ ") + text for text in self.subgoals]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> GoalState:
        data = json.loads(raw)
        raw_subgoals = data.get("subgoals") or []
        wakes = data.get("handed_off_wakes")
        ints = {k: int(data.get(k) or 0) for k in (
            "turns_used", "round", "consecutive_parse_failures", "consecutive_transport_failures",
            "waiting_on_delegations", "waiting_seconds", "consecutive_no_progress", "backoff_level",
            "consecutive_continuation_failures", "waiting_retry_count", "blocker_checks")}
        floats = {k: float(data.get(k) or 0.0) for k in (
            "created_at", "last_turn_at", "waiting_until", "waiting_since",
            "waiting_failed_wake_at", "spent_retry_wake_at", "last_wake_control_at",
            "last_automatic_continuation_at", "next_blocker_check_at")}
        return cls(
            goal=data.get("goal", ""),
            mutation_id=str(data.get("mutation_id") or ""),
            handed_off_wakes=[w for w in wakes if isinstance(w, str)] if isinstance(wakes, list) else [],
            status=data.get("status", "active"),
            max_turns=normalize_goal_max_turns(data.get("max_turns", DEFAULT_MAX_TURNS)),
            last_verdict=data.get("last_verdict"),
            last_reason=data.get("last_reason"),
            paused_reason=data.get("paused_reason"),
            paused_by=str(data.get("paused_by") or ""),
            resumed_at=float(data.get("resumed_at") or 0),
            edited_round_key=str(data.get("edited_round_key") or ""),
            blocker_since=float(data.get("blocker_since") or 0),
            blocker_seq=data.get("blocker_seq"),
            criteria_initialized=bool(data.get("criteria_initialized")),
            evidence=data.get("evidence") or {},
            subgoals=contract_items("subgoals", raw_subgoals),
            waiting_on_pid=(int(data["waiting_on_pid"]) if data.get("waiting_on_pid") else None),
            waiting_on_pid_live_at_park=(
                bool(data["waiting_on_pid_live_at_park"])
                if data.get("waiting_on_pid_live_at_park") is not None else None
            ),
            waiting_on_session=(str(data["waiting_on_session"]) if data.get("waiting_on_session") else None),
            waiting_on_session_live_at_park=(
                bool(data["waiting_on_session_live_at_park"])
                if data.get("waiting_on_session_live_at_park") is not None else None
            ),
            pending_peers=parse_pending_peers(data.get("pending_peers", [])),
            waiting_on_user_message=bool(data.get("waiting_on_user_message")),
            waiting_explicit=bool(data.get("waiting_explicit")),
            waiting_reason=data.get("waiting_reason"),
            blocker_verify_pending=bool(data.get("blocker_verify_pending")),
            contract=GoalContract.from_dict(data.get("contract")),
            gates=[
                GoalGate.from_dict(g) for g in (data.get("gates") or [])
                if isinstance(g, dict) and str(g.get("command") or "").strip()
            ],
            revisions=[r for r in (data.get("revisions") or []) if isinstance(r, dict)]
            if isinstance(data.get("revisions"), list) else [],
            last_wait_notice_key=(str(data["last_wait_notice_key"]) if data.get("last_wait_notice_key") else None),
            last_continuation_notice_key=(str(data["last_continuation_notice_key"])
                                         if data.get("last_continuation_notice_key") else None),
            last_progress_fingerprint=(str(data["last_progress_fingerprint"])
                                       if data.get("last_progress_fingerprint") else None),
            **ints, **floats,
        )

    def has_contract(self) -> bool:
        return self.contract is not None and not self.contract.is_empty()

    def render_subgoals_block(self) -> str:
        """Numbered ``- N. text`` block; empty when there are no subgoals."""
        return "\n".join(
            f"- {i}. {text}" for i, text in enumerate(contract_items("subgoals", self.display_subgoals()), start=1)
        )

    def _replacement_boundary(self) -> int:
        """Index of the latest user-authorized replacement revision, else -1."""
        return max(
            (i for i, revision in enumerate(self.revisions)
             if (revision.get("kind") == "set" and revision.get("authority") == "autonomy")
             or (revision.get("kind") == "replace" and revision.get("actor") == "user"
                 and revision.get("authority") in {"quote", "button", "session", "explicit_command"})),
            default=-1,
        )

    def resume_override_reasons(self) -> list[str]:
        """The block reasons a user-command resume waived since the latest replacement.

        Only the exact structured ``user_command`` field grants the waiver. Agent prose,
        revision reasons, and rendered prompt text cannot imitate it.
        """
        boundary = self._replacement_boundary()
        return [str(revision.get("reason") or "") for revision in self.revisions[boundary + 1:]
                if revision.get("user_command") == "/goal resume"]

    def has_resume_override(self) -> bool:
        """Whether this goal has a user-command resume waiver."""
        return bool(self.resume_override_reasons())

    def clear_wait(self, *, preserve_notice_key: bool = False) -> None:
        self.waiting_on_pid = None
        self.waiting_on_pid_live_at_park = None
        self.waiting_on_session = None
        self.waiting_on_session_live_at_park = None
        self.waiting_on_user_message = False
        self.waiting_until = 0.0
        self.waiting_on_delegations = 0
        self.waiting_seconds = 0
        self.waiting_reason = None
        self.waiting_since = 0.0
        self.waiting_retry_count = 0
        self.waiting_failed_wake_at = 0.0
        self.waiting_explicit = False
        if not preserve_notice_key:
            self.last_wait_notice_key = None
            self.last_continuation_notice_key = None
