"""Heartbeat and /loop wakeups may end with a bare ``[SILENT]`` on a no-change tick.

The gateway suppresses that marker on machinery turns. The TUI/Desktop completion path and the
interactive CLI must hide it on wakeup turns too, while ordinary turns, failed turns and prose that
merely mentions the marker stay visible.
"""

import contextlib
import queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import tui_gateway.server as srv
from hermes_cli.cli_chat_turn_mixin import CLIChatTurnMixin
from hermes_cli.heartbeat import HEARTBEAT_PROMPT_TEMPLATE
from hermes_cli.goals import CONTINUATION_PROMPT_TEMPLATE, GOAL_GATE_FAILED_PREFIX
from hermes_cli.loops import WAKEUP_PROMPT_TEMPLATE, WAKEUP_PROMPT_WITH_UNTIL_TEMPLATE, is_quiet_wakeup_prompt

LOOP_WAKEUP = WAKEUP_PROMPT_TEMPLATE.format(tick=2, cadence=" · every 5m", prompt="check the queue")
HEARTBEAT = HEARTBEAT_PROMPT_TEMPLATE.format(interval="30m", prompt="check the queue")


def test_wakeup_prompts_are_recognized_and_user_text_is_not():
    assert is_quiet_wakeup_prompt(LOOP_WAKEUP)
    assert is_quiet_wakeup_prompt(WAKEUP_PROMPT_WITH_UNTIL_TEMPLATE.format(
        tick=2, cadence=" · every 5m", prompt="check the queue", until="the queue is empty"))
    assert is_quiet_wakeup_prompt(HEARTBEAT)
    assert is_quiet_wakeup_prompt(CONTINUATION_PROMPT_TEMPLATE.format(goal="check the queue"))
    assert not is_quiet_wakeup_prompt(GOAL_GATE_FAILED_PREFIX + " check the queue")
    assert not is_quiet_wakeup_prompt("check the queue")
    assert not is_quiet_wakeup_prompt(None)


# -- TUI / Desktop completion ------------------------------------------------------------------


def _turn(result, prompt_text):
    return SimpleNamespace(
        result=result, agent=SimpleNamespace(_session_title_hint="Scratch"), terminal_callback=None,
        receipt_committed=True, receipt_attempted=False, marker_key="", error_retained=False,
        error_detail="", prompt_text=prompt_text,
    )


def test_tui_completion_hides_bare_marker_only_on_successful_wakeup_turns(monkeypatch):
    monkeypatch.setattr(srv, "_get_usage", lambda _agent: {})
    monkeypatch.setattr(srv, "render_message", lambda _text, _cols: None)
    monkeypatch.setattr(srv, "_clear_inflight_turn", lambda _session: None)
    monkeypatch.setattr(srv, "_session_live_title", lambda _s, _k: "Scratch")
    session = {"pending_title": None, "session_key": "k", "history_lock": contextlib.nullcontext(),
               "agent": SimpleNamespace(_session_title_hint="Scratch")}

    for prompt in (LOOP_WAKEUP, HEARTBEAT):
        payload, raw, status = srv._complete_turn_payload(
            session, _turn({"final_response": "[SILENT]"}, prompt), None, 80)
        # Rendered text is empty; the raw reply still reaches the /loop hook (backoff, judge skip).
        assert (status, payload["text"], raw) == ("complete", "", "[SILENT]")

    changed = "Queue depth changed to 2."
    payload, _, _ = srv._complete_turn_payload(session, _turn({"final_response": changed}, LOOP_WAKEUP), None, 80)
    assert payload["text"] == changed

    failed = {"final_response": "[SILENT]", "error": "provider failed", "failed": True}
    payload, _, status = srv._complete_turn_payload(session, _turn(failed, LOOP_WAKEUP), None, 80)
    assert (status, payload["text"]) == ("error", "[SILENT]")

    # A typed message is not a wakeup: its bare marker stays visible.
    payload, _, _ = srv._complete_turn_payload(
        session, _turn({"final_response": "[SILENT]"}, "check the queue"), None, 80)
    assert payload["text"] == "[SILENT]"


