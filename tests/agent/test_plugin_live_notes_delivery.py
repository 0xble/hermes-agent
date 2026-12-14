"""A plugin that goes live while a turn runs is told to the model in that turn, once.

Onboarding is one long turn: the plugins card blocks inside ``setup_beat`` while the user installs. In
a live run the go-live notice waited for the next user message and arrived six minutes after the
install, after the model had already failed to use the plugin. The notice now follows the next tool
batch as a new row, keeping results and cached history untouched. The next user message carries only
what no continuation did, and nothing is told twice.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.plugin_live_notes import append_continuation_notice, queue_plugin_notice, with_plugin_notices
from agent.redact_secret_sources import publish_secret_source_values
from agent.tool_dispatch_helpers import make_tool_result_message
from hermes_constants import reset_hermes_home_override, set_hermes_home_override
from run_agent import AIAgent
from tools.budget_config import BudgetConfig

NOTE = "[System note: plugin blender was installed and is live in this chat now.]"
OLD_NOTE = "[System note: plugin blender (an older install) is live.]"
TOOL_OUTPUT = json.dumps({"results": ["a web page about Blender scripting"]})


@pytest.fixture(autouse=True)
def _no_background_titles(monkeypatch):
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *args, **kwargs: None)


def _agent(tool_name="web_search"):
    home = Path(tempfile.mkdtemp(prefix="hermes-test-home-"))
    (home / "logs").mkdir(parents=True, exist_ok=True)
    tool = {"type": "function", "function": {"name": tool_name, "description": "search",
                                             "parameters": {"type": "object", "properties": {}}}}
    with (
        patch("model_tools.get_tool_definitions", return_value=[tool]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("run_agent._hermes_home", home),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(api_key="test-key", base_url="https://openrouter.ai/api/v1", quiet_mode=True,
                        skip_context_files=True, skip_memory=True)
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _response(content="", tool_call_id=None, tool_name="web_search"):
    calls = [SimpleNamespace(id=tool_call_id, type="function",
                             function=SimpleNamespace(name=tool_name, arguments="{}"))] if tool_call_id else None
    message = SimpleNamespace(content=content, tool_calls=calls)
    choice = SimpleNamespace(message=message, finish_reason="tool_calls" if calls else "stop")
    return SimpleNamespace(choices=[choice], model="test/model", usage=None)


def _script(agent, *responses):
    """Answer the model calls in order; return the request each call was sent."""
    requests, pending = [], list(responses)

    def create(**kwargs):
        requests.append(copy.deepcopy(kwargs["messages"]))
        return pending.pop(0)

    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = create
    return requests


def _run(agent, text, history=None, tool_result=lambda: TOOL_OUTPUT):
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("model_tools.handle_function_call", side_effect=lambda *a, **k: tool_result()),
    ):
        return agent.run_conversation(text, conversation_history=history)


def test_telegram_user_turn_with_nobody_waiting_keeps_working():
    agent = _agent()
    agent.platform = 'telegram'
    requests = _script(agent, _response(tool_call_id='one'), _response(tool_call_id='two'), _response('answer'))
    with patch('gateway.session_context.bound_turn_origin', return_value='user'):
        result = _run(agent, 'fix this and run the tests')
    assert result['final_response'] == 'answer'
    assert requests[1][-1]['role'] == 'tool' and requests[2][-1]['role'] == 'tool'


def test_telegram_queued_person_requests_an_answer_once_without_replaying_tools():
    agent = _agent()
    agent.platform = 'telegram'
    requests = _script(agent, _response(tool_call_id='one'), _response(tool_call_id='two'), _response('answer'))

    def tool():
        agent._queued_person_turn = agent._current_turn_id
        return TOOL_OUTPUT

    with patch('gateway.session_context.bound_turn_origin', return_value='user'):
        result = _run(agent, 'check this', tool_result=tool)
    assert result['final_response'] == 'answer'
    assert requests[1][-1]['role'] == 'user' and 'final reply' in requests[1][-1]['content']
    assert 'queued' in requests[1][-1]['content']
    assert requests[2][-1]['role'] == 'tool'
    assert [m['tool_call_id'] for m in requests[2] if m['role'] == 'tool'] == ['one', 'two']


def test_machine_steers_never_renew_the_answer_request():
    agent = _agent()
    agent.platform = 'telegram'
    agent._current_turn_id = 'turn'
    agent.steer('what changed?')
    rows = [{'role': 'tool', 'content': 'a'}]
    assert append_continuation_notice(agent, rows, agent._drain_pending_steer())
    assert 'final reply' in rows[-1]['content']
    for text in ('kanban note', 'delegate note'):
        agent.steer(text, human=False)
        rows = [{'role': 'tool', 'content': 'b'}]
        assert append_continuation_notice(agent, rows, agent._drain_pending_steer())
        assert 'final reply' not in rows[-1]['content'] and text in rows[-1]['content']
    agent.steer('and now?')
    rows = [{'role': 'tool', 'content': 'c'}]
    assert append_continuation_notice(agent, rows, agent._drain_pending_steer())
    assert 'final reply' in rows[-1]['content']


def test_telegram_automation_stays_quiet_until_the_person_joins():
    agent = _agent()
    agent.platform = 'telegram'
    requests = _script(agent, _response(tool_call_id='one'), _response(tool_call_id='two'), _response('answer'))
    rounds = iter([False, True])

    def tool():
        if next(rounds):
            agent.steer('what changed?')
        return TOOL_OUTPUT

    with patch('gateway.session_context.bound_turn_origin', return_value='process'):
        _run(agent, 'background result', tool_result=tool)
    assert requests[1][-1]['role'] == 'tool'
    correction = requests[2][-1]
    assert correction['role'] == 'user' and 'final reply' in correction['content']
    assert correction['content'].count('what changed?') == 1
    assert requests[2][-2]['role'] == 'tool'


def _sent_text(message) -> str:
    content = message.get("content")
    return content if isinstance(content, str) else json.dumps(content)


def _install_during_tool():
    """The plugins card: the user installs (twice: an update) while the tool blocks."""
    return lambda agent: (queue_plugin_notice(agent, "blender", OLD_NOTE),
                          queue_plugin_notice(agent, "blender", NOTE), TOOL_OUTPUT)[-1]


def test_a_plugin_installed_during_a_tool_is_told_after_its_batch_and_not_again_next_turn():
    agent = _agent()
    requests = _script(agent, _response(tool_call_id="c1"), _response("done"), _response("gg back"))
    install = _install_during_tool()

    first = _run(agent, "set me up", tool_result=lambda: install(agent))
    _run(agent, "gg", history=first["messages"])

    in_turn = requests[1]  # the model call right after the tool result
    tool_row = next(m for m in in_turn if m.get("role") == "tool")
    # The wrapper/result is untouched. The host note is a separate continuation row.
    assert TOOL_OUTPUT in tool_row["content"]
    assert tool_row["content"].endswith("</untrusted_tool_result>")
    assert NOTE not in tool_row["content"]
    assert in_turn[-1]["role"] == "user" and NOTE in in_turn[-1]["content"]
    assert OLD_NOTE not in json.dumps(in_turn)  # a reinstall replaces the plugin's older notice

    next_turn = requests[2]
    assert next_turn[-1]["role"] == "user" and NOTE not in _sent_text(next_turn[-1])
    assert json.dumps(next_turn).count(NOTE.replace('"', '\\"')) == 1


def test_a_notice_no_tool_result_carried_rides_the_next_user_message_once():
    agent = _agent()
    requests = _script(agent, _response("hi"), _response("still here"))

    queue_plugin_notice(agent, "blender", NOTE)
    first = _run(agent, "hello")
    _run(agent, "and now?", history=first["messages"])

    assert NOTE in _sent_text(requests[0][-1])
    assert NOTE not in _sent_text(requests[1][-1])


def test_the_notice_survives_the_turn_budget_spilling_its_tool_result():
    agent = _agent()
    requests = _script(agent, _response(tool_call_id="c1"), _response("done"))
    big = "x" * 20_000
    install = _install_during_tool()

    with patch("agent.tool_executor._budget_for_agent", return_value=BudgetConfig(turn_budget=16_000)):
        _run(agent, "set me up", tool_result=lambda: (install(agent), big)[-1])

    tool_row = next(m for m in requests[1] if m.get("role") == "tool")
    assert big not in tool_row["content"]  # spilled to a file, a preview stays inline
    assert NOTE not in tool_row["content"]
    assert requests[1][-1]["role"] == "user" and NOTE in requests[1][-1]["content"]


def test_notice_preserves_multimodal_parts_and_null_metadata():
    agent = SimpleNamespace()
    queue_plugin_notice(agent, "blender", NOTE)
    row = with_plugin_notices(agent, {
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}}],
        "api_content": [{"type": "input_image", "image_url": "data:image/png;base64,x"}],
        "display_metadata": None,
    })

    assert NOTE in row["content"][0]["text"]
    assert row["content"][1]["type"] == "image_url"
    assert NOTE in row["api_content"][0]["text"]
    assert row["api_content"][1]["type"] == "input_image"


@pytest.mark.parametrize("delivery", ["continuation", "user_turn"])
def test_secret_source_value_in_deferred_note_is_redacted_on_model_egress(tmp_path, delivery):
    """An LSP/plugin note is delivered AFTER make_tool_result_message redacts tool output: on the
    continuation row that follows the tool batch, or on the next user turn. Neither may reveal
    source credentials."""
    secret = "Zr4kWq8mNp2x"
    token = set_hermes_home_override(str(tmp_path))
    try:
        publish_secret_source_values(tmp_path, {"VENDOR_TOKEN": secret})
        agent = SimpleNamespace()
        queue_plugin_notice(agent, "lsp:config.py", f"LSP diagnostic: unexpected value {secret}")
        if delivery == "continuation":
            messages = [make_tool_result_message("patch", "edited file", "call_1")]
            assert append_continuation_notice(agent, messages)
            emitted = messages[-1]["content"]
        else:
            emitted = with_plugin_notices(agent, {"role": "user", "content": "hello"})["content"]
        assert secret not in emitted
        assert "«redacted:secret-source»" in emitted
    finally:
        publish_secret_source_values(tmp_path, {})
        reset_hermes_home_override(token)
