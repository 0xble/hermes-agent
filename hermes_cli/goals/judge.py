"""Goal judge prompts, evidence collection, verdict parsing and auxiliary model calls."""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any, Optional

from hermes_cli.goal_evidence import _called_tool_names, _render_evidence_block, _truncate
from hermes_cli.goals.state import GoalContract, _render_extra_criteria, contract_items
from hermes_cli.goals_evaluation import render_background_block
from hermes_cli.heartbeat import is_intentional_silence_response

logger = logging.getLogger(__name__)


DEFAULT_JUDGE_TIMEOUT = 30.0
# Judge output budget. Reasoning models burn hidden-reasoning tokens before the visible one-line
# JSON verdict; 4096 covers every model live-tested.
DEFAULT_JUDGE_MAX_TOKENS = 4096
# Cap how much of the last response we send to the judge.
_JUDGE_RESPONSE_SNIPPET_CHARS = 4000
# A closeout usually ends with its evidence, so the judge also sees the response's tail.
_JUDGE_RESPONSE_TAIL_CHARS = 3000
# Judge failures fail open; no failure counter pauses a goal.
_EVIDENCE_MAX_ENTRIES = 8
_EVIDENCE_SCAN_ROWS = 120
_EVIDENCE_OUTPUT_CHARS = 800
_EVIDENCE_CALL_CHARS = 240
# Goal/memory bookkeeping cannot independently prove an outcome. Capability
# discovery, installation and readback can be the outcome itself, so keep their
# recorded results in both the recent ledger and the cited-evidence lookup.
_EVIDENCE_EXCLUDED_TOOLS = frozenset({
    "memory", "session_search", "todo", "todo_list", "clarify", "goal_set",
})
_EVIDENCE_EXCLUDED_TOOL_PREFIXES = ("hindsight_",)
# Passed to the SessionDB finders so exclusions apply before their row limits.
_EVIDENCE_EXCLUSION_KW = {"exclude_tools": tuple(sorted(_EVIDENCE_EXCLUDED_TOOLS)),
                          "exclude_prefixes": _EVIDENCE_EXCLUDED_TOOL_PREFIXES}

# Cited evidence: quoted identifiers are located in tool results since the goal started.
# Truncated ids can match by a sufficiently long prefix; commit URLs can match by hash.
_CITATION_MAX_NEEDLES = 24
_CITATION_MIN_CHARS = 6
_CITATION_MAX_CHARS = 200
_CITATION_CONTEXT_CHARS = 280
_CITATION_MAX_UNRESOLVED_SHOWN = 10
_CITATION_ROWS_PER_NEEDLE = 2
_CITATION_MAX_EXCERPTS = 32
_CITATION_BACKTICK_RE = re.compile(r"`([^`\n]{6,200})`")
_CITATION_QUOTED_RE = re.compile(r"[\"\u201c]([^\"\u201c\u201d`\n]{8,200})[\"\u201d]")
_CITATION_URL_RE = re.compile(r"https?://[^\s)\]>`\"']+")
_CITATION_COUNT_RE = re.compile(r"\b\d+ (?:tests? )?pass(?:ed|es)?\b")
_CITATION_TOKEN_RE = re.compile(r"\b(?:[0-9a-f]{7,64}|\d{8,}|[A-Za-z]+_[A-Za-z0-9]{8,}|[0-9]{8}T[0-9]{6}Z-[0-9a-f]+)\b")


