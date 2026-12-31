"""Identify saved topic work without copying its execution state."""
from __future__ import annotations

import hashlib
import json


DEFINITION_FIELDS = frozenset({
    "id", "name", "prompt", "goal", "schedule", "timezone", "schedule_display",
    "repeat", "mode", "interval_seconds", "times", "until", "max_ticks", "max_turns",
    "skills", "skill", "deliver", "failure_deliver", "model", "provider", "base_url",
    "script", "no_agent", "monitor_script", "monitor_url", "context_from", "origin",
    "enabled_toolsets", "workdir", "attach_to_session", "reasoning_effort", "keep_pinned_lane", "priority",
    "output_local_only", "interpreter", "hard_wall_timeout_seconds", "route",
    "contract", "subgoals", "gates", "revisions",
})
REVISION_PROGRESS = frozenset({
    "at", "timestamp", "created_at", "current_delay", "ticks_fired", "turns_used",
    "last_run_at", "last_fired_at", "next_due_at", "mutation_id", "tick_id",
    "last_output_tail", "last_exit_code", "last_checked_at",
})


def authored_definition(record):
    """Keep explicit job/control inputs, including limits, never scheduler output."""
    definition = {key: value for key, value in record.items() if key in DEFINITION_FIELDS}
    if isinstance(definition.get("repeat"), dict):
        definition["repeat"] = {key: value for key, value in definition["repeat"].items() if key != "completed"}
    for field in ("gates", "revisions"):
        if field in definition:
            definition[field] = strip_revision_progress(definition[field])
    return definition


def strip_revision_progress(value):
    if isinstance(value, list):
        return [strip_revision_progress(entry) for entry in value]
    if isinstance(value, dict):
        return {key: strip_revision_progress(entry) for key, entry in value.items() if key not in REVISION_PROGRESS}
    return value


def stable_item(item):
    if item["kind"] != "cron":
        return item
    return {**item, "record": authored_definition(item["record"])}


def definition_digest(item):
    encoded = json.dumps(stable_item(item), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def handoff_reference(source, state, item):
    """Point at the saved handoff, never copy a prompt, command or run output into a note."""
    from gateway.telegram_retire import state_key

    reference = {
        "item_id": item["id"], "kind": item["kind"], "state_key": state_key(source),
        "handoff_generation": state.get("handoff_generation", state["generation"]),
        "source_session": state["session_id"], "sha256": definition_digest(item),
    }
    return ("Topic handoff\nHermes will move the existing responsibility once delivery is verified. "
            "No new run or reply is requested. The original limits still apply. "
            "The saved item is in this profile's state_meta[state_key].handoffs[item_id].item. "
            "Check the handoff generation and gateway.telegram_retire_context.definition_digest(item) "
            "against this reference before relying on it.\n" + json.dumps(reference, sort_keys=True))
