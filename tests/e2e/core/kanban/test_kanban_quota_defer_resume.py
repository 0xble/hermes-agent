"""Kanban owns CPA's pre-send defer: a real worker defers after its tool effect and resumes, never replays.

Real processes end to end: each tick is a real ``hermes kanban dispatch``, each worker a real
dispatcher-spawned worker, talking to the recording fake provider standing in for CLIProxyAPI. The
fake plays CPA's contract (``agent/kanban_defer.py``): a request on the retry-owner client key may be
answered with the typed pre-send defer (HTTP 503, ``error.code: quota_floor``, ``retryable: true``).

Flow: tick 1 runs the card's tool effect (one line appended to a file), then the next model request
is deferred and the worker exits 75 with a ``turn_checkpoint`` event. Tick 2 resumes that checkpoint
in a new session under the same execution id and finishes the card. The effect file holds exactly
one line. Verdicts come from kanban.db rows, the effect file and the recorded request stream.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from agent.kanban_defer import RESUME_NOTE
from tests.e2e.core.kanban._helpers import Board
from tests.fakes.fake_llm_provider import FakeLLMServer, Raw, Text, ToolCall

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="worker liveness reads /proc"),
    pytest.mark.live_system_guard_bypass,
]

RETRY_OWNER_KEY = "sk-retry-owner-e2e"
ORDINARY_KEY = "sk-ordinary-e2e"
DEFER = json.dumps({"error": {"message": "deferred before send", "type": "quota_deferred",
                              "code": "quota_floor", "retryable": True}})


def _configure(board: Board, base_url: str) -> None:
    (board.hermes_home / "config.yaml").write_text(
        "model:\n  provider: custom:cpa\n  default: fake-model\n  context_length: 128000\n"
        "providers:\n  cpa:\n"
        f"    api: {base_url}\n    api_key: {ORDINARY_KEY}\n    model: fake-model\n"
        "    hermes_request_class: true\n"
        "agent:\n  api_max_retries: 1\nupdates:\n  check: false\n"
        "kanban:\n  dispatch_in_gateway: false\n"
        "quota_routing:\n  enabled: true\n"
        "  routes:\n    - {provider: custom:cpa, model: 'fake-*', family: sol, lane: included}\n"
        "  retry_owner_key_env: CPA_RETRY_OWNER_KEY\n", encoding="utf-8")
    (board.hermes_home / ".env").write_text(
        f"OPENAI_API_KEY=sk-fake-e2e\nCPA_RETRY_OWNER_KEY={RETRY_OWNER_KEY}\n", encoding="utf-8")


class Cpa:
    """Scripted CPA: the first request after the tool effect is deferred, once."""

    def __init__(self, effect_file: Path) -> None:
        self.effect_file = effect_file
        self.records: list[dict[str, Any]] = []
        self.deferred = 0
        self._lock = threading.Lock()

    def __call__(self, rec: dict[str, Any]) -> Any:
        msgs = rec["body"].get("messages", [])
        with self._lock:
            self.records.append(rec)
            blob = json.dumps(msgs)
            if msgs and msgs[-1].get("role") == "tool":
                if self.deferred == 0:
                    self.deferred += 1
                    return Raw(DEFER, status=503)
                return Text("done")
            if RESUME_NOTE[:40] in blob:
                return ToolCall("kanban_complete", {"summary": "effect done once, resumed after defer"})
            return ToolCall("write_file", {"path": str(self.effect_file), "content": "effect\n"})


def test_defer_after_tool_effect_resumes_checkpoint_with_effect_count_one(tmp_path: Path) -> None:
    effect = tmp_path / "effects.txt"
    cpa = Cpa(effect)
    with FakeLLMServer(cpa) as srv:
        board = Board(tmp_path / "board", srv.base_url)
        _configure(board, srv.base_url)
        tid = board.create("defer resume e2e")
        ticks = []
        try:
            for _ in range(4):
                res = board.dispatch()
                if tid in [s["task_id"] for s in res.get("spawned", [])]:
                    board.wait_worker_exit(tid, int(board.events(tid, "spawned")[-1]["payload"]["pid"]))
                ticks.append(board.task(tid)["status"])
                if ticks[-1] == "done":
                    break
        finally:
            board.kill_workers()
        diag = f"ticks={ticks}\n{board.diag(tid)}\nrecords={[(r['headers'].get('authorization'), len(r['body'].get('messages', []))) for r in cpa.records]}"
        lines = effect.read_text().splitlines() if effect.exists() else []
        print(f"EFFECT_COUNT={len(lines)} runs={[r['outcome'] for r in board.runs(tid)]} deferred={cpa.deferred}")
        assert board.task(tid)["status"] == "done", diag
        assert len(lines) == 1, diag
        assert cpa.deferred == 1, diag
        assert [r["outcome"] for r in board.runs(tid)][:1] == ["rate_limited"], diag
        checkpoints = board.events(tid, "turn_checkpoint")
        assert len(checkpoints) == 1 and checkpoints[0]["payload"]["tool_effects"] == 1, diag
        assert checkpoints[0]["payload"]["uncertain"] is False, diag
        # Every worker request rode the retry-owner key with one execution id across both claims.
        auths = {r["headers"].get("authorization") for r in cpa.records}
        assert auths == {f"Bearer {RETRY_OWNER_KEY}"}, diag
        ids = {r["headers"].get("x-hermes-execution-id") for r in cpa.records}
        assert len(ids) == 1 and None not in ids, diag
        # The resumed claim never re-sent the card prompt as a new user turn.
        assert not any("work kanban task" in json.dumps(r["body"]["messages"][-1:]) for r in cpa.records[2:]), diag
