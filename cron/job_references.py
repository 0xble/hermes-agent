"""Find enabled cron jobs whose prompt still points at another job.

A prompt can name a sibling by id (``read weekly job 84e6cb4c585a from jobs.json``) or by
backticked name. Removing that sibling, even a paused one, leaves the prompt pointing at nothing
and the referencing run aborts. ``cronjob remove`` consults this before deleting.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional


def referencing_jobs(target: dict[str, Any], jobs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Enabled jobs other than *target* whose prompt names its id or its backticked name."""
    target_id = str(target.get("id") or "")
    if not target_id:
        return []
    needles = [re.compile(rf"(?<![0-9A-Za-z]){re.escape(target_id)}(?![0-9A-Za-z])")]
    name = str(target.get("name") or "").strip()
    if name and name != target_id:
        needles.append(re.compile(rf"`{re.escape(name)}`"))
    found = []
    for job in jobs:
        if job.get("id") == target_id or job.get("enabled") is False:
            continue
        prompt = str(job.get("prompt") or "")
        if any(needle.search(prompt) for needle in needles):
            found.append(job)
    return found


def removal_refusal(target: dict[str, Any], jobs: Iterable[dict[str, Any]]) -> Optional[str]:
    """Refusal text when enabled jobs still reference *target*, else None."""
    refs = referencing_jobs(target, jobs)
    if not refs:
        return None
    listed = ", ".join(f"{j.get('name') or j.get('id')} ({j.get('id')})" for j in refs[:5])
    more = f" and {len(refs) - 5} more" if len(refs) > 5 else ""
    return (f"Refused: cron job '{target.get('name')}' ({target.get('id')}) is still referenced by the "
            f"prompt of enabled job(s): {listed}{more}. Removing it would leave that prompt pointing "
            f"at nothing. Edit those prompts first, or retry with allow_referenced=true "
            f"(CLI: --allow-referenced) if the dangling reference is intended.")
