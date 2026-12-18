"""Background wake turns and the model fallback notice (#137738).

A wake turn (no user message: a finished process, a plugin's scheduled check) shows no switch
notice, since most end silent and an outage would post one per wake. A hidden switch is never an
undisclosed one: when the fallback is still serving the next turn the user sends, that turn
announces it before it runs. Driven through real ``run_conversation`` turns against a loopback
provider whose primary model answers 429 or 402. Rate limits can keep the fallback across
turns; billing refusals are lane-scoped and do not create a model-wide cooldown.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from run_agent import AIAgent

WAKE = "internal_notification"


class _Provider(BaseHTTPRequestHandler):
    primary_status = 402

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if body.get("model") == "primary-model":
            if self.primary_status == 429:
                error = {"message": "Rate limit reached", "type": "rate_limit_error", "code": "rate_limit_exceeded"}
            else:
                error = {"message": "Insufficient credits", "type": "billing_error", "code": "insufficient_quota"}
            data = json.dumps({"error": error}).encode()
            self.send_response(self.primary_status)
            if self.primary_status == 429:
                # Exercise a real cooldown that cannot expire between requests on a busy CI host.
                self.send_header("Retry-After", "300")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        chunks = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
        data = b"".join(b"data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 0,
                                                "model": body.get("model"), **c}).encode() + b"\n\n"
                        for c in chunks) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def agent_and_notices(request):
    class Provider(_Provider):
        primary_status = getattr(request, "param", 402)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/v1"
    shown = []
    agent = AIAgent(
        model="primary-model", provider="custom", base_url=url, api_key="k", api_mode="chat_completions",
        fallback_model={"provider": "custom", "model": "backup-model", "base_url": url, "api_key": "k",
                        "api_mode": "chat_completions"},
        enabled_toolsets=[], quiet_mode=True, skip_context_files=True, skip_memory=True,
        status_callback=lambda kind, text: shown.append(str(text)),
    )
    agent.compression_enabled = False
    yield agent, shown
    server.shutdown()
    server.server_close()


def _turn(agent, shown, kind=None):
    shown.clear()
    kwargs = {"persist_user_display_kind": kind} if kind else {}
    result = agent.run_conversation("check in", conversation_history=[], **kwargs)
    assert result.get("final_response") == "ok"
    # A switch line names the backup it now uses (the fork's shared-outage wording, "<primary> is
    # rate-limited ...; using <backup> via <provider>", or the generic "Model fallback" one).
    return [line for line in shown if "using backup-model" in line or "Primary model restored" in line]


@pytest.mark.parametrize("agent_and_notices", [429], indirect=True)
def test_wake_turns_stay_quiet_and_the_next_user_turn_discloses_the_fallback(agent_and_notices):
    agent, shown = agent_and_notices
    assert _turn(agent, shown, WAKE) == []
    assert _turn(agent, shown, WAKE) == []
    # The rate-limit cooldown keeps the backup serving: the user's turn is told before it runs, once.
    notices = _turn(agent, shown)
    assert len(notices) == 1 and "backup-model" in notices[0] and "Rate limit reached" in notices[0]
    assert _turn(agent, shown) == []


@pytest.mark.parametrize("agent_and_notices", [429], indirect=True)
def test_wake_turn_after_cooldown_posts_no_restore_or_switch_chatter(agent_and_notices):
    agent, shown = agent_and_notices
    assert _turn(agent, shown, WAKE) == []
    assert agent._rate_limited_until > 0
    agent._rate_limited_until = 0
    assert _turn(agent, shown, WAKE) == []
    assert agent._rate_limited_until > 0  # the quiet turn retried the still-failing primary
    agent._rate_limited_until = 0
    notices = _turn(agent, shown)
    assert len(notices) == 1 and "backup-model" in notices[0] and "Rate limit reached" in notices[0]


def test_wake_turn_retrying_a_billing_refusal_posts_no_restore_or_switch_chatter(agent_and_notices):
    agent, shown = agent_and_notices
    assert _turn(agent, shown, WAKE) == []
    assert getattr(agent, "_rate_limited_until", 0) == 0  # billing must not arm a model-wide cooldown
    assert _turn(agent, shown, WAKE) == []
    # A user turn retrying the primary sees the switch it causes, and no restore line for a switch
    # it never saw.
    notices = _turn(agent, shown)
    assert len(notices) == 1 and notices[0].startswith("⚠️ ") and "primary-model" in notices[0]
    assert "Insufficient credits" in notices[0]
    assert "Primary model restored" not in notices[0]