def test_tui_wakeup_stream_never_shows_the_marker(monkeypatch):
    events = []
    monkeypatch.setattr(srv, "_emit", lambda event, _sid, payload=None: events.append((event, payload)))
    monkeypatch.setattr(srv, "_load_interim_assistant_messages", lambda: False)
    monkeypatch.setattr(srv, "_start_usage_ticker", lambda _sid, _agent: (
        SimpleNamespace(set=lambda: None), SimpleNamespace(join=lambda: None)))
    monkeypatch.setattr(srv, "_session_live_title", lambda _s, _k: "Scratch")

    def _run(prompt, final, chunks):
        events.clear()

        def run_conversation(_message, **kwargs):
            for chunk in chunks:
                kwargs["stream_callback"](chunk)
            return {"final_response": final}

        agent = SimpleNamespace(_session_title_hint="Scratch", run_conversation=run_conversation)
        session = {"pending_title": None, "session_key": "k", "history_lock": contextlib.nullcontext(), "agent": agent}
        st = srv._TurnRun(agent=agent, one_turn_restore=None, terminal_callback=None, receipt_committed=True)
        srv._invoke_agent("sid", session, st, prompt, prompt, None, [], None, None)
        return [p["text"] for e, p in events if e == "message.delta"]

    assert _run(LOOP_WAKEUP, "[SILENT]", ["[SIL", "ENT]"]) == []
    assert "".join(_run(LOOP_WAKEUP, "Queue is 2.", ["Queue", " is 2."])) == "Queue is 2."
    # Ordinary turns stream unchanged.
    assert _run("check the queue", "[SILENT]", ["[SIL", "ENT]"]) == ["[SIL", "ENT]"]
    # Commentary before a tool call, then a bare marker: the hold re-arms at the tool-round break
    # ("\n\n" opens the next segment), so the marker never streams.
    assert "".join(_run(LOOP_WAKEUP, "[SILENT]", ["Checking the queue.", "\n\n[SILENT]"])) == "Checking the queue."
    assert "".join(_run(LOOP_WAKEUP, "[SILENT]", ["Checking the queue.", "\n\n[SIL", "ENT]"])) == "Checking the queue."
    # A held prefix followed by a new segment was content after all, and a real reply still streams.
    assert "".join(_run(LOOP_WAKEUP, "Done.", ["NO", "\n\nDone."])) == "NO\n\nDone."
    assert "".join(_run(LOOP_WAKEUP, "Queue is 2.", ["Checking.", "\n\nQueue is 2."])) == "Checking.\n\nQueue is 2."


def test_tui_forwards_user_origin_only_for_identified_user_turns(monkeypatch):
    from tui_gateway.prompt_turn import _TurnRun

    # The server installs this function with its shared handler globals.
    invoke_agent = getattr(srv, "_invoke_agent")

    monkeypatch.setattr(srv, "_emit", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "_load_interim_assistant_messages", lambda: False)
    monkeypatch.setattr(srv, "_start_usage_ticker", lambda _sid, _agent: (
        SimpleNamespace(set=lambda: None), SimpleNamespace(join=lambda: None)))
    seen = []

    def run_conversation(_message, *, turn_origin="unknown", **kwargs):
        seen.append(turn_origin)
        return {"final_response": "ok"}

    agent = SimpleNamespace(run_conversation=run_conversation)
    session = {"session_key": "k", "history_lock": contextlib.nullcontext(), "agent": agent}
    for user_turn, origin in ((True, "user"), (False, "goal_loop")):
        st = _TurnRun(agent=agent, one_turn_restore=None, terminal_callback=None, receipt_committed=True)
        invoke_agent("sid", session, st, LOOP_WAKEUP, LOOP_WAKEUP, None, [], None, None,
                     user_turn=user_turn, turn_origin=origin)
    assert seen == ["user", "goal_loop"]


def test_tui_voice_fallback_speaks_delivered_text_not_the_marker(monkeypatch):
    spoken = []
    monkeypatch.setattr(srv, "_voice_tts_enabled", lambda: True)
    monkeypatch.setattr(srv, "_speak_text_with_barge", spoken.append)
    monkeypatch.setattr(srv, "threading", SimpleNamespace(
        Thread=lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args))))
    session = {"session_key": "", "pending_title": None}

    def _after(prompt, raw):
        spoken.clear()
        srv._after_complete_turn("sid", session, SimpleNamespace(tts_queue=None, prompt_text=prompt), raw)
        return spoken[:]

    assert _after(LOOP_WAKEUP, "[SILENT]") == []
    assert _after(HEARTBEAT, "NO_REPLY") == []
    assert _after(LOOP_WAKEUP, "Queue is 2.") == ["Queue is 2."]
    assert _after("check the queue", "[SILENT]") == ["[SILENT]"]


# -- interactive CLI ---------------------------------------------------------------------------