JUDGE_SYSTEM_PROMPT = (
    "You are a strict judge evaluating whether an autonomous agent has "
    "achieved a user's stated goal. You receive the goal text, the agent's "
    "most recent response, and — when present — tool results the runtime "
    "recorded while the goal was active and a list of background processes "
    "the agent has running. Recorded tool results come from the tool layer, "
    "not the agent's prose, so they count as concrete evidence even when the "
    "response only summarizes them. Decide one of five verdicts.\n\n"
    "DONE — the goal is fully satisfied:\n"
    "- The response explicitly confirms the goal was completed, OR\n"
    "- The response clearly shows the final deliverable was produced.\n"
    "On a silent autonomous recheck, the runtime may supply the agent's last visible "
    "report from this goal's lifetime. Decide whether that report claims completion "
    "and whether its citations and recorded evidence prove it; the runtime has not "
    "classified it as a completion claim. A newer report replaces every older one, "
    "including when it reports failed verification or unfinished work. Silence "
    "without a visible report adds no completion assertion.\n"
    "DONE requires the deliverable to actually exist. If the response only "
    "explains why the goal cannot be reached, the verdict is BLOCKED or "
    "NEEDS_USER, not DONE.\n\n"
    "BLOCKED — the goal cannot be satisfied as stated:\n"
    "- The response explains the goal is genuinely unachievable (impossible, "
    "out of scope, no valid path to the deliverable), or refuses to "
    "fabricate a deliverable that cannot exist, OR\n"
    "- A constraint was breached, or an irreversible action the goal forbids "
    "has already happened, so the user must decide what happens next. A breach is "
    "an action the agent itself took: name that recorded tool call in ``breach_tool``. "
    "A draft shown for approval, text inside a copy block, an offer or plan, and a "
    "send the user says they made themselves are NOT breaches and take no "
    "``breach_tool``.\n"
    "If progress only needs user input (an answer, approval or decision), that is "
    "NOT BLOCKED: return WAIT with ``wait_on_user_message`` instead. Before "
    "choosing BLOCKED, prefer CONTINUE if the agent can investigate, adapt its "
    "method, or do independent authorized work. Return BLOCKED with the precise "
    "breach or reason in the reason; BLOCKED pauses the goal.\n"
    "NEEDS_USER — use when the user must perform an action (such as signing in) "
    "whose completion the agent can verify later. Describe that blocker in the reason.\n"
    "When the block is an error the agent hit (an HTTP status, an API, "
    "sign-in or token failure), quote the error text verbatim in the reason "
    "and attribute it only to a provider, service or credential the response "
    "itself names. Never infer one the response does not name — an unnamed "
    "401 belongs to the model provider the agent was calling, not to some "
    "other service's token.\n\n"
    "WAIT — the goal is NOT done, but the next step is to wait for async "
    "work to finish rather than act again. Choose this ONLY when the agent's "
    "progress is genuinely gated on something running on its own:\n"
    "- A background process listed below is still running AND the response "
    "shows the agent is waiting on its result (e.g. a CI poller, build, "
    "test run, deploy). If the process has a session id, return it in "
    "``wait_on_session`` — that releases when the process exits OR its "
    "watch_patterns trigger fires (use this for a long-lived watcher that "
    "signals mid-run and may never exit). Otherwise return its pid in "
    "``wait_on_pid`` (releases on exit only).\n"
    "- The agent says it is rate-limited / backing off / must wait a fixed "
    "period — return seconds in ``wait_for_seconds``.\n"
    "- The agent has delegated subagents still running (stated below as "
    "active delegations) and the response says it is waiting on them with "
    "nothing else dispatchable — return ``wait_for_seconds``. Their results "
    "wake the agent on their own; re-poking it now only produces a status recap.\n"
    "- Progress is gated on work outside this session that is running or scheduled "
    "on its own — for example an external service, cron/watchdog, a stated next "
    "check time, or an elapsed-time hold — and the response says there is no "
    "actionable step now. Return ``wait_until`` as an ISO-8601 timestamp for a "
    "known deadline, or ``wait_for_seconds`` for a relative delay. There is no "
    "short ceiling on either form.\n"
    "- If the next step specifically needs a real user decision, return "
    '``{"verdict":"wait", "wait_on_user_message":true, ...}``; do not call this '
    "a permanent block.\n"
    "Picking WAIT parks the loop without burning a turn; it resumes "
    "automatically when the pid exits or the time elapses. Do NOT pick WAIT "
    "just because work remains — only when re-poking now would be pure "
    "busy-work because the agent can't progress until the async thing "
    "finishes.\n\n"
    "CONTINUE — not done, and there is a concrete next step the agent can "
    "take right now. This is the default when in doubt.\n\n"
    "Judge the end state, not the route. The agent may change its method, "
    "order, tools or plan as it learns; hold it to the outcome.\n\n"
    "Reply ONLY with a single JSON object on one line. Shapes:\n"
    '{"verdict": "done", "reason": "<one sentence>"}\n'
    '{"verdict": "blocked", "reason": "<one sentence>", "breach_tool": "<tool name of the recorded '
    'call that performed a forbidden action; omit when the agent took no such action>"}\n'
    '{"verdict": "needs_user", "reason": "<one sentence: what the user must do>"}\n'
    '{"verdict": "continue", "reason": "<one sentence>"}\n'
    '{"verdict": "wait", "wait_on_session": "<id>", "reason": "<one sentence>"}\n'
    '{"verdict": "wait", "wait_on_pid": <int>, "reason": "<one sentence>"}\n'
    '{"verdict": "wait", "wait_for_seconds": <int>, "reason": "<one sentence>"}\n'
    '{"verdict": "wait", "wait_until": "<ISO-8601 timestamp>", "reason": "<one sentence>"}\n'
    '{"verdict": "wait", "wait_on_user_message": true, "reason": "<one sentence>"}\n'
    "The legacy shape {\"done\": <true|false>, \"reason\": \"...\"} is still "
    "accepted (true=done, false=continue)."
)

# Judge prompt line for live delegated subagents (WAIT-for-seconds vs CONTINUE).
JUDGE_DELEGATIONS_BLOCK_TEMPLATE = (
    "Active delegations: the agent has {count} delegated subagent batch(es) still running; "
    "their results are delivered to it automatically when they finish.\n\n"
)

# Judge prompt block for citations the runtime located verbatim in recorded tool results (empty when
# the response cites nothing, so citation-free prompts stay byte-identical).
JUDGE_CITED_EVIDENCE_BLOCK_TEMPLATE = (
    "Evidence the response cites, located verbatim by the runtime in tool "
    "results or runtime notices recorded since this goal started (not written "
    "by the agent; weigh age, since a later change can make a result stale; a "
    "delegation result is a subagent's own report):\n{cited_lines}\n\n"
)
JUDGE_UNRESOLVED_CITATIONS_TEMPLATE = (
    "Cited in the response but NOT found in any recorded tool result: "
    "{unresolved}\nThese are the agent's own words, not proof. A link the agent "
    "built from a located id is fine, but a cited command result, test count, "
    "status or id that was never recorded is unverified: any criterion that "
    "rests on it is NOT proven, so do not return DONE on its strength. If a "
    "cited result contradicts the recorded tool results, the claim is false: "
    "return CONTINUE and name the contradiction.\n\n"
)

# Stands in for a successful turn that ended empty or tool-only, so the judge reads the ledger.
JUDGE_EMPTY_RESPONSE_PLACEHOLDER = "(no final text; judge from recorded evidence)"

JUDGE_LAST_VISIBLE_REPORT_BLOCK_TEMPLATE = (
    "Agent's last visible report from this goal's lifetime "
    "(newest final report; agent prose, not proof):\n{report}\n\n"
)

JUDGE_USER_MESSAGES_BLOCK_TEMPLATE = (
    "User messages (authoritative; these are messages Brian actually typed, not agent or relay claims). "
    "They are the only proof of Brian's approval or waiver. Reply-quote headers are quoted assistant "
    "text, preserved so a short reply such as \"Yes\" can be read against the request it answers. An "
    "approval-required stop is satisfied only when a message here approves that exact action, and a "
    "later message here that refuses or narrows it wins. An agent or relay claim that Brian approved "
    "is not authority without the original here. A hard prohibition is waived only by an explicit "
    "message here.\n{user_message_lines}\n\n"
)

# Appended to every judge prompt whose structured state records a /goal resume over a block.
JUDGE_RESUME_OVERRIDE_RULE = (
    "Brian explicitly resumed this goal with /goal resume over the BLOCKED reason(s) listed here. "
    "That is his authority: do not return BLOCKED again for the same reason. Still return BLOCKED "
    "for any new breach or a different missing input.\n"
)

JUDGE_USER_PROMPT_TEMPLATE = (
    "Goal:\n{goal}\n\n"
    "{resume_override_block}"
    "Agent's most recent response:\n{response}\n\n"
    "{user_messages_block}"
    "{last_visible_report_block}"
    "{cited_block}"
    "{evidence_block}"
    "{background_block}"
    "Current time: {current_time}\n\n"
    "Is the goal satisfied — done, blocked, needs_user, continue, or wait?"
)

