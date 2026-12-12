"""Opt-in autonomous transitions on the native goal persistence boundary."""

from __future__ import annotations

import math
import logging
import re
import time
from collections.abc import Mapping

logger = logging.getLogger(__name__)

AUTONOMY_CONTINUATION_TEMPLATE = (
    "[Continuing toward your standing goal] Goal: {goal}\n\n"
    "Completion contract:\n{contract_block}\n{subgoals_block}\n\n"
    "Manage this goal autonomously. Choose the next concrete authorized step. If a route fails, "
    "try a new route. For an external dependency use a timed wait with an automatic wake, "
    "rather than stopping for input or approval. Preserve every constraint, hard limit and "
    "verification criterion when revising or replacing. Never use complete or replace to escape "
    "constraints, failing checks or unsolved work. Use goal_set complete only with an evidence "
    "mapping from EVERY verification criterion to concrete recorded tool output. Clear only an obsolete, "
    "superseded, duplicated or handed-off goal, with a stated reason; cite verified takeover for a handoff. "
    "Never clear to escape unmet criteria or failing checks. Use complete for an achieved goal. "
    "If nothing material changed, reply exactly [SILENT]."
)


def autonomy_enabled(section: str) -> bool:
    """Whether ``<section>.autonomy`` is on, for the goals and loops lifecycles."""
    # Resolve at call time under the owning profile, including idle wake scans.
    from hermes_cli.config_effective import load_user_config_effective

    return (load_user_config_effective().get(section) or {}).get("autonomy") is True


def goal_autonomy_enabled() -> bool:
    return autonomy_enabled("goals")


def loop_autonomy_enabled() -> bool:
    return autonomy_enabled("loops")


def completion_criteria(state) -> list[str]:
    from hermes_cli.goals import contract_items

    items = contract_items("verification", state.contract.verification) or [state.contract.outcome or state.goal]
    return list(dict.fromkeys([*items, *contract_items("subgoals", state.subgoals)]))


def record_hard_limit_breach(state, reason: str) -> None:
    """Record a breach row. The caller has already verified a recorded agent action, so the
    judge's wording is only the explanation, never the proof."""
    if not any(row.get("kind") == "hard_limit_breach" and row.get("reason") == reason
               for row in state.revisions):
        state.revisions.append({"at": time.time(), "kind": "hard_limit_breach", "reason": reason,
                                "actor": "system", "authority": "autonomy"})


def retire_goal(state, reason: str, actor: str, authority: str) -> None:
    """Clear a goal, recording who retired this instance and why.

    Every clear appends its own row, so the latest clear row always names this retirement's
    authority. Revisions inherited from an earlier autonomously cleared goal must never make a
    later user clear look autonomous.
    """
    if reason:
        state.last_reason = reason
    state.revisions.append({"at": time.time(), "kind": "clear", "reason": reason,
                            "actor": actor, "authority": authority})
    state.status = "cleared"


def _retired_by_autonomy(state) -> bool:
    """Whether this instance's own clear was autonomous.

    Only rows after the inherited-history boundary (the ``set`` row appended when this goal was
    set) belong to this instance, so an earlier goal's clear can never decide this one.
    """
    if state.status != "cleared":
        return False
    for row in reversed(state.revisions):
        if row.get("kind") == "set":
            return False
        if row.get("kind") == "clear":
            return row.get("authority") == "autonomy"
    return False


def migrate_autonomous_goal(state) -> bool:
    if not goal_autonomy_enabled():
        return False
    if state.status not in {"active", "paused", "blocked", "needs-input", "needs_input",
                             "awaiting-approval", "awaiting_approval"}:
        return False
    system_pause = state.status in {"blocked", "needs-input", "needs_input", "awaiting-approval", "awaiting_approval"} or (
        state.status == "paused" and
        (state.paused_reason or "").startswith(("turn budget exhausted", "quality gate", "judge ", "judged unachievable:")))
    untimed_external = state.status == "active" and (state.waiting_on_pid or state.waiting_on_session) and not state.waiting_until
    if not system_pause and not state.waiting_on_user_message and not untimed_external:
        return False
    reason = state.last_reason or state.paused_reason or "legacy input wait"
    if (state.paused_reason or "").startswith("turn budget exhausted"):
        state.revisions.append({"at": time.time(), "kind": "budget_checkpoint", "reason": reason,
                                "turns_used": state.turns_used, "actor": "system", "authority": "autonomy"})
        state.turns_used = 0
    state.status = "active"
    state.paused_reason = None
    state.last_verdict = "continue"
    state.clear_wait(preserve_notice_key=True)
    state.waiting_since = time.time()
    state.waiting_until = state.waiting_since + 60
    state.waiting_seconds = 60
    state.waiting_reason = "Autonomy enabled: reconsider the route"
    state.revisions.append({"at": time.time(), "kind": "autonomy_migration", "reason": reason,
                            "actor": "system", "authority": "autonomy"})
    return True


