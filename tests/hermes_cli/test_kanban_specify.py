"""Tests for the specifier module + `hermes kanban specify` CLI surface.

The auxiliary LLM client is mocked — these tests don't hit any network or
real provider. They exercise the prompt plumbing, response parsing, DB
writes, and CLI flag surface.
"""

from __future__ import annotations

import argparse
import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban as kanban_cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_specify as spec


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    """Build a minimal object shaped like an OpenAI chat.completions result.

    The specifier only reads ``resp.choices[0].message.content``, so we
    avoid importing the openai SDK and build the tree with MagicMock.
    """
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    """Patch call_llm at its source module — specify_task now routes through
    it (#35566) instead of building a raw client. Returns (patcher, mock) so
    callers can still assert on the call.
    """
    mock_fn = MagicMock(return_value=_fake_aux_response(content))
    return patch("agent.auxiliary_client.call_llm", mock_fn), mock_fn


# ---------------------------------------------------------------------------
# JSON extraction helpers
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# specify_task (module-level entry point)
# ---------------------------------------------------------------------------

def test_specify_task_happy_path(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", triage=True)

    content = jsonlib.dumps({
        "title": "Refined rough",
        "body": "**Goal**\nA concrete goal.",
    })
    p, _ = _patch_aux_client(content)
    with p:
        outcome = spec.specify_task(tid, author="ace")

    assert outcome.ok is True
    assert outcome.task_id == tid
    assert outcome.new_title == "Refined rough"

    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    # Parent-free → recompute_ready promotes to ready.
    assert task.status == "ready"
    assert task.title == "Refined rough"
    assert "**Goal**" in (task.body or "")




_CONTRACT_BODY = (
    "Fix it.\nDone when: export runs green\nProof: link to the run\n"
    "Workspace project: ~/Workspace/projects/hermes-kanban"
)


def _specified_body(old_body, reply_body):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=old_body, triage=True)
    p, _ = _patch_aux_client(jsonlib.dumps({"title": "Refined", "body": reply_body}))
    with p:
        assert spec.specify_task(tid, author="ace").ok
    with kbc.connect() as conn:
        return kb.get_task(conn, tid).body


def test_specify_restores_contract_lines_the_reply_buried_in_checklist(kanban_home):
    body = _specified_body(
        _CONTRACT_BODY,
        "**Goal**\nx\n**Acceptance criteria**\n- [ ] Done when: export runs green\n- [ ] Proof: link to the run",
    )
    lines = body.splitlines()
    assert "Done when: export runs green" in lines
    assert "Proof: link to the run" in lines
    assert "Workspace project: ~/Workspace/projects/hermes-kanban" in lines


def test_specify_does_not_duplicate_contract_lines_the_reply_kept(kanban_home):
    reply = "**Goal**\nx\n\n" + _CONTRACT_BODY.split("\n", 1)[1]
    body = _specified_body(_CONTRACT_BODY, reply)
    assert body == reply


def test_specify_leaves_body_alone_when_original_has_no_contract(kanban_home):
    assert _specified_body("rough idea", "**Goal**\nx") == "**Goal**\nx"


def test_specifier_prompt_requires_plain_contract_lines():
    assert "Done when:" in spec._SYSTEM_PROMPT and "verbatim" in spec._SYSTEM_PROMPT


# ---------------------------------------------------------------------------
# CLI wiring — argparse + _cmd_specify
# ---------------------------------------------------------------------------

def _run_cli(*argv: str) -> int:
    """Invoke the `hermes kanban …` argparse surface directly."""
    root = argparse.ArgumentParser()
    subp = root.add_subparsers(dest="cmd")
    kanban_cli.build_parser(subp)
    ns = root.parse_args(["kanban", *argv])
    return kanban_cli.kanban_command(ns)




_APPROVALS = (
    '**Approval and amendments (binding)**\n'
    '> "Do the export, but do not publish it."\n\n'
    '- Parent amendment: use the staged dataset.\n'
    '  - Do not write to the source rows.'
)


def test_cli_specify_preserves_contract_and_binding_approval(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="rough", triage=True,
            body="Context from the original card.\n\n" + "x" * 4100
            + "\n\n" + _APPROVALS + "\n\n" + _CONTRACT_BODY.split("\n", 1)[1],
        )
    reply = "**Goal**\nExport the staged dataset for inspection."
    p, _ = _patch_aux_client(jsonlib.dumps({"title": "Export staged data", "body": reply}))
    with p:
        assert _run_cli("specify", tid, "--json") == 0

    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None and task.body is not None
    assert task.status == "ready"
    assert task.title == "Export staged data"
    assert task.body.startswith(reply + "\n\n")
    assert _APPROVALS in task.body
    for line in _CONTRACT_BODY.splitlines()[1:]:
        assert task.body.splitlines().count(line) == 1


@pytest.mark.parametrize("replacement", [
    "Proof: an unverified assertion",
    "Workspace project: ~/Workspace/projects/other",
    "## Approval\n> Publish the export.",
    "Parent amendment: write to the source rows.",
])
def test_specify_keeps_original_body_when_reply_conflicts_with_contract(kanban_home, replacement):
    original = _CONTRACT_BODY + "\n\n" + _APPROVALS
    reply = "**Goal**\nExport the staged dataset.\n\n" + replacement
    assert _specified_body(original, reply) == original


def test_specify_preserves_nested_amendment_and_ignores_fenced_examples(kanban_home):
    approval = '## User approval\n> "Use staging only."\n\n### Amendment\nDo not publish.'
    reply = "**Goal**\nUse staging.\n\n```text\nProof: example only\n```"
    result = _specified_body(_CONTRACT_BODY + "\n\n" + approval + "\n\n## Notes\nDraft", reply)
    assert result is not None
    assert result.startswith(reply + "\n\n")
    assert approval in result
    assert "## Notes" not in result
    assert "Proof: link to the run" in result.splitlines()


def test_specify_does_not_overwrite_an_amendment_added_during_generation(kanban_home, monkeypatch):
    amended = _CONTRACT_BODY + "\n\n" + _APPROVALS
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough", body=_CONTRACT_BODY, triage=True)

    def reply(*args, **kwargs):
        with kbc.connect() as conn:
            kb.edit_task(conn, tid, body=amended)
        return '{"title": "Refined", "body": "New goal"}', ""

    monkeypatch.setattr(spec, "_call_aux", reply)
    outcome = spec.specify_task(tid)
    assert not outcome.ok
    assert "changed" in outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.body == amended
    assert task.status == "triage"


def test_cli_specify_tenant_filter(kanban_home, capsys):
    with kbc.connect() as conn:
        outside = kb.create_task(conn, title="outside", triage=True)
        inside = kb.create_task(
            conn, title="inside", triage=True, tenant="proj-a",
        )

    content = jsonlib.dumps({"title": "spec", "body": "body"})
    p, _ = _patch_aux_client(content)
    with p:
        rc = _run_cli("specify", "--all", "--tenant", "proj-a", "--json")
    assert rc == 0
    lines = [
        jsonlib.loads(l)
        for l in capsys.readouterr().out.strip().splitlines()
        if l
    ]
    ids = {row["task_id"] for row in lines}
    assert ids == {inside}

    # The outside task stays in triage.
    with kbc.connect() as conn:
        assert kb.get_task(conn, outside).status == "triage"
        # The inside task was promoted.
        assert kb.get_task(conn, inside).status in {"todo", "ready"}