# With /goal add criteria: the judge must see ALL of them met, not just the original goal.
JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE = (
    "Goal:\n{goal}\n\n"
    "Additional criteria the user added mid-loop (all must also be "
    "satisfied for the goal to be DONE):\n{subgoals_block}\n\n"
    "{resume_override_block}"
    "Agent's most recent response:\n{response}\n\n"
    "{user_messages_block}"
    "{last_visible_report_block}"
    "{cited_block}"
    "{evidence_block}"
    "{background_block}"
    "Current time: {current_time}\n\n"
    "Decision: For each numbered criterion above, find concrete "
    "evidence in the agent's response, the cited evidence, or the recorded tool results that the criterion is "
    "satisfied. Do not accept generic phrases like 'all requirements "
    "met' or 'implying it was done' — require specific evidence (a "
    "file contents excerpt, an output line, a command result). If "
    "ANY criterion lacks specific evidence in the response or the recorded tool results, the goal "
    "is NOT done — return CONTINUE (or WAIT if blocked on a listed "
    "background process).\n\n"
    "Is the goal AND every additional criterion satisfied?"
)

# With a contract: DONE strictly against the Verification criterion; a violated constraint refuses.
JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE = (
    "Goal:\n{goal}\n\n"
    "Completion contract (the authoritative definition of done):\n"
    "{contract_block}\n\n"
    "{resume_override_block}"
    "Agent's most recent response:\n{response}\n\n"
    "{user_messages_block}"
    "{last_visible_report_block}"
    "{cited_block}"
    "{evidence_block}"
    "{background_block}"
    "Current time: {current_time}\n\n"
    "Decision rules:\n"
    "- The goal is DONE only when the Verification criterion is satisfied AND "
    "the response, the cited evidence or the recorded tool results show concrete evidence of it "
    "(a command result, file contents excerpt, test/benchmark output) — not a "
    "claim like 'done' or 'all tests pass' with no supporting evidence.\n"
    "- Verification items no command can prove (a human review, a report to "
    "the user) are satisfied by the response stating them, unless the "
    "evidence contradicts it.\n"
    "- When the goal's boundaries or constraints forbid demonstrating a case live, recorded "
    "test evidence for that case satisfies the criterion if the tool output names the tests and "
    "includes a pass count.\n"
    "- Judge the end state, not the route: a different method, order or tool "
    "than the agent first planned is fine when the outcome holds.\n"
    "- A Constraint describing a state that must hold (e.g. no secret left "
    "published) blocks DONE only while it is currently violated; a breach that "
    "was remedied and verified no longer blocks. A breached prohibition on an "
    "irreversible action (e.g. a message sent to the wrong recipient) cannot be "
    "undone: return BLOCKED naming it so the user decides.\n"
    "- If the response shows the agent is waiting on a listed background "
    "process to satisfy the Verification criterion (e.g. CI is the "
    "verification and it's still running), return WAIT on that process "
    "instead of re-poking — re-poking now would be pure busy-work.\n"
    "- If the response explains the work is genuinely unachievable, or the agent "
    "itself breached a constraint (not a draft shown for approval or an action "
    "the user reports taking), return BLOCKED with the reason describing it. "
    "If it hits the stated Stop condition and only needs user input, return "
    "WAIT with ``wait_on_user_message`` naming the decision.\n"
    "- For a user-only action that must be verified before work can resume, return NEEDS_USER.\n"
    "- Otherwise the goal is NOT done — CONTINUE.\n\n"
    "Is the goal satisfied per its completion contract — done, blocked, needs_user, continue, or wait?"
)

# /goal draft: turn a plain objective into a reviewable contract (after Codex's "draft the goal").
DRAFT_CONTRACT_SYSTEM_PROMPT = (
    "You turn a user's plain-language objective into a structured completion "
    "contract for an autonomous coding agent. The contract has five fields:\n"
    "- outcome: the single end state that must be true when done\n"
    "- verification: the specific test / command / artifact that PROVES the "
    "outcome (must be concrete and checkable)\n"
    "- constraints: what must NOT change or regress\n"
    "- boundaries: which files, dirs, tools, or systems are in scope\n"
    "- stop_when: the condition under which the agent should stop and ask "
    "for human input instead of pushing on\n\n"
    "Infer sensible, specific values from the objective and any project "
    "context implied by it. Prefer concrete verification (a named test "
    "command, a build, a benchmark) over vague phrases. Keep each field to "
    "one or two sentences. If a field genuinely cannot be inferred, use an "
    "empty string for it.\n\n"
    "Reply ONLY with a single JSON object on one line:\n"
    '{"outcome": "...", "verification": "...", "constraints": "...", '
    '"boundaries": "...", "stop_when": "..."}'
)


_JSON_OBJECT_RE = re.compile(r"\{.*?\}", re.DOTALL)


def _goal_judge_setting(key: str, default, cast):
    """Resolve ``auxiliary.goal_judge.<key>``; non-positive/garbage falls back to ``default``
    rather than crashing the loop. ``load_config()`` is cached on (mtime, size) so this is cheap."""
    try:
        from hermes_cli.config import load_config

        value = cast((load_config().get("auxiliary") or {}).get("goal_judge", {}).get(key, default))
        if value > 0:
            return value
    except Exception:
        pass
    return default


def _goal_judge_max_tokens() -> int:
    return _goal_judge_setting("max_tokens", DEFAULT_JUDGE_MAX_TOKENS, int)


def _goal_judge_timeout() -> float:
    return _goal_judge_setting("timeout", DEFAULT_JUDGE_TIMEOUT, float)


def _extract_json_object(raw: str) -> Optional[dict[str, Any]]:
    """Best-effort: strip code fences, parse the blob, else pull the first ``{...}`` out."""
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        nl = text.find("\n")   # peel off leading json/JSON tag
        if nl != -1:
            text = text[nl + 1:]
    try:
        data = json.loads(text)
    except Exception:
        match = _JSON_OBJECT_RE.search(text)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except Exception:
            return None
    return data if isinstance(data, dict) else None


