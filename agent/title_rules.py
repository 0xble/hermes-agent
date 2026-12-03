"""Naming rule for agent-chosen Telegram topic names: a sentence-case verb phrase naming the job.

One owner for the rule text and its check. ``tools/telegram_topic_tool.py`` renders ``RULE_TEXT`` into
its schema description and calls ``check_topic_name`` before create and edit. A verbatim name dictated
by the user bypasses the check with ``verbatim=true``.
"""

from __future__ import annotations

import re
from typing import Optional

MIN_WORDS = 2
MAX_WORDS = 6

GOOD_EXAMPLES = ("Triage tasks", "Review skills and instructions", "Redesign pendant app and buzzes")
BAD_EXAMPLES = ("Pendant Buzzes and App Redesign", "Daily Brief", "Website Operations")

RULE_TEXT = (
    f"Name a topic as a sentence-case verb phrase for the job, {MIN_WORDS}-{MAX_WORDS} words: a verb first, "
    "then the object, capitalizing only the first word, proper nouns and acronyms. "
    f"Good: {'; '.join(GOOD_EXAMPLES)}. Bad (title case or noun label): {'; '.join(BAD_EXAMPLES)}. "
    "Names are checked and refused when they break this. Set verbatim=true only for a name the user "
    "dictated word for word."
)

_VERBS = frozenset("""
add analyze answer apply approve archive ask assess audit automate backfill benchmark block book build
buy cancel capture change check clean clear close collect compare compile configure confirm connect
consolidate convert create debug decide define delete deploy design diagnose digest document draft
edit enable estimate evaluate examine expand explore export extend extract fetch figure file find
finish fix follow forward gather generate handle harden identify implement import improve inspect
install integrate investigate keep land learn link list log make map measure merge migrate monitor
move name normalize open optimize organize pay pick plan polish post prepare print prioritize process
publish pull push qualify query rebuild recover reconcile record redesign refactor register release
remove rename reorganize repair replace reply report research reset resolve restore retire retry
review revise rewrite roll run sanitize schedule scope search send set setup ship simplify sketch
sort split spike stabilize start stop study summarize support survey sync tag take test thread track
trace triage trim troubleshoot tune turn unblock understand update upgrade validate verify watch
wire write
""".split())

_MINOR = frozenset("a an and as at but by for from in into of on or the to via vs with".split())
_TITLE_CASE_MIN_CAPS = 2


def _words(name: str) -> list[str]:
    return name.split()


def _is_title_case(words: list[str]) -> bool:
    rest = [w for w in words[1:] if w.lower().strip(".,:;") not in _MINOR]
    caps = [w for w in rest if w[:1].isupper() and not w.isupper()]
    return len(rest) >= _TITLE_CASE_MIN_CAPS and len(caps) == len(rest)


def _suggest(words: list[str]) -> str:
    if len(words) > 1 and _is_title_case(words):
        return " ".join([words[0]] + [w if w.isupper() else w.lower() for w in words[1:]])
    return ""


def check_topic_name(name: str, case_style: str = "sentence_case") -> Optional[str]:
    """Return a refusal message naming the rule, or None when the name conforms."""
    words = _words(name.strip())
    problems = []
    if not MIN_WORDS <= len(words) <= MAX_WORDS:
        problems.append(f"use {MIN_WORDS}-{MAX_WORDS} words (got {len(words)})")
    if words and words[0].lower() not in _VERBS:
        problems.append(f"start with a verb ({words[0]!r} is not a known job verb, e.g. Review, Fix, Plan)")
    if case_style == "sentence_case" and _is_title_case(words):
        problems.append("use sentence case, not Title Case")
    if not problems:
        return None
    hint = _suggest(words)
    tail = f" Try a form like {hint!r}." if hint and words[0].lower() in _VERBS else ""
    return f"Topic name {name!r} refused: {'; '.join(problems)}. {RULE_TEXT}{tail}"
