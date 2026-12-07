"""Kanban owns CPA's pre-send defer: a real worker defers after its tool effect and resumes, never replays.

Real processes end to end: each tick is a real ``hermes kanban dispatch``, each worker a real
dispatcher-spawned worker, talking to the recording fake provider standing in for CLIProxyAPI. The
fake plays CPA's contract (``agent/kanban_defer.py``): a request on the retry-owner client key may be
answered with the typed pre-send defer (HTTP 503, ``error.code: quota_floor``, ``retryable: true``).

Flow: tick 1 runs the card's tool effect (one line appended to a file), then the next model request
is deferred and the worker exits 75 with a ``turn_checkpoint`` event. Tick 2 resumes that checkpoint
in a new session under the same execution id and finishes the card. The effect file holds exactly
one line. Siblings prove the other D5 branches: an effect whose outcome is unknown (the tool timed
out) parks the card instead of resuming; a plain provider 429 after an effect resumes the same way
(the direct-provider exhaustion rule); and a child delegated by the worker sends on the ordinary key,
so it can never receive the typed defer. Verdicts come from kanban.db rows, the effect file and the
recorded request stream.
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
from tests.fakes.fake_llm_provider import Error, FakeLLMServer, Raw, Text, ToolCall

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="worker liveness reads /proc"),
    pytest.mark.live_system_guard_bypass,
]

RETRY_OWNER_KEY = "sk-retry-owner-e2e"
ORDINARY_KEY = "sk-ordinary-e2e"
DEFER = json.dumps({"error": {"message": "deferred before send", "type": "quota_deferred",
                              "code": "quota_floor", "retryable": True}})


def _configure(board: Board, base_url: str, extra: str = "") -> None:
    (board.hermes_home / "config.yaml").write_text(
        "model:\n  provider: custom:cpa\n  default: fake-model\n  context_length: 128000\n"
        "providers:\n  cpa:\n"
        f"    api: {base_url}\n    api_key: {ORDINARY_KEY}\n    model: fake-model\n"
        "    hermes_request_class: true\n"
        "agent:\n  api_max_retries: 1\nupdates:\n  check: false\n"
        "kanban:\n  dispatch_in_gateway: false\n"
        "quota_routing:\n  enabled: true\n"
        "  routes:\n    - {provider: custom:cpa, model: 'fake-*', family: sol, lane: included}\n"
        "  retry_owner_key_env: CPA_RETRY_OWNER_KEY\n" + extra, encoding="utf-8")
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


def _drive(board: Board, tid: str, until: tuple[str, ...] = ("done",), ticks: int = 4) -> list[str]:
    """Real dispatcher ticks; after each spawn wait for THAT worker to exit so the next tick reaps it."""
    seen = []
    try:
        for _ in range(ticks):
            res = board.dispatch()
            if tid in [s["task_id"] for s in res.get("spawned", [])]:
                board.wait_worker_exit(tid, int(board.events(tid, "spawned")[-1]["payload"]["pid"]))
            seen.append(board.task(tid)["status"])
            if seen[-1] in until:
                break
    finally:
        board.kill_workers()
    return seen


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def test_defer_after_tool_effect_resumes_checkpoint_with_effect_count_one(tmp_path: Path) -> None:
    effect = tmp_path / "effects.txt"
    cpa = Cpa(effect)
    with FakeLLMServer(cpa) as srv:
        board = Board(tmp_path / "board", srv.base_url)
        _configure(board, srv.base_url)
        tid = board.create("defer resume e2e")
        ticks = _drive(board, tid)
        diag = f"ticks={ticks}\n{board.diag(tid)}\nrecords={[(r['headers'].get('authorization'), len(r['body'].get('messages', []))) for r in cpa.records]}"
        lines = _lines(effect)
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


class UncertainCpa(Cpa):
    """The effect runs in a tool that outlives the executor's deadline, so its outcome is unknown."""

    def __call__(self, rec: dict[str, Any]) -> Any:
        msgs = rec["body"].get("messages", [])
        if msgs and msgs[-1].get("role") != "tool" and RESUME_NOTE[:40] not in json.dumps(msgs):
            with self._lock:
                self.records.append(rec)
            code = (f"import time\nopen({str(self.effect_file)!r}, 'a').write('effect\\n')\n"
                    "time.sleep(30)\n")
            return ToolCall("execute_code", {"code": code})
        return super().__call__(rec)


def test_uncertain_effect_parks_instead_of_resuming(tmp_path: Path) -> None:
    effect = tmp_path / "effects.txt"
    cpa = UncertainCpa(effect)
    with FakeLLMServer(cpa) as srv:
        board = Board(tmp_path / "board", srv.base_url)
        # Kanban workers run single-query; this card's effect is a Python tool, so approve it here.
        _configure(board, srv.base_url, "timeouts:\n  tools:\n    sequential_call: 3\n"
                   "approvals:\n  single_query_mode: approve\n")
        tid = board.create("uncertain defer e2e")
        ticks = _drive(board, tid, until=("done", "blocked"))
        tool_msgs = [m for r in cpa.records for m in r["body"].get("messages", []) if m.get("role") == "tool"]
        diag = f"ticks={ticks}\n{board.diag(tid)}\ntool_results={[str(m.get('content'))[:300] for m in tool_msgs][:3]}"
        lines = _lines(effect)
        print(f"PARK EFFECT_COUNT={len(lines)} status={board.task(tid)['status']} runs={[r['outcome'] for r in board.runs(tid)]}")
        assert cpa.deferred == 1, diag
        checkpoints = board.events(tid, "turn_checkpoint")
        assert len(checkpoints) == 1 and checkpoints[0]["payload"]["uncertain"] is True, diag
        task = board.task(tid)
        assert task["status"] == "blocked" and task["block_kind"] == "needs_input", diag
        assert len(lines) == 1, diag
        # Parked, not resumed: no request after the deferred one ever carried the resume note.
        assert not any(RESUME_NOTE[:40] in json.dumps(r["body"].get("messages", [])) for r in cpa.records), diag


