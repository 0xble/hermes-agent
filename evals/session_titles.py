"""Replay manual session titles without opening a session or renaming a chat.

Run from the checkout root with an explicitly configured title model:
    python -m evals.session_titles cases.jsonl --style noun > noun.jsonl
    python -m evals.session_titles cases.jsonl --style verb_first > task.jsonl

Use an isolated HERMES_HOME for each config under comparison. This sends
openers (not manual titles) to the configured title provider. Use only data
appropriate for that provider. Each UTF-8 JSONL input row has an id, opener,
and expected (manual title). Set reply_excerpt only for held/completion-retry
cases that were actually titled with a reply. Keep input/output outside Git.
The last output row summarizes exact, first-word, and token-set overlap scores.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def score(title: str | None, expected: str) -> dict:
    got, want = words(title or ""), words(expected)
    overlap = set(got) & set(want)
    return {
        "exact": title == expected,
        "first_word": bool(got and want and got[0] == want[0]),
        "jaccard": len(overlap) / max(1, len(set(got) | set(want))),
    }


def load_cases(path: Path) -> list[dict]:
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not cases:
        raise ValueError("No cases")
    ids = set()
    for case in cases:
        if not isinstance(case, dict) or any(
            not isinstance(case.get(field), str) or not case[field].strip()
            for field in ("id", "opener", "expected")
        ) or not isinstance(case.get("reply_excerpt", ""), str):
            raise ValueError("Each case needs a nonempty id, opener, expected and optional reply_excerpt")
        if case["id"] in ids:
            raise ValueError("Duplicate case id")
        ids.add(case["id"])
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("--style", required=True, choices=("noun", "verb_first"))
    parser.add_argument("--timeout", type=float, default=20)
    args = parser.parse_args()
    try:
        cases = load_cases(args.cases)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    from agent import title_generator
    from hermes_cli.env_loader import load_hermes_dotenv

    load_hermes_dotenv()
    config = title_generator._title_config()
    if not config.get("model") or not config.get("provider") or config["provider"] == "auto":
        parser.error("Configure an explicit auxiliary.title_generation provider and model")

    rows = []
    for case in cases:
        title = title_generator.generate_title(
            case["opener"], title_style=args.style, timeout=args.timeout,
            reply_excerpt=case.get("reply_excerpt"),
        )
        row = {"id": case["id"], "title": title, "expected": case["expected"], **score(title, case["expected"])}
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    errors = sum(row["title"] is None for row in rows)
    print(json.dumps({"summary": {
        "style": args.style,
        "configured_model": config["model"],
        "total": len(rows),
        "unusable": errors,
        "abstained": sum(row["title"] == "" for row in rows),
        "exact": sum(row["exact"] for row in rows),
        "first_word": sum(row["first_word"] for row in rows),
        "mean_jaccard": sum(row["jaccard"] for row in rows) / len(rows),
    }}))
    return int(errors > 0)


if __name__ == "__main__":
    raise SystemExit(main())
