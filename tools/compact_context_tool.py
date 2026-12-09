"""Schema for the agent-owned context compaction request tool."""

from agent.compact_context import MAX_COMPACTION_FOCUS_CHARS
from tools.registry import registry

COMPACT_CONTEXT_SCHEMA = {
    "name": "compact_context",
    "description": (
        "Request context compaction at the next safe tool boundary. Automatic compaction already runs at "
        "the threshold; this tool is for earlier, cleaner breaks. Call it when both hold: (1) the runtime "
        "note on the user turn shows context at 60% or more of the auto-compaction threshold, and (2) the "
        "finished work's raw detail (tool output, dead ends, intermediate reasoning) won't be needed next. "
        "That means a sub-task just finished, the user switched to an unrelated topic, or a long new phase "
        "is starting; then call compact_context first, before that phase's other tools. Never call it for "
        "a same-topic follow-up, clarification, correction, or quick question, or when context is under "
        "60%; a refusal reports current usage. If the next request would make sense in a brand-new "
        "session, prefer a new session or topic over compacting. Pass focus naming decisions, open items, "
        "file paths, and IDs to preserve."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "focus": {
                "type": "string",
                "maxLength": MAX_COMPACTION_FOCUS_CHARS,
                "description": "Optional decisions, open items, paths, and IDs to preserve, at most 1500 characters. Keep identifiers exact and omit narration. Oversized focus is refused, never silently truncated.",
            },
            "reason": {
                "type": "string",
                "description": "Short reason this is a natural compaction boundary.",
            },
        },
        "required": ["reason"],
    },
}

# The live agent intercepts this tool before registry dispatch. The fallback handler keeps
# direct model_tools callers safe and explains why a live agent is required.
registry.register(
    name="compact_context",
    toolset="compression",
    schema=COMPACT_CONTEXT_SCHEMA,
    handler=lambda args, **_kwargs: {"accepted": False, "reason": "compact_context requires a live agent loop"},
    emoji="🧹",
)