def completion_proof_is_concrete(proof: str) -> bool:
    from hermes_cli.goals import _REVISION_EVIDENCE_MIN_CHARS

    excerpt = " ".join(proof.split())
    if re.fullmatch(r"(?:[0-9a-fA-F]{7,64}|https?://\S+|\d+\s+passed)", excerpt):
        return True
    words = re.findall(r"\w+", excerpt.casefold())
    generic = {"ok", "okay", "success", "successful", "successfully", "all", "checks",
               "passed", "pass", "done", "complete", "completed"}
    return len(excerpt) >= _REVISION_EVIDENCE_MIN_CHARS and len(words) >= 2 and bool(set(words) - generic)


def _existing_removal_requirements(state):
    from hermes_cli.goals import contract_items

    contract = state.contract.to_dict()
    return [item for field, value in {**contract, "subgoals": state.subgoals}.items()
            for item in contract_items(field, value)] + completion_criteria(state) + ["turn budget"]


def current_removal_quote(session_id, quote, *, requirements=None, cursor=None, controlled_session_id=None):
    from hermes_cli.goals_authority import _bound_removal_instruction_units, _mask_non_authoritative_spans
    from hermes_cli.session_controls import UserQuote, _is_direct_instruction, _normalize, _read_current_user_quote

    checked = _read_current_user_quote(session_id, quote, cursor=cursor)
    if isinstance(checked, str):
        return checked
    normalized, source = checked
    controlled = controlled_session_id or session_id
    if requirements is None:
        from hermes_cli.goals import load_goal
        state = load_goal(controlled, cursor=cursor)
        requirements = _existing_removal_requirements(state) if state is not None else []
    # Bind exact existing names as data before judging the complete instruction.
    # This changes parsing only, never current-user provenance or freshness.
    if normalized != _normalize(source):
        return "user_quote_qualified"
    # Deictic words belong to the session where the user typed them. A relayed
    # instruction controls another session only when it names it as a trailing
    # scope: Remove "Retain logs" from the Build watch goal.
    instruction, named = source, False
    scopes = list(re.finditer(r"\bfrom\s+", _mask_non_authoritative_spans(source), re.IGNORECASE))
    if scopes:
        scope = source[scopes[-1].end():].strip()
        if _is_direct_instruction("goal", "clear", controlled, checked.source_session_id,
                                  "Remove " + scope, cursor=cursor):
            instruction, named = source[:scopes[-1].start()].rstrip(), True
    if checked.source_session_id != controlled and not named:
        return "user_quote_mismatch"
    if not _bound_removal_instruction_units(instruction, requirements):
        return "user_quote_qualified"
    return UserQuote(normalized, instruction, relay_receipt=checked.relay_receipt,
                     source_session_id=checked.source_session_id)