def _cli_stub(monkeypatch, *, quiet):
    from cli import HermesCLI
    import cli as climod

    cli = HermesCLI.__new__(HermesCLI)
    cli.show_reasoning = False
    cli.final_response_markdown = "raw"
    cli.show_timestamps = False
    cli._quiet_wakeup_turn = quiet
    cli._reset_stream_state()
    emitted = []
    monkeypatch.setattr(climod, "_cprint", lambda s: emitted.append(s))
    monkeypatch.setattr(climod, "_terminal_width_for_streaming", lambda: 74)
    monkeypatch.setattr(HermesCLI, "_scrollback_box_width", lambda self: 74)
    return cli, emitted


def test_cli_wakeup_stream_drops_a_bare_marker_and_streams_real_replies(monkeypatch):
    cli, emitted = _cli_stub(monkeypatch, quiet=True)
    cli._stream_delta("[SIL")
    cli._stream_delta("ENT]")
    cli._flush_stream()
    assert emitted == [] and cli._stream_box_opened is False

    cli, emitted = _cli_stub(monkeypatch, quiet=True)
    cli._stream_delta("[SIL")
    cli._stream_delta("ENT] noted, but the queue is 2.\n")
    cli._flush_stream()
    assert any("the queue is 2." in line for line in emitted)

    # A combined silent reply with the loop control marker stays hidden, whole or in pieces.
    for chunks in (["[SILENT]\nLOOP_COMPLETE"], ["[SIL", "ENT]", "\nLO", "OP_COMP", "LETE\n"]):
        cli, emitted = _cli_stub(monkeypatch, quiet=True)
        for chunk in chunks:
            cli._stream_delta(chunk)
        cli._flush_stream()
        assert emitted == [] and cli._stream_box_opened is False

    cli, emitted = _cli_stub(monkeypatch, quiet=False)
    cli._stream_delta("[SILENT]\n")
    cli._flush_stream()
    assert any("[SILENT]" in line for line in emitted)


class _RenderStub(CLIChatTurnMixin):
    def __init__(self, quiet):
        self._quiet_wakeup_turn = quiet
        self._interrupt_queue = queue.Queue()
        self._pending_input = queue.Queue()
        self._voice_tts = None
        self._voice_continuous = False
        self.agent = MagicMock(max_iterations=500)
        self.panels = []
        self._chat_print_reasoning_box = lambda turn: None
        self._chat_print_response_panel = lambda turn, response: self.panels.append(response)
        self._emit_focus_recovery_line = lambda: None
        self._ring_bell = lambda **kwargs: None


def _finished_turn(result):
    turn = MagicMock()
    turn.mute_notification_reply = False
    turn.result = result
    turn.use_streaming_tts = False
    return turn


def test_cli_wakeup_turn_renders_no_panel_for_a_bare_marker():
    ok = {"final_response": "[SILENT]", "completed": True}
    quiet = _RenderStub(quiet=True)
    assert quiet._chat_render_turn(_finished_turn(ok), MagicMock(), None) == ""
    assert quiet.panels == [""]

    typed = _RenderStub(quiet=False)
    typed._chat_render_turn(_finished_turn(ok), MagicMock(), None)
    assert typed.panels == ["[SILENT]"]

    failed = _RenderStub(quiet=True)
    failed._chat_render_turn(_finished_turn({"final_response": "[SILENT]", "failed": True}), MagicMock(), None)
    assert failed.panels == ["[SILENT]"]


def _cli_streaming_tts_turn(monkeypatch, *, quiet, chunks):
    """Drive the real CLI streaming-TTS setup and settle; returns everything queued for speech."""
    import threading
    from cli import _ChatTurn
    from tools import tts_tool
    import tools.tts_tool_speaker as tts_speaker

    monkeypatch.setattr(tts_tool, "_import_sounddevice", lambda: None)
    monkeypatch.setattr(tts_tool, "check_tts_requirements", lambda: True)
    monkeypatch.setattr(tts_speaker, "stream_tts_to_speaker", lambda *a, **k: None)
    stub = _RenderStub(quiet=quiet)
    stub._voice_mode, stub._voice_tts, stub.streaming_enabled = False, True, True
    stub._voice_tts_done, stub._voice_last_tts_text = threading.Event(), ""
    stub._prompt_start_time = None
    stub._flush_stream = lambda: None
    stub.agent = None
    turn = _ChatTurn()
    stub._chat_setup_turn_audio(turn, "msg", False)
    for chunk in chunks:
        turn.stream_callback(chunk)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    stub._chat_settle_turn(turn)
    spoken = []
    while (item := turn.text_queue.get_nowait()) is not None:
        spoken.append(item)
    return "".join(spoken)


