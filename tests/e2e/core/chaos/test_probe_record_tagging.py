"""The chaos oracle's ``fault_calls()`` must never count the PROBE turn's in-flight request.

``FakeLLMServer`` appends a request to ``srv.requests`` before the responder runs, and the
responder never returns for a ``Hang``. The probe flag therefore has to be on the record
before it is appended, or a reader sees a recorded-but-unclassified probe request.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

from tests.e2e.core.chaos.test_agent_turn_liveness import BY_ID, Run
from tests.fakes.fake_llm_provider import Text

_TOOLS = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]


def _post(run: Run, text: str) -> None:
    body = {"model": "m", "tools": _TOOLS, "messages": [{"role": "user", "content": text}]}
    req = urllib.request.Request(
        f"{run.srv.base_url}/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()


def test_inflight_probe_request_is_never_a_fault_call(tmp_path: Path) -> None:
    run = Run(BY_ID["tool_loop_hits_turn_budget"], tmp_path)
    release = threading.Event()
    in_responder = threading.Event()

    def blocking_responder(record):
        in_responder.set()
        release.wait(10)
        return Text("ok")

    run.srv._responder = blocking_responder  # the probe request is held in flight
    run.srv.start()
    try:
        probe = threading.Thread(target=_post, args=(run, run.probe_msg), daemon=True)
        probe.start()
        assert in_responder.wait(10)
        assert [r["kind"] for r in run.srv.requests] == ["main"]
        assert run.fault_calls() == 0, "an in-flight probe request was counted as a fault call"
        assert len(run.probe_requests()) == 1

        release.set()
        probe.join(10)
        fault = threading.Thread(target=_post, args=(run, run.fault_msg), daemon=True)
        fault.start()
        fault.join(10)
        deadline = time.monotonic() + 5
        while run.fault_calls() < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert run.fault_calls() == 1
    finally:
        release.set()
        run.srv.stop()