def _truthy(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1"}
    return value is True


# BLOCKED reasons that are a real stop rather than a wait for the user's answer.
_BLOCKED_PAUSE_RE = re.compile(
    r"\b(?:breach\w*|violat\w*|irreversibl\w*|impossible|"
    r"unachievable|must never|should not have|cannot be (?:achieved|done|completed|satisfied|undone)|"
    r"no longer (?:exists|possible)|already (?:sent|deleted|merged|published|posted|paid|pushed|removed)|"
    r"nothing (?:left|more) to try|no remaining (?:options|approaches))\b"
    # A completed action next to a prohibition is a breach; the prohibition alone is not.
    r"|\b(?:merged|sent|deleted|published|posted|paid|pushed|removed|dropped|wiped)\b[^.;]{0,80}"
    r"\b(?:forbid\w*|prohibit\w*|constraints?|must not)\b",
    re.IGNORECASE,
)
# BLOCKED reasons that only need the user's answer, approval or decision.
_BLOCKED_ON_USER_RE = re.compile(
    r"\b(?:brian|user|you|owner|operator)\b|\b(?:approv\w*|permission|sign-?off|decision|decide|"
    r"confirm\w*|answer|input|credentials?|login|consent)\b",
    re.IGNORECASE,
)

def _parse_wait_until(raw: str) -> Optional[float]:
    """Epoch for an ISO-8601 ``wait_until``. A timestamp without an offset is the host's local
    wall-clock time (the judge prompt shows local time), not UTC."""
    try:
        when = datetime.fromisoformat(raw.strip())
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.astimezone()  # interpret naive as local time
    return when.timestamp()


def _parse_judge_response(raw: str) -> tuple[str, str, bool, Optional[dict[str, Any]]]:
    """Parse the judge's reply, fail-open. Returns ``(verdict, reason, parse_failed, wait_directive)``.

    ``wait_directive`` is ``{"session_id"}`` / ``{"pid"}`` / ``{"seconds"}`` / ``{"until"}``
    / ``{"user_message": True}`` for a wait verdict; a wait with no target is downgraded to
    ``continue``.
    the legacy ``{"done": <bool>}`` shape.
    """
    if not raw:
        return "continue", "judge returned empty response", True, None
    data = _extract_json_object(raw)
    if data is None:
        return "continue", f"judge reply was not JSON: {_truncate(raw, 200)!r}", True, None

    reason = str(data.get("reason") or "").strip() or "no reason provided"
    verdict_raw = data.get("verdict")
    if isinstance(verdict_raw, str):
        verdict = verdict_raw.strip().lower().replace("-", "_").replace(" ", "_")
    else:
        done_val = data.get("done")
        done = done_val.strip().lower() in {"true", "yes", "1", "done"} if isinstance(done_val, str) else bool(done_val)
        verdict = "done" if done else "continue"
    if verdict not in {"done", "blocked", "needs_user", "continue", "wait"}:
        verdict = "continue"
    if verdict == "blocked":
        named = data.get("breach_tool")
        return verdict, reason, False, {"breach_tool": named.strip()} if isinstance(named, str) and named.strip() else None
    if verdict != "wait":
        return verdict, reason, False, None

    def _first_int(*keys: str) -> Optional[int]:
        for k in keys:
            try:
                iv = int(data[k]) if data.get(k) is not None else 0
            except (TypeError, ValueError):
                continue
            if iv > 0:
                return iv
        return None

    # Prefer session (releases on the process's own trigger), then pid (exit only), then seconds.
    sess = data.get("wait_on_session") or data.get("session_id") or data.get("wait_session")
    if isinstance(sess, str) and sess.strip():
        return "wait", reason, False, {"session_id": sess.strip()}
    pid = _first_int("wait_on_pid", "pid", "wait_pid")
    if pid is not None:
        return "wait", reason, False, {"pid": pid}
    until = data.get("wait_until")
    if isinstance(until, (int, float)) and float(until) > time.time():
        return "wait", reason, False, {"until": float(until)}
    if isinstance(until, str) and until.strip():
        epoch = _parse_wait_until(until)
        if epoch is not None and epoch > time.time():
            return "wait", reason, False, {"until": epoch}
    seconds = _first_int("wait_for_seconds", "seconds", "wait_seconds")
    if seconds is not None:
        return "wait", reason, False, {"seconds": seconds}
    if verdict == "wait" and _truthy(data.get("wait_on_user_message")):
        return "wait", reason, False, {"user_message": True}
    return "continue", f"{reason} (wait verdict had no target — continuing)", False, None


def _evidence_tool_excluded(name: str) -> bool:
    return name in _EVIDENCE_EXCLUDED_TOOLS or name.startswith(_EVIDENCE_EXCLUDED_TOOL_PREFIXES)


def _one_line(text: Any, limit: int) -> str:
    return _truncate(" ".join(str(text or "").split()), limit)


def _tail(text: str, limit: int) -> str:
    """Last ``limit`` chars: command verdicts (exit codes, pass/fail summaries) sit at the end."""
    return text if len(text) <= limit else "[…] " + text[-limit:]


class _EvidenceRows(list):
    """Evidence entries plus whether the bounded SessionDB scan omitted rows."""

    def __init__(self, entries: list[dict[str, Any]], *, truncated: bool = False):
        super().__init__(entries)
        self.truncated = truncated


def collect_goal_evidence(session_id: Optional[str], since: float = 0.0, *,
                          max_entries: Optional[int] = _EVIDENCE_MAX_ENTRIES) -> list[dict[str, Any]]:
    """Recent tool results from ``session_id`` recorded at or after ``since`` (oldest first).

    Each entry is ``{"tool", "call", "output", "timestamp"}``: the tool name, its arguments (from the
    matching assistant tool call), and a secret-redacted tail of the recorded output. Fail-safe: any
    error yields ``[]`` so the judge falls back to the response alone.
    """
    from hermes_cli.goals.manager import _get_session_db

    if not session_id:
        return []
    db = _get_session_db()
    if db is None:
        return []
    try:
        from persistence.conversation.messages import TranscriptRead
        rows = [row.as_wire_row() for row in db.messages.read_transcript(
            session_id, TranscriptRead(limit=_EVIDENCE_SCAN_ROWS + 1, latest=True))]
    except Exception as exc:
        logger.debug("goal evidence: message read failed: %s", exc)
        return []
    scan_truncated = len(rows) > _EVIDENCE_SCAN_ROWS
    if scan_truncated:
        rows = rows[-_EVIDENCE_SCAN_ROWS:]
    calls: dict[str, tuple[str, str]] = {}
    for row in rows:
        for call in (row.get("tool_calls") or []) if row.get("role") == "assistant" else []:
            try:
                fn = call.get("function") or {}
                calls[str(call.get("id") or "")] = (str(fn.get("name") or ""), str(fn.get("arguments") or ""))
            except Exception:
                continue
    try:
        from agent.redact import redact_sensitive_text
    except Exception:  # pragma: no cover - redaction module is part of the runtime
        redact_sensitive_text = None
    entries: list[dict[str, Any]] = []
    for row in rows:
        if row.get("role") != "tool" or float(row.get("timestamp") or 0.0) < since:
            continue
        name, args = calls.get(str(row.get("tool_call_id") or ""), (str(row.get("tool_name") or ""), ""))
        name = name or str(row.get("tool_name") or "") or "tool"
        if _evidence_tool_excluded(name):
            continue
        content = row.get("content")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False, default=str)
        call_text, output = _one_line(args, _EVIDENCE_CALL_CHARS), _tail(content.strip(), _EVIDENCE_OUTPUT_CHARS)
        if redact_sensitive_text is not None:
            call_text = redact_sensitive_text(call_text, force=True)
            output = redact_sensitive_text(output, force=True)
        entries.append({"tool": name, "call": call_text, "output": output,
                        "timestamp": float(row.get("timestamp") or 0.0),
                        "called": _called_tool_names(name, args)})
    selected = entries if max_entries is None else entries[-max_entries:]
    return _EvidenceRows(selected, truncated=scan_truncated)


