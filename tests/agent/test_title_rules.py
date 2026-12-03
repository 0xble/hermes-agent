import pytest

from agent.title_rules import RULE_TEXT, check_topic_name


@pytest.mark.parametrize("name", [
    "Redesign pendant app and buzzes", "Triage tasks", "Review skills and instructions", "Review day",
    "Assess Genplan competitor", "Fix iOS CI build",
])
def test_accepts_sentence_case_verb_phrases(name):
    assert check_topic_name(name) is None


@pytest.mark.parametrize("name", [
    "Pendant Buzzes and App Redesign", "Daily Brief", "Website Operations", "Meridian Operations",
    "Review Skills And Instructions", "Triage", "Fix the login button on the mobile app today now",
])
def test_refuses_noun_labels_title_case_and_bad_length(name):
    refusal = check_topic_name(name)
    assert refusal and RULE_TEXT in refusal


def test_refusal_suggests_sentence_case_fix():
    assert "'Review skills and instructions'" in check_topic_name("Review Skills And Instructions")


@pytest.mark.asyncio
async def test_tool_refuses_bad_name_and_verbatim_bypasses(monkeypatch):
    import json
    from tools import telegram_topic_tool as tool

    monkeypatch.setattr(tool, "_live_runner", lambda: None)
    refused = json.loads(await tool.telegram_topic_tool({"action": "edit", "name": "Pendant Buzzes and App Redesign"}))
    assert "refused" in refused["error"]
    # The refusal comes before gateway work, so a conforming or verbatim name reaches the gateway check.
    for args in ({"action": "edit", "name": "Redesign pendant app and buzzes"},
                 {"action": "edit", "name": "Daily Brief", "verbatim": True}):
        assert "needs the running gateway" in json.loads(await tool.telegram_topic_tool(args))["error"]