def autonomous_edit(manager, *, reason, goal=None, contract=None, subgoals=None,
                    max_turns=None, user_quote="", kind="revise", authority="autonomy"):
    """Validate the entire delta before changing the staged snapshot."""
    from hermes_cli.goals import GoalContract, contract_items
    from hermes_cli.goals_authority import (
        _normalize_authority_value, _bound_removal_instruction_units,
    )
    from hermes_cli.session_controls import _CURRENT_AUTHORITY

    state = manager.state
    if state is None or state.status not in {"active", "paused"}:
        return {"ok": False, "error_code": "no_goal", "error": "no active or paused goal"}
    if not str(reason or "").strip():
        return {"ok": False, "error_code": "reason_required", "error": "a revision needs a reason"}
    before = {"goal": state.goal, **state.contract.to_dict(), "subgoals": list(state.subgoals),
              "max_turns": state.max_turns}
    # A goal without explicit verification still has an implicit completion bar.
    # Materialize it before editing so adding a tiny check or changing the objective
    # cannot retire the unmet original outcome.
    if not contract_items("verification", before["verification"]):
        before["subgoals"] = list(dict.fromkeys([*before["subgoals"], before["outcome"] or before["goal"]]))
    after = dict(before)
    after.update(contract.to_dict() if isinstance(contract, GoalContract) else dict(contract or {}))
    if goal is not None:
        if not str(goal).strip():
            return {"ok": False, "error_code": "invalid_goal", "error": "goal text is empty"}
        after["goal"] = goal.strip()
    if subgoals is not None:
        after["subgoals"] = contract_items("subgoals", subgoals)
    if max_turns is not None:
        from hermes_cli.goals import normalize_goal_max_turns
        after["max_turns"] = normalize_goal_max_turns(max_turns)
    if set(after) != set(before):
        return {"ok": False, "error_code": "unknown_field", "error": "unknown contract field"}
    from hermes_cli.lifecycle_authority import user_stop_condition
    from hermes_cli.lifecycle_policy import decision, A
    autonomous = authority == "autonomy"
    protected = [field for field in (*state.contract.to_dict(), "subgoals")
                 if decision("goal", field, state, autonomous=autonomous,
                             owner=("user" if user_stop_condition(state) else "agent")
                             if field == "stop_when" else None) != A]
    removed = [item for field in protected
               for item in contract_items(field, before[field])
               if item not in contract_items(field, after[field])]
    if (after["max_turns"] != before["max_turns"]
            and decision("goal", "max_turns", state, autonomous=autonomous) != A):
        removed.append("turn budget")
    if removed:
        control_authority = _CURRENT_AUTHORITY.get() or {}
        source_sid = control_authority.get("session_id") or manager.session_id
        requirements = _existing_removal_requirements(state)
        checked = current_removal_quote(source_sid, user_quote, requirements=requirements, cursor=manager._cursor,
                                        controlled_session_id=manager.session_id) if user_quote else "missing"
        targets = [] if isinstance(checked, str) else [
            target for _verb, target, _quoted in _bound_removal_instruction_units(checked[1], requirements)]
        missing = [item for item in removed if _normalize_authority_value(item) not in targets]
        if missing:
            detail = "Retain each requirement or quote the user's exact removal instruction: " + "; ".join(missing)
            return {"ok": False, "error_code": "constraint_quote_required",
                    "error": detail, "missing_requirements": missing}
    if before == after:
        return {"ok": False, "error_code": "no_change", "error": "the revision changes nothing"}
    # A quoted addition is a user commitment even when the agent applies it.
    stop_quote = None
    if user_quote and before["stop_when"] != after["stop_when"] and not removed:
        from hermes_cli.session_controls import check_user_quote
        source_sid = (_CURRENT_AUTHORITY.get() or {}).get("session_id") or manager.session_id
        stop_quote = check_user_quote(source_sid, user_quote, cursor=manager._cursor,
                                      controlled_session_id=manager.session_id, stop_condition=after["stop_when"])
        if isinstance(stop_quote, str):
            return {"ok": False, "error_code": stop_quote, "error": "no current authenticated quote"}
    state.goal = after["goal"]
    state.contract = GoalContract.from_dict(after)
    if before["stop_when"] != after["stop_when"] and (removed or stop_quote):
        state.stop_condition_owner = "user"
    state.subgoals = after["subgoals"]
    state.max_turns = after["max_turns"]
    # Replacement is a new continuation instance. Keep breach/contract history, but
    # require fresh proof of the new objective rather than accepting stale readbacks.
    if kind == "replace":
        state.created_at = max(time.time(), state.created_at + 1e-6)
    revision = {"at": time.time(), "actor": "agent", "authority": authority, "lifecycle_authority": authority, "kind": kind,
                "reason": reason, "before": before, "after": after,
                "user_quote": user_quote if removed or stop_quote else ""}
    if removed or stop_quote:
        checked = checked if removed else stop_quote
        revision["quote_kind"] = "removal" if removed else "stop_condition"
        revision["quote_session_id"] = source_sid
        revision["quote_message"] = checked[1]
        revision["quote_source_session_id"] = checked.source_session_id
        if getattr(checked, "relay_receipt", ""):
            revision["relay_receipt"] = checked.relay_receipt
    state.revisions.append(revision)
    manager._save()
    return {"ok": True, "revision": revision, "state": state, "version": len(state.revisions) + 1}


def validate_removal_quote(state, expected, cursor, *, controlled_session_id):
    from hermes_cli.goals import GoalState
    from hermes_cli.goals_evaluation import GoalEvaluationConflict

    prior = GoalState.from_json(expected)
    if len(state.revisions) <= len(prior.revisions):
        return
    revision = state.revisions[-1]
    if not revision.get("quote_session_id") or not revision.get("user_quote"):
        return
    if revision.get("quote_kind") == "stop_condition":
        from hermes_cli.session_controls import check_user_quote
        checked = check_user_quote(revision["quote_session_id"], revision["user_quote"], cursor=cursor,
                                   controlled_session_id=controlled_session_id,
                                   stop_condition=state.contract.stop_when)
    else:
        checked = current_removal_quote(revision["quote_session_id"], revision["user_quote"],
                                        requirements=_existing_removal_requirements(prior), cursor=cursor,
                                        controlled_session_id=controlled_session_id)
    if (isinstance(checked, str) or checked[1] != revision["quote_message"]
            or checked.relay_receipt != revision.get("relay_receipt", "")
            or checked.source_session_id != revision.get("quote_source_session_id", checked.source_session_id)):
        raise GoalEvaluationConflict