def _evidence_for_turn(evidence: Optional[list[dict[str, Any]]], previous_turn_at: float) -> list[dict[str, Any]]:
    """Keep only evidence recorded since the previous completed turn."""
    rows = []
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        try:
            timestamp = float(item.get("timestamp") or 0.0)
        except (TypeError, ValueError):
            timestamp = 0.0
        if previous_turn_at <= 0.0 or timestamp > previous_turn_at:
            rows.append(item)
    return rows


def _judge_response_window(text: str) -> str:
    """Head plus tail of a long response: the summary leads and the evidence section usually closes."""
    text = text or ""
    head, tail = _JUDGE_RESPONSE_SNIPPET_CHARS, _JUDGE_RESPONSE_TAIL_CHARS
    if len(text) <= head + tail:
        return text
    omitted = len(text) - head - tail
    return f"{text[:head]}\n… [{omitted} chars omitted] …\n{text[-tail:]}"


def extract_citations(text: str) -> list[str]:
    """Exact identifiers a response cites: backtick spans, quoted strings, URLs, SHAs and long ids.

    Ordered by first appearance, deduplicated, bounded; the closing evidence section is scanned
    first so a long response's proof survives the cap."""
    text = text or ""
    hits: list[tuple[int, str]] = []
    for regex, group in ((_CITATION_BACKTICK_RE, 1), (_CITATION_QUOTED_RE, 1),
                         (_CITATION_URL_RE, 0), (_CITATION_TOKEN_RE, 0), (_CITATION_COUNT_RE, 0)):
        hits += [(m.start(group), m.group(group)) for m in regex.finditer(text)]
    found: list[str] = []
    # Latest first: a closeout's Evidence section sits at the end, so it survives the cap.
    for _pos, value in sorted(hits, key=lambda h: -h[0]):
        value = value.strip()
        # Keep a deliberate ASCII ellipsis inside a quoted identifier; strip sentence punctuation.
        if not value.endswith("..."):
            value = value.strip(".,;:")
        # Bare words ("independent") match anything; require a digit, a symbol or a phrase.
        specific = any(ch.isdigit() or ch in "=:/._-#@ " for ch in value)
        if specific and _CITATION_MIN_CHARS <= len(value) <= _CITATION_MAX_CHARS and value not in found:
            found.append(value)
    return found[:_CITATION_MAX_NEEDLES]


def _citation_variants(needle: str) -> list[str]:
    """Lookups for an exact citation, a key/value citation, or a safe shortened shape.

    An ellipsis needs an eight-character prefix; commit URLs can fall back to their
    7–40 digit hex hash. The returned variant must occur in recorded evidence."""
    variants = [needle]
    if '"' in needle:
        # Tool results are stored as JSON, so quotes inside nested output are escaped.
        variants.append(needle.replace('"', '\\"'))
    for sep in ("=", ": "):
        if sep in needle:
            value = needle.split(sep, 1)[1].strip().strip("'\"")
            if len(value) >= _CITATION_MIN_CHARS and value not in variants:
                variants.append(value)
    if needle.endswith(("…", "...")):
        prefix = needle[:-1] if needle.endswith("…") else needle[:-3]
        # A shorter prefix is too ambiguous to establish evidence, even if the literal ellipsis
        # happens to appear in a result.
        return [prefix] if len(prefix) >= 8 else []
    commit = re.search(r"/commit/([0-9a-fA-F]{7,40})$", needle)
    if needle.startswith(("https://", "http://")) and commit:
        variants.append(commit.group(1))
    return variants


# Runtime-written user-role notices that carry results: a subagent's report or a process exit.
_RUNTIME_NOTICE_LABELS = (
    ("[ASYNC DELEGATION", "delegation result (subagent's report)"),
    ("[IMPORTANT: Background process", "background process notice"),
)


# display_kind values only the runtime writes on the user-role rows it injects. "hidden" is not
# among them: clients may submit hidden prompts, so a hidden row counts only with the runtime's
# delegation-delivery identity (see _runtime_notice_label).
_RUNTIME_NOTICE_KINDS = frozenset({"internal_notification", "async_delegation_complete", "process_complete"})
# display_kind values of user-role rows the person typed: none, or a mid-turn /steer message.
_USER_TYPED_KINDS = frozenset({"", "steer"})


def _runtime_notice_label(row: dict[str, Any]) -> str:
    """Label for a runtime-delivered notice row, or "" when its provenance is not runtime-owned.

    The persisted ``display_kind`` authenticates the row; the text prefix only picks the label.
    A user message that merely starts with the same words is typed input, never evidence."""
    kind = str(row.get("display_kind") or "")
    meta = row.get("display_metadata") if isinstance(row.get("display_metadata"), dict) else {}
    # A suppressed delegation delivery is stored hidden with its delegation_id; a client-submitted
    # hidden prompt can carry only a title preview.
    runtime_hidden = kind == "hidden" and bool(meta.get("delegation_id"))
    if kind not in _RUNTIME_NOTICE_KINDS and not runtime_hidden:
        return ""
    content = row.get("content")
    text = content.lstrip() if isinstance(content, str) else ""
    return next((label for prefix, label in _RUNTIME_NOTICE_LABELS if text.startswith(prefix)), "")


