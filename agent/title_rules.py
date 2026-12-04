"""Naming rule for agent-chosen Telegram topic names: a sentence-case verb phrase naming the job.

One owner for the rule text and its checks. ``tools/telegram_topic_tool.py`` renders ``RULE_TEXT`` into
its schema description and calls ``check_topic_name`` before create and edit. ``model_tools`` calls
``check_brief_topic_names`` before handoff tools run, so a brief that tells another agent to create or
rename a topic with a bad name is refused before it is written. A name the user dictated word for
word bypasses both with ``verbatim=true`` on the tool, or ``(verbatim)`` right after the name in a brief.

Word knowledge lives in ``title_rules_data/``. From WordNet 3.1, ``verbs.txt`` decides whether the first
word is a verb, and ``common_words.txt.gz`` holds words WordNet only writes in lowercase, so a
capitalized one of those mid-name reads as title case rather than a proper noun (Everguide, Io).
``proper_nouns.txt`` registers names that are also common words (Stripe, Mac Studio).
"""

from __future__ import annotations

import gzip
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional

MIN_WORDS = 2
MAX_WORDS = 6

GOOD_EXAMPLES = ("Triage tasks", "Review skills and instructions", "Run Everguide lead router")
BAD_EXAMPLES = ("Everguide Lead Router", "Pendant Buzzes and App Redesign", "Daily Brief")

RULE_TEXT = (
    f"Name a topic as a sentence-case verb phrase for the job, {MIN_WORDS}-{MAX_WORDS} words: a verb first, "
    "then the object, capitalizing only the first word, proper nouns and acronyms. "
    f"Good: {'; '.join(GOOD_EXAMPLES)}. Bad (title case or noun label): {'; '.join(BAD_EXAMPLES)}. "
    "Names are checked and refused when they break this, including names proposed in briefs. "
    "Set verbatim=true only for a name the user dictated word for word. In a brief, write (verbatim) after it."
)

_DATA = Path(__file__).with_name("title_rules_data")

# Job verbs WordNet lists only as nouns or phrasal verbs ("set up").
_EXTRA_VERBS = frozenset(
    "setup triage dedupe onboard rerun retarget reprice backfill autotitle untangle host refactor rebrand scope "
    "prototype benchmark instrument dockerize containerize config".split()
)

_MINOR = frozenset("a an and as at but by for from in into of on or the to via vs with".split())


@lru_cache(maxsize=1)
def _verbs() -> frozenset[str]:
    lines = (_DATA / "verbs.txt").read_text(encoding="utf-8-sig").splitlines()
    return frozenset(w for w in lines if w and not w.startswith("#")) | _EXTRA_VERBS


@lru_cache(maxsize=1)
def _common_words() -> frozenset[str]:
    with gzip.open(_DATA / "common_words.txt.gz", "rt", encoding="utf-8-sig") as fh:
        return frozenset(w.strip() for w in fh if w.strip() and not w.startswith("#"))


@lru_cache(maxsize=1)
def _proper_nouns() -> frozenset[str]:
    lines = (_DATA / "proper_nouns.txt").read_text(encoding="utf-8-sig").splitlines()
    return frozenset(" ".join(line.lower().split()) for line in lines if line.strip() and not line.startswith("#"))


def _proper_positions(words: list[str]) -> set[int]:
    """Indexes of words that belong to a registered proper noun phrase."""
    lowered = [_bare(w).lower() for w in words]
    hits: set[int] = set()
    for size in (3, 2, 1):
        for start in range(len(words) - size + 1):
            if " ".join(lowered[start:start + size]) in _proper_nouns():
                hits.update(range(start, start + size))
    return hits


def _bare(word: str) -> str:
    return word.strip(".,:;!?()\"'“”‘’")


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("es") and word[:-2].endswith(("s", "x", "z", "ch", "sh")):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _is_common(word: str) -> bool:
    low = _bare(word).lower()
    return low in _common_words() or _singular(low) in _common_words()


def _is_capitalized_common(word: str) -> bool:
    bare = _bare(word)
    if not bare[:1].isupper() or bare.isupper() or any(c.isdigit() for c in bare):
        return False
    return all(_is_common(part) for part in bare.split("-") if part)


def _is_verb(word: str) -> bool:
    return _bare(word).lower() in _verbs()


def _title_case_words(words: list[str]) -> list[str]:
    """Capitalized common words after the first word that are not part of a registered proper noun.

    Any one marks title case ("Run Everguide Router"). A product name made of common words
    ("Mac Studio") belongs in ``proper_nouns.txt``.
    """
    proper = _proper_positions(words)
    return [w for i, w in enumerate(words)
            if i and i not in proper and _bare(w).lower() not in _MINOR and _is_capitalized_common(w)]


def _sentence_case(words: list[str]) -> list[str]:
    proper = _proper_positions(words)
    head = [words[0][:1].upper() + words[0][1:]] if words else []
    return head + [w if i in proper else w.lower() if _is_capitalized_common(w) or _bare(w).lower() in _MINOR else w
                   for i, w in enumerate(words) if i]


