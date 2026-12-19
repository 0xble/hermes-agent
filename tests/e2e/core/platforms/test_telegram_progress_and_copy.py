"""The Telegram gateway shows work in progress and keeps the final reply and copies distinct."""

import pytest

from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike, pytest.mark.platforms("posix")]


def test_progress_removed_after_rich_reply_with_separate_copies(tmp_path):
    drv = TelegramDriver()
    director = Director()
    llm = FakeLLMServer(director)
    first, second = "first *literal* choice", "second literal choice"
    progress = []
    results = []

    def visible():
        return drv.visible(drv.user_id)

    def finish(body):
        results.append(any(m.get("role") == "tool" and "toolcheck42" in str(m.get("content"))
                           for m in body["messages"]))
        # Hold the final reply until the platform sees progress for this tool.
        progress.append(wait_until(
            lambda: next((v.message_id for v in visible() if "toolcheck42" in v.text), None),
            "visible tool progress during the turn", timeout=15,
        ))
        return Text(f"**Answer42**\n[[copy]]\n{first}\n[[/copy]]\n[[copy]]\n{second}\n[[/copy]]")

    director.script("choices", ToolCall("terminal", {"command": "printf toolcheck42"}), finish)
    drv.start()
    llm.start()
    cfg = drv.gateway_config()
    cfg["platforms"]["telegram"]["typing_indicator"] = False
    cfg["gateway"] = {"platforms": {"telegram": {"extra": {"rich_messages": "always", "rich_drafts": True}}}}
    cfg["display"] = {"streaming": True, "tool_progress": "all", "platforms": {
        "telegram": {"tool_progress": "new", "cleanup_progress": True, "streaming": False},
    }}
    gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=llm.base_url, config=cfg, env=drv.gateway_env(),
                          ready=drv.connected)
    try:
        gw.start()
        drv.dm("Show both choices [in:choices]")
        wait_until(lambda: any("Answer42" in v.text for v in visible()), "rich reply", on_timeout=gw.tail)
        wait_until(lambda: {first, second} <= {v.text for v in visible()}, "literal copies", on_timeout=gw.tail)
        gw.wait_idle()
        assert results == [True] and len(progress) == 1
        wait_until(lambda: all(v.message_id != progress[0] for v in visible()), "progress cleanup", timeout=20)
        assert not drv.standin.calls_of("sendChatAction")
        assert any(str(c.params.get("message_id")) == progress[0] and not c.faulted
                   for c in drv.standin.calls_of("deleteMessage"))
        replies = [c for c in drv.sends(drv.user_id) if "Answer42" in str(c.params)]
        assert len(replies) == 1 and replies[0].method == "sendRichMessage"
        assert len([v for v in visible() if "Answer42" in v.text]) == 1
        assert all("[[copy]]" not in v.text and "[[/copy]]" not in v.text for v in visible())
        assert [v.text for v in visible() if v.text in (first, second)] == [first, second]
    finally:
        gw.stop()
        llm.stop()
        drv.stop()