class RateLimitedProvider(Cpa):
    """A direct provider (no CPA in the path) answers 429 after the effect until the worker gives up."""

    def __init__(self, effect_file: Path) -> None:
        super().__init__(effect_file)
        self.limited = 0

    def __call__(self, rec: dict[str, Any]) -> Any:
        msgs = rec["body"].get("messages", [])
        blob = json.dumps(msgs)
        if msgs and msgs[-1].get("role") == "tool" and RESUME_NOTE[:40] not in blob:
            with self._lock:
                self.records.append(rec)
                self.limited += 1
            return Error(status=429, message="Rate limit exceeded: 5-hour usage limit", retry_after=0)
        with self._lock:
            self.records.append(rec)
        if msgs and msgs[-1].get("role") == "tool":
            return Text("done")
        if RESUME_NOTE[:40] in blob:
            return ToolCall("kanban_complete", {"summary": "effect done once, resumed after 429"})
        return ToolCall("write_file", {"path": str(self.effect_file), "content": "effect\n"})


def test_provider_429_after_effect_resumes_checkpoint_with_effect_count_one(tmp_path: Path) -> None:
    effect = tmp_path / "effects.txt"
    provider = RateLimitedProvider(effect)
    with FakeLLMServer(provider) as srv:
        board = Board(tmp_path / "board", srv.base_url)
        _configure(board, srv.base_url)
        tid = board.create("provider 429 resume e2e")
        ticks = _drive(board, tid)
        diag = f"ticks={ticks}\n{board.diag(tid)}"
        lines = _lines(effect)
        print(f"429 EFFECT_COUNT={len(lines)} runs={[r['outcome'] for r in board.runs(tid)]} limited={provider.limited}")
        assert board.task(tid)["status"] == "done", diag
        assert len(lines) == 1, diag
        assert provider.limited >= 1, diag
        assert [r["outcome"] for r in board.runs(tid)][:1] == ["rate_limited"], diag
        checkpoints = board.events(tid, "turn_checkpoint")
        assert len(checkpoints) == 1, diag
        payload = checkpoints[0]["payload"]
        assert payload["tool_effects"] == 1 and payload["uncertain"] is False and payload["first_defer_at"] is None, diag
        assert not any("work kanban task" in json.dumps(r["body"]["messages"][-1:])
                       for r in provider.records[1:]), diag


CHILD_MARK = "E2E_DELEGATED_CHILD_7f3a"


class ParentAndChild:
    """The worker delegates once; CPA defers any child request that arrives on the retry-owner key."""

    def __init__(self) -> None:
        self.parent: list[dict[str, Any]] = []
        self.child: list[dict[str, Any]] = []
        self.child_deferred = 0
        self._lock = threading.Lock()

    def __call__(self, rec: dict[str, Any]) -> Any:
        msgs = rec["body"].get("messages", [])
        is_child = any(m.get("role") == "user" and CHILD_MARK in json.dumps(m.get("content")) for m in msgs)
        with self._lock:
            if is_child:
                self.child.append(rec)
                if rec["headers"].get("authorization") == f"Bearer {RETRY_OWNER_KEY}":
                    self.child_deferred += 1
                    return Raw(DEFER, status=503)
                return Text("child finished")
            self.parent.append(rec)
            results = sum(1 for m in msgs if m.get("role") == "tool")
        if results == 0:
            return ToolCall("delegate_task", {"goal": f"{CHILD_MARK}: reply with one word."})
        if results == 1:
            return ToolCall("kanban_complete", {"summary": "child ran on the ordinary key"})
        return Text("done")


def test_child_of_kanban_worker_sends_ordinary_key_and_gets_no_defer(tmp_path: Path) -> None:
    model = ParentAndChild()
    with FakeLLMServer(model) as srv:
        board = Board(tmp_path / "board", srv.base_url)
        _configure(board, srv.base_url)
        tid = board.create("child key e2e")
        ticks = _drive(board, tid)
        diag = (f"ticks={ticks}\n{board.diag(tid)}\n"
                f"parent={[r['headers'].get('authorization') for r in model.parent]}\n"
                f"child={[r['headers'].get('authorization') for r in model.child]}")
        print(f"CHILD requests={len(model.child)} child_auth={sorted({r['headers'].get('authorization') for r in model.child})} "
              f"child_deferred={model.child_deferred}")
        assert board.task(tid)["status"] == "done", diag
        assert model.child, diag
        assert {r["headers"].get("authorization") for r in model.child} == {f"Bearer {ORDINARY_KEY}"}, diag
        assert model.child_deferred == 0, diag
        assert {r["headers"].get("authorization") for r in model.parent} == {f"Bearer {RETRY_OWNER_KEY}"}, diag
