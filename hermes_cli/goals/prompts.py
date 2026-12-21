"""Standing-goal continuation and blocker prompts shared across the gateway, CLI and TUI."""

from hermes_cli.heartbeat import SILENCE_MARKER

# Stable opening used by every standing-goal continuation prompt. Consumers that need to
# distinguish synthetic turns (for example durable-memory filters) should match this exact
# generated boundary rather than the loose ``[Continuing toward`` text.
GOAL_CONTINUATION_PREFIX = "[Continuing toward your standing goal]\nGoal:"
GOAL_GATE_FAILED_PREFIX = "[Continuing toward your standing goal — a quality gate failed]\nGoal:"


# Shared autonomous-wakeup reply contract. Goal continuations and /loop wakeups are machinery,
# not conversations: the user hears from them only when something new needs attention.
_UNCHANGED_AUTONOMOUS_RECHECK_RULE = (
    "A restart, update, or new release by itself is not news, and re-running a check that returns "
    "the same result as your last visible report counts as unchanged; reply with exactly "
    f"{SILENCE_MARKER} and nothing else. "
)


_AUTONOMOUS_REPLY_RULES = (
    "Check the CURRENT state now; re-check fresh and assume nothing from earlier wakeups. "
    "If since your last visible update nothing new and material happened and nothing needs the "
    "user's action (for example, you are still waiting on an external party, a scheduled check, "
    "or a background process), reply with exactly "
    f"{SILENCE_MARKER} and nothing else. Never post status like \"no change\", \"still waiting\", "
    "plain acknowledgements, \"next check at\", or what you did not do.\n"
    "When something changed, report only the new fact or needed action briefly, in one or two short lines. "
    "The FIRST time you claim the goal is done, include an Evidence section with exact proof and make that "
    "claim visible above it. Evidence may be a collapsed <details><summary>Evidence</summary>...</details> "
    "block where the platform renders toggles; keep exact identifiers and output lines verbatim in backticks. "
    "Make a done claim visible again only when its substance changed because new evidence, "
    "new state, or a changed blocker appeared. If you already reported done and nothing material changed "
    "since that report, reply with exactly "
    f"{SILENCE_MARKER} and nothing else; the runtime will still re-check completion. "
    + _UNCHANGED_AUTONOMOUS_RECHECK_RULE
    + "The FIRST time you are blocked or need user input, say so visibly. While the same blocker or input need "
    "is unchanged, reply with exactly "
    f"{SILENCE_MARKER} and nothing else.\n"
)

_STEERING_PRIORITY = (
    "If the user interrupts, address their message before doing more goal work. "
    "Answer questions first; never infer permission to resume from a notification."
)

CONTINUATION_PROMPT_TEMPLATE = (
    f"{GOAL_CONTINUATION_PREFIX} {{goal}}\n\n"
    + _STEERING_PRIORITY + "\n\n"
    + _AUTONOMOUS_REPLY_RULES
    + "Continue working toward this goal. Take the next concrete step. "
    "If you believe the goal is complete, state so explicitly, cite the proof "
    "(exact identifiers or output lines from tool results, in backticks), and stop. "
    "If you are blocked and need input from the user, say so clearly and stop."
)

# Revision history never enters a continuation: the current contract is the whole binding state.
# Every shipped revision-appendix wording stays in goals_prompt_registry for classification only.

# With a completion contract: the block tells the agent what "done" means, how to prove it, what
# not to break, scope, and when to stop — so it targets the verification surface.
CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE = (
    f"{GOAL_CONTINUATION_PREFIX} {{goal}}\n\n"
    "Completion contract:\n"
    "{contract_block}\n\n"
    + _STEERING_PRIORITY + "\n\n"
    + _AUTONOMOUS_REPLY_RULES
    + "Continue working toward the outcome above. Take the next concrete step. "
    "Stay within the stated boundaries and do not violate the constraints. "
    "Your method may change in the plan without changing the contract. goal_set "
    "action=revise can only add requirements. If an enrolled criterion is contradictory, "
    "obsolete, or already falsified by history, name the conflict and propose "
    "prospective verification through goal_set action=replace, preserving all "
    "unrelated requirements and hard limits. Use the latest real user instruction "
    "verbatim when it authorizes replacement, otherwise request the precise "
    "session-control approval card. Do not ask the user to clear the goal or "
    "compose a slash command. Explicit /goal remove <kind> <N> remains available "
    "for user-directed removal. Before "
    "claiming the goal is done, audit each Verification item against current state "
    "and end with an Evidence section that quotes exact identifiers or output lines "
    "from tool results in "
    "backticks (commit SHAs, run ids, URLs, `N passed` lines), so the runtime "
    "can locate them. If you hit the stated stop condition or are otherwise "
    "blocked and need user input, say so clearly and stop."
)


# With /goal add criteria: surfaced verbatim to the agent and to the judge.
CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE = (
    f"{GOAL_CONTINUATION_PREFIX} {{goal}}\n\n"
    "Goal checklist (✓ previously reported, ○ outstanding; recheck if contradicted):\n"
    "{subgoals_block}\n\n"
    + _STEERING_PRIORITY + "\n\n"
    + _AUTONOMOUS_REPLY_RULES
    + "Continue working toward the goal AND all additional criteria. Take "
    "the next concrete step. If you believe the goal and every "
    "additional criterion are complete, state so explicitly and stop. "
    "If you are blocked and need input from the user, say so clearly "
    "and stop."
)

# An idle blocker re-check: one short goal turn that verifies the blocker and does nothing else.
BLOCKER_VERIFY_PROMPT_TEMPLATE = (
    "[Checking the blocker on your paused goal]\n"
    "Goal: {goal}\n"
    "The goal paused waiting on this external condition: {blocker}\n\n"
    "This automated check is not a user reply. Never infer approval. Use read-only tools to confirm the "
    "sign-in or the state the goal needed. Take no other action toward the goal. Reply with what "
    "you found, and say plainly whether the blocker is cleared."
)

# Fed back when a quality gate fails: bounded output is the evidence to repair against (no judge).
CONTINUATION_PROMPT_GATE_FAILED_TEMPLATE = (
    f"{GOAL_GATE_FAILED_PREFIX} {{goal}}\n\n"
    "The quality gate command below must pass before this goal can be "
    "declared done, and it just failed (attempt {attempt}/{max_retries}):\n"
    "  $ {command}\n"
    "Exit code: {exit_code}\n"
    "Output (tail):\n"
    "```\n"
    "{output}\n"
    "```\n\n"
    + _STEERING_PRIORITY + "\n\n"
    "Fix the underlying problem so this gate passes, then re-run it to "
    "confirm. Do not declare the goal complete while any gate fails. If the "
    "gate itself is wrong or cannot pass, say so clearly and stop."
)

# All standing-goal continuation prompts are runtime injections, including the gate-failure form.
# Keep this registry shared by CLI, gateway, and TUI admission classifiers.
GOAL_CONTINUATION_PREFIXES = (
    "[Continuing toward your standing goal]",
    "[Continuing toward your standing goal — a quality gate failed]",
)
