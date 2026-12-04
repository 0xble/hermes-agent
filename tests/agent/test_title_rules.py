import json

import pytest

from agent.title_rules import RULE_TEXT, check_brief_topic_names, check_tool_call, check_topic_name, proposed_topic_names


@pytest.mark.parametrize("name", [
    "Redesign pendant app and buzzes", "Triage tasks", "Review skills and instructions", "Review day",
    "Assess Genplan competitor", "Fix iOS CI build", "Run Everguide lead router", "Maintain Hermes fork",
    "Improve Everguide Io", "Study Bryan Johnson", "Setup Meridian on Mac Studio", "Review Stripe",
    "Maintain Hindsight", "Hire Meridian cleaners",
])
def test_accepts_sentence_case_verb_phrases_with_proper_nouns(name):
    assert check_topic_name(name) is None


@pytest.mark.parametrize("name", [
    "Everguide Lead Router", "Pendant Buzzes and App Redesign", "Daily Brief", "Website Operations",
    "Meridian Operations", "Review Skills And Instructions", "Review Skills", "Run Everguide Lead Router",
    "Triage", "Fix the login button on the mobile app today now",
])
def test_refuses_noun_labels_title_case_and_bad_length(name):
    refusal = check_topic_name(name)
    assert refusal and RULE_TEXT in refusal


@pytest.mark.parametrize(("name", "fix"), [
    ("Review Skills And Instructions", "'Review skills and instructions'"),
    ("Run Everguide Lead Router", "'Run Everguide lead router'"),
    ("Everguide Lead Router", "'<verb> Everguide lead router'"),
])
def test_refusal_suggests_fix(name, fix):
    refusal = check_topic_name(name)
    assert refusal is not None and f"Suggested fix: {fix}" in refusal


@pytest.mark.parametrize(("name", "fix"), [
    ("Attend AI Marketing events", "'Attend AI marketing events'"),
    ("Run Everguide Router", "'Run Everguide router'"),
])
def test_one_capitalized_common_word_is_title_case(name, fix):
    refusal = check_topic_name(name)
    assert refusal is not None and f"Suggested fix: {fix}" in refusal


@pytest.mark.parametrize("name", ["Research Codex polling tools", "Config Donut browser", "Config models"])
def test_registered_names_and_job_verbs_pass(name):
    assert check_topic_name(name) is None


def test_short_and_long_fixes_name_the_length_problem():
    short = check_topic_name("Triage")
    long = check_topic_name("Fix the login button on the mobile app today now")
    assert short is not None and "add the object" in short
    assert long is not None and "cut to 6 words" in long


INCIDENT_BRIEF = 'Create a new Hermes Telegram DM topic titled "Everguide Lead Router" with telegram_topic action=create.'


@pytest.mark.parametrize("text", [
    INCIDENT_BRIEF,
    "Rename the topic to “Daily Brief”.",
    "Split this into a new topic called 'Website Operations'.",
    'Call telegram_topic action=edit name="Pendant Buzzes and App Redesign".',
    'Rename the topic "Run Everguide lead router" to "Everguide Lead Router".',
])
def test_finds_and_refuses_proposed_names_in_briefs(text):
    refusal = check_brief_topic_names([text])
    assert refusal and "breaks the naming rule" in refusal and "Suggested fix" in refusal


@pytest.mark.parametrize("text", [
    "Report to the Everguide Lead Router topic when done.",
    'Create a topic named "Everguide Lead Router" (verbatim), Brian dictated it.',
    'Create a new topic titled "Run Everguide lead router".',
    'The PR is titled "Fix Router Bounce Test".',
    'Rename the existing topic "Everguide Lead Router" to "Run Everguide lead router".',
    'Post it in the Rename Everguide topic, of every place that still shows "LPG".',
])
def test_leaves_mentions_verbatim_and_good_names_alone(text):
    assert check_brief_topic_names([text]) is None


def test_proposed_topic_names_extracts_name():
    assert proposed_topic_names(INCIDENT_BRIEF) == ["Everguide Lead Router"]


@pytest.mark.parametrize(("tool", "args"), [
    ("kanban_create", {"title": "Wire router", "body": INCIDENT_BRIEF}),
    ("kanban_comment", {"task_id": "t_1", "body": INCIDENT_BRIEF}),
    ("delegate_task", {"tasks": [{"goal": "Set up router", "context": INCIDENT_BRIEF}]}),
    ("session_relay", {"target": "x", "text": INCIDENT_BRIEF}),
    ("kanban_complete", {"result": INCIDENT_BRIEF}),
    ("kanban_request_review", {"summary": INCIDENT_BRIEF}),
])
def test_handoff_tools_refuse_bad_brief(tool, args):
    assert check_tool_call(tool, args)


def test_other_tools_are_not_scanned():
    assert check_tool_call("terminal", {"command": f"echo '{INCIDENT_BRIEF}'"}) is None


def test_pre_tool_call_dispatch_refuses_bad_brief():
    from hermes_cli.plugins import _dispatch_pre_tool_call_hooks

    block, _ = _dispatch_pre_tool_call_hooks("kanban_create", {"title": "Wire router", "body": INCIDENT_BRIEF})
    assert block and "Everguide Lead Router" in block
    block, _ = _dispatch_pre_tool_call_hooks("kanban_create", {"title": "Wire router", "body": "Plain body."})
    assert block is None


@pytest.mark.asyncio
async def test_tool_refuses_bad_name_and_verbatim_bypasses(monkeypatch):
    from tools import telegram_topic_tool as tool

    monkeypatch.setattr(tool, "_live_runner", lambda: None)
    for action in ("create", "edit"):
        refused = json.loads(await tool.telegram_topic_tool({"action": action, "name": "Everguide Lead Router"}))
        assert "refused" in refused["error"] and "Everguide lead router" in refused["error"]
    # The refusal comes before gateway work, so a conforming or verbatim name reaches the gateway check.
    for args in ({"action": "edit", "name": "Run Everguide lead router"},
                 {"action": "edit", "name": "Daily Brief", "verbatim": True}):
        assert "needs the running gateway" in json.loads(await tool.telegram_topic_tool(args))["error"]