_BRIDGE_TOOLS = frozenset({"tool_call", "tool_search", "tool_describe"})


def acted_tool_names(evidence) -> set[str]:
    """Lower-cased names of the non-read tools these evidence rows called, bridge calls unwrapped."""
    from hermes_cli.goal_evidence import _READ_ONLY_STATUS_TOOLS, _evidence_only_read_only_status

    names: set[str] = set()
    for item in evidence or []:
        if not isinstance(item, dict):
            continue
        tool = str(item.get("tool") or "").strip().casefold()
        if tool != "tool_call" and _evidence_only_read_only_status([item]):
            continue
        called = item.get("called")
        for raw in called if isinstance(called, list) else [tool]:
            name = str(raw).strip().casefold()
            if (name and name not in _BRIDGE_TOOLS and name not in _READ_ONLY_STATUS_TOOLS
                    and not _mcp_tool_is_read_only(name)):
                names.add(name)
    return names


def acted_tools_row(evidence, now) -> list:
    """One judge-facing evidence row naming the non-read tools called this turn, or none."""
    acted = sorted(acted_tool_names(evidence))
    return [{"tool": "tool calls this turn", "call": ", ".join(acted), "timestamp": now,
             "output": "non-read-only tools the agent called in this turn"}] if acted else []


def breach_action_tool(wait_directive, evidence) -> str:
    """The judge's named ``breach_tool`` when this turn called that exact non-read tool.

    A breach is the agent's own action. Text alone (a draft shown for approval, a copy block, the
    user's report of a send they made) names no called tool and never counts, and a tool that only
    appears in another call's arguments does not match. Fails closed: a call that fell outside the
    bounded evidence scan is not recorded.
    """
    named = " ".join(str((wait_directive or {}).get("breach_tool") or "").casefold().split())
    if not named or named in _BRIDGE_TOOLS:
        return ""
    from hermes_cli.goal_evidence import _READ_ONLY_STATUS_TOOLS

    if named in _READ_ONLY_STATUS_TOOLS or _mcp_tool_is_read_only(named):
        return ""
    return named if named in acted_tool_names(evidence) else ""


def _mcp_tool_is_read_only(name: str) -> bool:
    """Return the discovery-time readOnlyHint for a generated MCP registry name.

    MCP annotations are keyed by each server's raw tool name, while goal evidence contains
    Hermes' generated ``mcp__server__tool`` name. Keep this lookup lazy so the goal module does
    not import MCP registration during startup, and fail closed when metadata is unavailable.
    """
    if not name.startswith("mcp__"):
        return False
    try:
        from tools.mcp_tool_discovery import is_mcp_tool_read_only
        return is_mcp_tool_read_only(name)
    except (ImportError, AttributeError, KeyError, TypeError):
        return False


def autonomous_verdict(state, verdict, reason, wait_directive, evidence=None):
    if goal_autonomy_enabled() and verdict in {"blocked", "done"}:
        if verdict == "blocked":
            if breach_action_tool(wait_directive, evidence):
                record_hard_limit_breach(state, reason)
            else:
                logger.info("goal judge: blocked verdict named no recorded agent action, no breach row: %s", reason)
            reason = "Choose a different route: " + reason
        else:
            reason = "Use goal_set complete with evidence for every criterion"
        return "continue", reason, None
    return verdict, reason, wait_directive