def last_visible_report(session_id: Optional[str], since: float = 0.0) -> str:
    """Newest visible final report from this goal's lifetime, including archived rows.

    Return prose verbatim for the judge to interpret, not a runtime-classified claim.
    Hidden rows, compression summaries and tool-call commentary are not visible reports.
    """
    from hermes_cli.goals.manager import _get_session_db

    db = _get_session_db()
    if not session_id or since <= 0 or db is None:
        return ""
    try:
        from persistence.core.identity import MessageId
        for row in (r.as_dict() for r in db.messages.messages_by_role(session_id, "assistant", since=since, limit=500)):
            content = row.get("content")
            if not isinstance(content, str) or not content.strip() or row.get("compressed_summary") or row.get("display_kind") == "hidden":
                continue
            if is_intentional_silence_response(content):
                continue
            # The role audit includes assistant tool-call rows. Only final prose
            # is a visible report; consult the original row, not a display summary.
            original = db.messages.read_around(session_id, MessageId(row["id"]), window=0).window
            if original and not original[0].tool_calls:
                return content
    except Exception as exc:
        logger.debug("goal last visible report: message read failed: %s", exc)
    return ""


def _notice_matches(finder, session_id: str, needle: str, variants: list[str], since: float):
    # Runtime-delivered results arrive as user-role notices, never agent prose.
    try:
        for variant in variants:
            # A composed commit URL is only corroborated by a hash in a tool result.
            if variant != needle and needle.startswith(("https://", "http://")) and \
                    re.search(r"/commit/[0-9a-fA-F]{7,40}$", needle):
                continue
            notices = [r for r in finder(session_id, variant, role="user", since=since, limit=4)
                       if _runtime_notice_label(r)]
            if notices:
                return [(dict(r, tool_name=_runtime_notice_label(r)), variant, False)
                       for r in notices]
    except Exception as exc:
        logger.debug("goal evidence: notice lookup failed: %s", exc, exc_info=True)
    return []


