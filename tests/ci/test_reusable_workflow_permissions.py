"""A called workflow may not request more token scope than its caller grants.

GitHub validates this before any job starts: a reusable workflow asking for
``actions: read`` under a caller that only grants ``contents: read`` turns the
whole caller run into a ``startup_failure`` with no jobs and no logs.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
_LEVEL = {"none": 0, "read": 1, "write": 2}


def _load(path: Path) -> dict:
    return YAML(typ="safe").load(path.read_text(encoding="utf-8")) or {}


def _scopes(block: object) -> dict[str, int] | None:
    """Normalize a ``permissions:`` value. ``None`` means not set (inherit)."""
    if block is None:
        return None
    if block == "read-all":
        return {"*": _LEVEL["read"]}
    if block == "write-all":
        return {"*": _LEVEL["write"]}
    assert isinstance(block, dict), f"unexpected permissions value {block!r}"
    return {scope: _LEVEL[level] for scope, level in block.items()}


def _granted(grant: dict[str, int], scope: str) -> int:
    return grant.get(scope, grant.get("*", 0))


def _requested(called: dict) -> dict[str, int]:
    wanted: dict[str, int] = {}
    blocks = [called.get("permissions")]
    blocks += [job.get("permissions") for job in (called.get("jobs") or {}).values()]
    for block in blocks:
        for scope, level in (_scopes(block) or {}).items():
            wanted[scope] = max(wanted.get(scope, 0), level)
    return wanted


def _local_calls() -> list[tuple[str, str, dict, dict]]:
    calls = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        doc = _load(path)
        for name, job in (doc.get("jobs") or {}).items():
            uses = job.get("uses") or ""
            if uses.startswith("./.github/workflows/"):
                calls.append((f"{path.name}:{name}", uses, doc, job))
    return calls


CALLS = _local_calls()


def test_repository_has_local_reusable_calls():
    assert any(call_id.startswith("nightly.yml:") for call_id, *_ in CALLS)


@pytest.mark.parametrize(("call_id", "uses", "caller", "job"), CALLS, ids=[c[0] for c in CALLS])
def test_called_workflow_stays_within_caller_grant(call_id, uses, caller, job):
    declared = _scopes(job.get("permissions"))
    if declared is None:
        declared = _scopes(caller.get("permissions"))
    if declared is None:
        pytest.skip("caller inherits the repository default token scope")
        return
    grant = declared
    called = _load(ROOT / uses.removeprefix("./"))
    over = {
        scope: level
        for scope, level in _requested(called).items()
        if level > _granted(grant, scope)
    }
    assert not over, f"{call_id} calls {uses}, which requests {over} beyond the caller's grant {grant}"