def test_cli_streaming_tts_never_speaks_a_wakeup_marker(monkeypatch):
    assert _cli_streaming_tts_turn(monkeypatch, quiet=True, chunks=["[SIL", "ENT]"]) == ""
    assert _cli_streaming_tts_turn(
        monkeypatch, quiet=True, chunks=["Checking the queue.", "\n\n[SILENT]"]) == "Checking the queue."
    assert _cli_streaming_tts_turn(
        monkeypatch, quiet=True, chunks=["[SILENT]\nLOOP_COMPLETE"]) == ""
    assert _cli_streaming_tts_turn(
        monkeypatch, quiet=True, chunks=["[SIL", "ENT]\nLO", "OP_COMPLETE"]) == ""
    assert _cli_streaming_tts_turn(monkeypatch, quiet=True, chunks=["NO"]) == "NO"
    assert _cli_streaming_tts_turn(
        monkeypatch, quiet=True, chunks=["Queue", " is 2."]) == "Queue is 2."
    # A typed turn speaks exactly what streamed.
    assert _cli_streaming_tts_turn(monkeypatch, quiet=False, chunks=["[SIL", "ENT]"]) == "[SILENT]"


def test_tui_hides_no_reply_on_a_wake_only_kanban_turn(monkeypatch):
    """The poller's wake-only Kanban turn (marked ``quiet_wake`` by its submit) is told to reply exactly
    NO_REPLY: that reply is neither streamed nor shown in message.complete, while a real reply, a typed
    NO_REPLY, and a typed message quoting the wake guidance stay visible (review of #1469)."""
    from agent.i18n import t
    wake = f"Kanban t_1 done: shipped\n\n{t('gateway.kanban.wake.guidance')}"
    monkeypatch.setattr(srv, "_get_usage", lambda _agent: {})
    monkeypatch.setattr(srv, "render_message", lambda _text, _cols: None)
    monkeypatch.setattr(srv, "_clear_inflight_turn", lambda _session: None)
    monkeypatch.setattr(srv, "_session_live_title", lambda _s, _k: "Scratch")
    session = {"pending_title": None, "session_key": "k", "history_lock": contextlib.nullcontext(),
               "agent": SimpleNamespace(_session_title_hint="Scratch")}
    def quiet(result, prompt):
        st = _turn(result, prompt)
        st.quiet_wake = True
        return st

    payload, raw, status = srv._complete_turn_payload(session, quiet({"final_response": "NO_REPLY"}, wake), None, 80)
    assert (status, payload["text"], raw) == ("complete", "", "NO_REPLY")  # deliberate break: drop the quiet_wake check
    payload, _, _ = srv._complete_turn_payload(session, quiet({"final_response": "Card t_1 needs you."}, wake), None, 80)
    assert payload["text"] == "Card t_1 needs you."
    payload, _, _ = srv._complete_turn_payload(session, _turn({"final_response": "NO_REPLY"}, "say NO_REPLY"), None, 80)
    assert payload["text"] == "NO_REPLY"
    # A typed message that quotes the guidance is the user's turn, not a wake: its NO_REPLY shows.
    payload, _, _ = srv._complete_turn_payload(session, _turn({"final_response": "NO_REPLY"}, wake), None, 80)
    assert payload["text"] == "NO_REPLY"

    events = []
    monkeypatch.setattr(srv, "_emit", lambda event, _sid, payload=None: events.append((event, payload)))
    monkeypatch.setattr(srv, "_load_interim_assistant_messages", lambda: False)
    monkeypatch.setattr(srv, "_start_usage_ticker", lambda _sid, _agent: (
        SimpleNamespace(set=lambda: None), SimpleNamespace(join=lambda: None)))

    def run_conversation(_message, **kwargs):
        for chunk in ("NO_", "REPLY"):
            kwargs["stream_callback"](chunk)
        return {"final_response": "NO_REPLY"}

    agent = SimpleNamespace(_session_title_hint="Scratch", run_conversation=run_conversation)
    live = {"pending_title": None, "session_key": "k", "history_lock": contextlib.nullcontext(), "agent": agent}
    st = srv._TurnRun(agent=agent, one_turn_restore=None, terminal_callback=None, receipt_committed=True,
                      quiet_wake=True)
    srv._invoke_agent("sid", live, st, wake, wake, None, [], None, None)
    assert [p["text"] for e, p in events if e == "message.delta"] == []