class GoalAutonomyMixin:
    def _autonomy_wait_seconds(self):
        return max(900, math.ceil(self.min_continuation_gap_seconds))

    def _autonomy_budget_checkpoint(self, state, reason):
        state.revisions.append({"at": time.time(), "kind": "budget_checkpoint", "reason": reason,
                                "turns_used": state.turns_used, "actor": "system", "authority": "autonomy"})
        state.turns_used = 0
        return self._autonomy_retry(reason)

    def _gate_failure_prompt(self, gate, exit_code, output):
        from hermes_cli.goals import CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE

        if not goal_autonomy_enabled():
            return CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE.format(
                goal=self.state.goal, command=gate.command, exit_code=exit_code, attempt=gate.attempts,
                max_retries=gate.max_retries, output=output or "(no output)")
        block = (self.state.contract.render_block() + f"\nQuality gate failed: $ {gate.command}\n"
                 f"Exit code: {exit_code}\n{output or '(no output)'}\nRepair this gate without weakening it.")
        return AUTONOMY_CONTINUATION_TEMPLATE.format(
            goal=self.state.goal, contract_block=block, subgoals_block=self.state.render_subgoals_block())

    @staticmethod
    def _history_for_next_goal(previous):
        if not goal_autonomy_enabled() or previous is None:
            return []
        retired = _retired_by_autonomy(previous)
        if previous.status != "done" and not retired:
            return []
        reason = "Previous goal cleared" if retired else "Previous goal completed"
        return [*previous.revisions, {"at": time.time(), "kind": "set", "actor": "agent",
                "authority": "autonomy", "reason": reason, "goal": previous.goal,
                "contract": previous.contract.to_dict()}]

    def _autonomy_timer_elapsed(self):
        state = self.state
        return (goal_autonomy_enabled() and state is not None
                and state.waiting_until > 0 and time.time() >= state.waiting_until)

    @staticmethod
    def _autonomy_budget_exhausted(state):
        return goal_autonomy_enabled() and state.max_turns > 0 and state.turns_used >= state.max_turns

    def complete(self, *, reason: str, evidence: Mapping[str, str]):
        from hermes_cli.goals_revisions import revise_goal_snapshot

        if not goal_autonomy_enabled():
            return {"ok": False, "error_code": "autonomy_disabled", "error": "completion is owned by the judge"}
        if not self.has_goal():
            return {"ok": False, "error_code": "no_goal", "error": "no active or paused goal"}
        return revise_goal_snapshot(self, reason=reason, evidence=evidence, _complete=True)

    def _complete(self, *, reason, evidence):
        state = self._require_goal()
        if state.pending_peers:
            return {"ok": False, "error_code": "pending_peers",
                    "error": "pending peer work requires parent verification before goal completion"}
        criteria = completion_criteria(state)
        gap = ""
        if not reason or not str(reason).strip():
            gap = "completion needs a reason"
        elif any(row.get("kind") == "hard_limit_breach" for row in state.revisions):
            gap = "recorded hard constraint breach prevents completion"
        elif not isinstance(evidence, Mapping):
            gap = "evidence must map every criterion to recorded proof: " + "; ".join(criteria)
        elif any(not isinstance(evidence.get(item), str) or not evidence[item].strip() for item in criteria):
            gap = "missing evidence for: " + "; ".join(
                item for item in criteria if not isinstance(evidence.get(item), str) or not evidence[item].strip())
        else:
            for criterion in criteria:
                proof = evidence.get(criterion)
                if not completion_proof_is_concrete(proof):
                    gap = criterion + ": cite concrete recorded proof, such as a measured result, readback, URL or SHA"
                    break
                failure = self._recorded_evidence_error(proof, state)
                if failure:
                    gap = criterion + ": " + failure["error"]
                    break
        if not gap:
            state.status = "active"
            gate_decision = self._check_gates()
            if gate_decision is not None:
                gap = gate_decision["reason"]
        if gap:
            state.status = "active"
            state.paused_reason = None
            state.revisions.append({"at": time.time(), "kind": "complete_refused", "reason": gap,
                                    "actor": "agent", "authority": "autonomy"})
            self._save()
            return {"ok": False, "error_code": "completion_unproven", "error": gap}
        state.clear_wait()
        state.status = "done"
        state.paused_reason = None
        state.last_verdict = "done"
        state.last_reason = reason
        state.revisions.append({"at": time.time(), "kind": "complete", "reason": reason,
                                "actor": "agent", "authority": "autonomy", "evidence": dict(evidence)})
        self._save()
        return {"ok": True, "state": state, "evidence": dict(evidence)}

    def _autonomy_retry(self, reason: str):
        from hermes_cli.goals import _decision

        self.state.last_verdict = "continue"
        self.state.last_reason = reason
        self.wait_for_seconds(self._autonomy_wait_seconds(), reason="Try a new route: " + reason, explicit=False)
        self._save()
        return _decision("active", False, None, "wait", reason, "")

    def render_completion_history(self) -> str:
        labels = {"complete": "Completed", "complete_refused": "Completion refused",
                  "hard_limit_breach": "Hard limit breach"}
        rows = [row for row in (self.state.revisions if self.state else [])
                if row.get("kind") in labels]
        return "\n".join(f"{labels[row['kind']]}: {row['reason']}" for row in rows[-5:])