def _suggest(words: list[str]) -> str:
    if not words:
        return ""
    if _is_verb(words[0]):
        return " ".join(_sentence_case(words))
    body = _sentence_case(["Run", *words])[1:]
    return " ".join(["Run", *body][:MAX_WORDS])


def check_topic_name(name: str) -> Optional[str]:
    """Return a refusal message naming the rule and a suggested fix, or None when the name conforms.

    Topic names are always sentence case. The session title generator's ``case_style`` does not apply.
    """
    words = name.strip().split()
    problems = []
    if not MIN_WORDS <= len(words) <= MAX_WORDS:
        problems.append(f"use {MIN_WORDS}-{MAX_WORDS} words (got {len(words)})")
    if words and not _is_verb(words[0]):
        problems.append(f"start with the job verb ({words[0]!r} is not a verb, e.g. Review, Fix, Run)")
    if _title_case_words(words):
        problems.append("use sentence case, not Title Case")
    if not problems:
        return None
    hint = _suggest(words)
    hint_words = len(hint.split())
    if hint and not _is_verb(words[0]):
        tail = f" Suggested fix: '<verb> {' '.join(hint.split()[1:])}', e.g. {hint!r}."
    elif hint_words < MIN_WORDS:
        tail = f" Suggested fix: add the object, e.g. '{hint} <object>'."
    elif hint_words > MAX_WORDS:
        tail = f" Suggested fix: {hint!r}, cut to {MAX_WORDS} words or fewer."
    elif hint != name.strip():
        tail = f" Suggested fix: {hint!r}."
    else:
        tail = ""
    return f"Topic name {name!r} refused: {'; '.join(problems)}.{tail} {RULE_TEXT}"


# A topic name proposed in free text: a create/rename instruction naming a topic, then the quoted name.
# A quote followed by `to "..."` is the old name of a rename, so the rename pattern takes the new one.
# A comma or semicolon between "topic" and the quote starts another clause, so that quote names something else.
_QUOTE = r"[\"“'‘]([^\"”'’\n]{2,80})[\"”'’]"
_PROPOSAL = re.compile(
    r"\b(?:create|creating|start|starting|spin up|new|split|rename|renaming|retitle|retitling|call it|name it)\b"
    r"[^.\n]{0,80}?\btopic\b[^.,;\n\"“'‘]{0,40}?" + _QUOTE + r"(?!\s*(?:to|as|into)\s*[\"“'‘])",
    re.IGNORECASE,
)
_RENAME = re.compile(
    r"\b(?:rename|renaming|retitle|retitling)\b[^.\n]{0,80}?\btopic\b[^.\n]{0,120}?\b(?:to|as|into)\s*[:=]?\s*" + _QUOTE,
    re.IGNORECASE,
)
# A brief that points at a topic that already exists proposes no name.
_EXISTING = re.compile(r"\b(?:existing|current|this)\s+topic\b", re.IGNORECASE)
_TOOL_ARG = re.compile(
    r"\b(?:telegram_topic|topic_create|topic_edit)\b[^\n]{0,120}?\b(?:name|title)\s*[:=]\s*" + _QUOTE,
    re.IGNORECASE,
)
_VERBATIM_AFTER = re.compile(r"^\s*\(?\s*verbatim\b", re.IGNORECASE)


def proposed_topic_names(text: str) -> list[str]:
    """Topic names a brief proposes to create or rename, skipping ones marked (verbatim)."""
    names: list[str] = []
    for pattern in (_PROPOSAL, _RENAME, _TOOL_ARG):
        for match in pattern.finditer(text or ""):
            if _VERBATIM_AFTER.match(text[match.end():match.end() + 20]):
                continue
            if pattern is _PROPOSAL and _EXISTING.search(match.group(0)):
                continue
            name = match.group(1).strip()
            if name and name not in names:
                names.append(name)
    return names


def check_brief_topic_names(texts: Iterable[str]) -> Optional[str]:
    """Refusal for the first non-conforming topic name proposed in brief text, else None."""
    for text in texts:
        for name in proposed_topic_names(text):
            refusal = check_topic_name(name)
            if refusal:
                return (f"This brief proposes a topic name that breaks the naming rule. Fix the name in the "
                        f"brief, or mark a name the user dictated with (verbatim) after it. {refusal}")
    return None


# Handoff tools whose free text can name a topic for another agent to create or rename.
BRIEF_TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "kanban_create": ("title", "body"),
    "kanban_comment": ("body",),
    "kanban_complete": ("summary", "result"),
    "kanban_block": ("reason",),
    "kanban_request_review": ("summary",),
    "kanban_request_changes": ("reason",),
    "delegate_task": ("goal", "context", "tasks", "message"),
    "session_relay": ("message", "text", "body"),
    "send_message": ("message",),
}


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings(v)]
    return []


def check_tool_call(function_name: str, args: dict[str, Any]) -> Optional[str]:
    """Refusal for a handoff tool call whose text proposes a bad topic name, else None."""
    fields = BRIEF_TEXT_FIELDS.get(function_name)
    if not fields or not isinstance(args, dict):
        return None
    return check_brief_topic_names([s for f in fields for s in _strings(args.get(f))])