def resolve_cited_evidence(session_id: Optional[str], response: str, since: float = 0.0) -> dict[str, Any]:
    """Locate each identifier the response cites in tool results recorded since ``since``.

    Returns ``{"cited": [{needle, tool, excerpt, timestamp, message_id}], "unresolved": [...],
    "evidence_ids": [message ids]}``. Only tool-layer rows count, so the agent cannot cite its own prose into
    evidence. Excerpts are secret-redacted and bounded. Fail-safe: any error yields no citations."""
    from hermes_cli.goals.manager import _get_session_db

    empty: dict[str, Any] = {"cited": [], "unresolved": [], "evidence_ids": []}
    needles = extract_citations(response)
    if not session_id or not needles:
        return empty
    db = _get_session_db()
    if db is None:
        return empty

    def finder(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [match.as_dict() for match in db.messages.find_messages_containing(*args, **kwargs)]

    def call_finder(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [match.as_dict() for match in db.messages.find_tool_results_for_call(*args, **kwargs)]
    try:
        from agent.redact import redact_sensitive_text
    except Exception:  # pragma: no cover - redaction module is part of the runtime
        redact_sensitive_text = None
    cited: list[dict[str, Any]] = []
    unresolved: list[str] = []
    # Excerpted ranges per result row: a citation inside an already-shown range points at it,
    # while a citation elsewhere in the same long result still gets its own excerpt.
    shown: dict[Any, list[tuple[int, int]]] = {}
    half = _CITATION_CONTEXT_CHARS // 2
    for needle in needles:
        matches: list[tuple[dict[str, Any], str, bool]] = []
        variants = _citation_variants(needle)
        if not variants:
            unresolved.append(needle)
            continue
        try:
            # A cited command resolves to what running it returned; anything else to where it appears.
            if call_finder is not None and len(needle) >= 8 and not needle.endswith(("…", "...")):
                matches += [(r, needle, True) for r in call_finder(session_id, needle, since=since, limit=4,
                                                                   **_EVIDENCE_EXCLUSION_KW)]
            for variant in variants:
                if len(matches) >= _CITATION_ROWS_PER_NEEDLE * 2:
                    break
                matches += [(r, variant, False) for r in finder(session_id, variant, role="tool", since=since,
                                                                limit=4, **_EVIDENCE_EXCLUSION_KW)]
        except Exception as exc:
            logger.debug("goal evidence: citation lookup failed: %s", exc)
            return empty
        matches = [m for m in matches if not _evidence_tool_excluded(str(m[0].get("tool_name") or ""))]
        if not matches:
            matches = _notice_matches(finder, session_id, needle, variants, since)
        if not matches:
            unresolved.append(needle)
            continue
        kept = 0
        for row, hit, via_call in matches:
            if kept >= _CITATION_ROWS_PER_NEEDLE or len(cited) >= _CITATION_MAX_EXCERPTS:
                break
            commit = re.search(r"/commit/([0-9a-fA-F]{7,40})$", needle)
            match_note = (f"(matched by commit hash {hit}; URL not verified) "
                          if commit and hit == commit.group(1) and hit != needle else "")
            content = str(row.get("content") or "")
            if via_call:
                span = (-1, -1)   # the call's own result tail: one excerpt per row
            else:
                at = max(0, content.find(hit))
                span = (at, at + len(hit))
            ranges = shown.setdefault(row.get("id"), [])
            covered = next((r for r in ranges if (span == (-1, -1) and r == span)
                            or (span != (-1, -1) and r[0] <= span[0] and span[1] <= r[1])), None)
            kept += 1
            if covered is not None:
                cited.append({"needle": needle, "tool": str(row.get("tool_name") or "tool"),
                              "excerpt": match_note + f"(inside the excerpt of result #{row.get('id')} above)",
                              "timestamp": float(row.get("timestamp") or 0.0), "message_id": row.get("id")})
                continue
            if via_call:
                ranges.append(span)
                excerpt = "ran " + _one_line(row.get("arguments"), _EVIDENCE_CALL_CHARS) + " → " + \
                    _tail(content.strip(), _CITATION_CONTEXT_CHARS).replace("\n", " ⏎ ")
            else:
                start, end = max(0, span[0] - half), min(len(content), span[1] + half)
                ranges.append((start, end))
                excerpt = ("…" if start else "") + content[start:end].replace("\n", " ⏎ ") + \
                    ("…" if end < len(content) else "")
            if redact_sensitive_text is not None:
                excerpt = redact_sensitive_text(excerpt, force=True)
            cited.append({"needle": needle, "tool": str(row.get("tool_name") or "tool"), "excerpt": match_note + excerpt,
                          "timestamp": float(row.get("timestamp") or 0.0), "message_id": row.get("id")})
    evidence_ids = sorted({str(c["message_id"]) for c in cited if c.get("message_id") is not None})
    return {"cited": cited, "unresolved": unresolved, "evidence_ids": evidence_ids}


def _render_cited_block(citations: Optional[dict[str, Any]], now: Optional[float] = None) -> str:
    if not citations:
        return ""
    now = time.time() if now is None else now
    lines = []
    for item in citations.get("cited") or []:
        age = max(0, int(now - float(item.get("timestamp") or now)))
        lines.append(f"- `{item['needle']}` → {item['tool']} result #{item.get('message_id')} ({age}s ago): "
                     f"{item['excerpt']}")
    block = JUDGE_CITED_EVIDENCE_BLOCK_TEMPLATE.format(cited_lines="\n".join(lines)) if lines else ""
    unresolved = list(citations.get("unresolved") or [])[:_CITATION_MAX_UNRESOLVED_SHOWN]
    if unresolved:
        block += JUDGE_UNRESOLVED_CITATIONS_TEMPLATE.format(unresolved=", ".join(f"`{u}`" for u in unresolved))
    return block


def _call_goal_judge_llm(call_llm, system_prompt: str, user_prompt: str, timeout: Optional[float]) -> str:
    """Route through call_llm so auxiliary.goal_judge.* config (provider/model, extra_body,
    reasoning_effort, retries) all apply. Returns the raw reply text."""
    # See #35566.
    resp = call_llm(
        task="goal_judge",
        messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        temperature=0, max_tokens=_goal_judge_max_tokens(), timeout=timeout,
    )
    try:
        return resp.choices[0].message.content or ""
    except Exception:
        return ""


def judge_goal(
    goal: str,
    last_response: str,
    *,
    timeout: Optional[float] = None,
    subgoals: Optional[list[str]] = None,
    background_processes: Optional[list[dict[str, Any]]] = None,
    contract: Optional[GoalContract] = None,
    active_delegations: int = 0,
    evidence: Optional[list[dict[str, Any]]] = None,
    citations: Optional[dict[str, Any]] = None,
    last_visible_report: str = "",
    user_messages_block: str = "",
    resume_override: bool | list[str] = False,
) -> tuple[str, str, bool, Optional[dict[str, Any]], bool]:
    """Ask the auxiliary model whether the goal is satisfied.

    ``evidence`` is the ledger from :func:`collect_goal_evidence`: tool results the runtime recorded,
    shown to the judge so verification gathered with tools counts without being pasted into prose.

    Returns ``(verdict, reason, parse_failed, wait_directive, transport_failed)``; verdict is done /
    blocked / needs_user / continue / wait / skipped. ``parse_failed`` means unusable output; transport
    errors set ``transport_failed`` instead and fail-open to ``continue``.
    """
    from hermes_cli.goals.manager import _call_goal_judge_llm, safe_strftime

    if not goal.strip():
        return "skipped", "empty goal", False, None, False
    # A successful empty or tool-only turn is still judged from recorded evidence; skip the judge
    # only when there is nothing at all to evaluate (the evidence-free callers keep this path).
    has_record = bool(evidence) or bool(last_visible_report.strip()) or bool(
        citations and (citations.get("cited") or citations.get("unresolved")))
    if not last_response.strip() and not has_record:
        return "continue", "empty response (nothing to evaluate)", False, None, False
    if timeout is None:
        timeout = _goal_judge_timeout()   # the declared default is the config key, not the constant

    try:
        from agent.auxiliary_client import call_llm
        from agent.auxiliary_unavailable import AuxiliaryClientUnavailable
    except Exception as exc:
        logger.debug("goal judge: auxiliary client import failed: %s", exc)
        return "continue", "auxiliary client unavailable", False, None, False

    # Prompt priority: contract > subgoals > plain. With both, subgoals fold into the contract
    # block as extra criteria so the judge sees a single source of truth.
    clean_subgoals = contract_items("subgoals", subgoals or [])
    waived = resume_override if isinstance(resume_override, list) else []
    # Criteria are authoritative, unlike the bounded response preview. Silently
    # dropping later requirements makes the judge evaluate a different goal.
    common = dict(
        goal=goal,
        response=(_judge_response_window(last_response) if last_response.strip()
                  else JUDGE_EMPTY_RESPONSE_PLACEHOLDER),
        last_visible_report_block=(JUDGE_LAST_VISIBLE_REPORT_BLOCK_TEMPLATE.format(
            report=_judge_response_window(last_visible_report)) if last_visible_report else ""),
        evidence_block=_render_evidence_block(evidence),
        cited_block=_render_cited_block(citations),
        resume_override_block=(JUDGE_RESUME_OVERRIDE_RULE + "".join(
            f"- {_truncate(reason, 300)}\n" for reason in waived) + "\n" if resume_override else ""),
        user_messages_block=user_messages_block,
        background_block=render_background_block(background_processes)
        + (JUDGE_DELEGATIONS_BLOCK_TEMPLATE.format(count=active_delegations) if active_delegations > 0 else ""),
        current_time=safe_strftime(datetime.now(tz=UTC).astimezone(), "%Y-%m-%d %H:%M:%S %Z"),
    )
    if contract is not None and not contract.is_empty():
        contract_block = contract.render_block()
        if clean_subgoals:
            contract_block = f"{contract_block}\n{_render_extra_criteria(clean_subgoals)}"
        prompt = JUDGE_USER_PROMPT_WITH_CONTRACT_TEMPLATE.format(contract_block=contract_block, **common)
    elif clean_subgoals:
        subgoals_block = "\n".join(f"- {i}. {text}" for i, text in enumerate(clean_subgoals, start=1))
        prompt = JUDGE_USER_PROMPT_WITH_SUBGOALS_TEMPLATE.format(subgoals_block=subgoals_block, **common)
    else:
        prompt = JUDGE_USER_PROMPT_TEMPLATE.format(**common)

    try:
        raw = _call_goal_judge_llm(call_llm, JUDGE_SYSTEM_PROMPT, prompt, timeout)
    except AuxiliaryClientUnavailable as exc:
        # No client at all (e.g. a dead Nous refresh token): name the cause so the user is sent to
        # re-authenticate, not to context-length / model debugging (#42177). Still fails open.
        logger.info("goal judge: auxiliary client unavailable (%s) — falling through to continue", exc)
        return "continue", f"goal_judge auxiliary client unavailable: {exc}", False, None, True
    except Exception as exc:
        logger.info("goal judge: API call failed (%s) — falling through to continue", exc)
        return "continue", f"judge error: {type(exc).__name__}", False, None, True

    verdict, reason, parse_failed, wait_directive = _parse_judge_response(raw)
    logger.info("goal judge: verdict=%s reason=%s%s", verdict, _truncate(reason, 120),
                f" wait={wait_directive}" if wait_directive else "")
    return verdict, reason, parse_failed, wait_directive, False


def count_active_delegations(session_id: Optional[str]) -> int:
    """Live async delegation batches spawned by this session (fail-safe 0)."""
    if not session_id:
        return 0
    try:
        from agent.subagents.background import _LIVE_STATES, _session_records
        return len(_session_records(_LIVE_STATES, "", "", str(session_id)))
    except Exception:
        return 0


# `/goal <text>` kicks the loop by sending the goal as the next user turn. When that text IS what
# the user just said (a pasted handoff note, a plan the agent already has), re-sending it makes the
# agent spend a turn deciding it is a replay (11 API calls, 6 min, in one run) and duplicates ~2k
# tokens of context. The pointer is used only when the goal is substantially the WHOLE last
# message: a short goal that merely appears inside a longer one ("ship the API" after a message
# offering API or UI work) selects one option, and two different goals must not kick identically.
GOAL_ALREADY_SEEN_KICK = "[Goal set] Continue with the goal you were just given; there is no need to re-read it."
_GOAL_REPASTE_MIN_CHARS = 400
_GOAL_REPASTE_MIN_SHARE = 0.8


def goal_kick_prompt(goal: str, last_user_message: Any) -> str:
    """The goal text, or ``GOAL_ALREADY_SEEN_KICK`` when ``last_user_message`` is essentially that text."""
    content = last_user_message
    if isinstance(content, list):
        content = " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    goal_norm, last_norm = " ".join(str(goal or "").split()), " ".join(str(content or "").split())
    if (
        len(goal_norm) >= _GOAL_REPASTE_MIN_CHARS
        and goal_norm in last_norm
        and len(goal_norm) >= _GOAL_REPASTE_MIN_SHARE * len(last_norm)
    ):
        return GOAL_ALREADY_SEEN_KICK
    return goal


def last_user_message_content(history: Any) -> Any:
    """Content of the newest ``role == "user"`` message in an OpenAI-shaped history, else ``""``."""
    for msg in reversed(history or []):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return msg.get("content")
    return ""


def last_user_message_from_db(session_id: Optional[str]) -> Any:
    """Newest user message of ``session_id`` from the session store (gateway/TUI surfaces have no live
    history object at slash-command time); ``""`` on any error."""
    from hermes_cli.goals.manager import _get_session_db

    if not session_id:
        return ""
    try:
        from persistence.conversation.messages import TranscriptRead

        db = _get_session_db()
        if db is None:
            return ""
        rows = db.messages.read_transcript(str(session_id), TranscriptRead(limit=20, latest=True))
        return last_user_message_content([row.as_wire_row() for row in rows])
    except Exception:
        return ""


def gather_background_processes(task_id: Optional[str] = None, *, owner_task_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Fail-safe snapshot of RUNNING ``process_registry`` sessions for the judge; ``[]`` on any error
    so the loop degrades to its pre-wait-barrier behavior.

    ``owner_task_id`` restricts the snapshot to processes the goal's OWN session spawned. The registry's
    ``task_id`` is the container key, which collapses to one value for every agent in the process, so
    without this filter a fan-out parent's judge saw every subagent's pollers and parked the goal on a
    grandchild's ``proc_*`` session (one run: 7 of 7 root verdicts were WAIT on child-owned processes;
    parked 3 h 22 min at the end while nothing of its own was running)."""
    try:
        from terminal_backends.process_registry import process_registry

        sessions = process_registry.list_sessions(task_id=task_id) or []
    except Exception as exc:
        logger.debug("gather_background_processes failed: %s", exc)
        return []
    running = [s for s in sessions if isinstance(s, dict) and s.get("status") != "exited"]
    if owner_task_id:
        running = [s for s in running if str(s.get("owner_task_id") or s.get("task_id") or "") == str(owner_task_id)]
    return running


def draft_contract(objective: str, *, timeout: Optional[float] = None) -> Optional[GoalContract]:
    """Expand a plain-language objective into a completion contract via the ``goal_judge`` auxiliary
    task (a side LLM call, not a conversation turn). None when unavailable or unparseable."""
    from hermes_cli.goals.manager import _call_goal_judge_llm

    objective = (objective or "").strip()
    if not objective:
        return None
    if timeout is None:
        timeout = _goal_judge_timeout()

    try:
        from agent.auxiliary_client import call_llm
    except Exception as exc:
        logger.debug("goal draft: auxiliary client import failed: %s", exc)
        return None

    try:
        from agent.proxy_request_class import bind_aux_request_origin

        with bind_aux_request_origin("user"):
            raw = _call_goal_judge_llm(call_llm, DRAFT_CONTRACT_SYSTEM_PROMPT, f"Objective:\n{_truncate(objective, 4000)}", timeout)
    except Exception as exc:
        logger.info("goal draft: API call failed (%s)", exc)
        return None

    data = _extract_json_object(raw)
    if not isinstance(data, dict):
        logger.debug("goal draft: reply was not JSON: %r", _truncate(raw, 200))
        return None
    contract = GoalContract.from_dict(data)
    return None if contract.is_empty() else contract
