"""A rich Telegram reply to a DM topic carries one invisible anchor, and its binding is stored with the row."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.base import _delivered_reply_anchor
from gateway.reply_anchor import anchor_metadata
from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder, retired_session_key
from tests.fixtures.storage_seed import seed_session
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.rich_messages import project_rich_message
from telegram.error import BadRequest

TOPIC = {"thread_id": "20189", "telegram_dm_topic_reply_fallback": True,
         "direct_messages_topic_id": "20189", "telegram_reply_to_message_id": "42"}
TEXT = "Here is the answer.\n\nSecond paragraph."
ANCHOR_TAG = re.compile(r'\n\n<a name="(hx-[0-9a-f]{16})"></a>')


def _adapter(api=None):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="t", extra={"rich_messages": "always"}))
    bot = MagicMock()
    bot.do_api_request = api or AsyncMock(return_value=SimpleNamespace(message_id=123))
    bot.send_chat_action = AsyncMock()
    adapter._bot = bot
    return adapter


def _sent_markdowns(adapter):
    return [c.kwargs["api_kwargs"]["rich_message"]["markdown"] for c in adapter._bot.do_api_request.await_args_list]


def _append(store, content=TEXT):
    (outcome,) = store.messages.append_batch("s1", [NewMessage(role="assistant", content=content)]).outcomes
    assert outcome.message_uid
    return outcome


def _stamp(store, row, message_id, anchor=None):
    return store.messages.record_outbound_platform_message(
        "s1", message_id, "", message_uid=row.message_uid, metadata=anchor_metadata(anchor))


async def _send(adapter, metadata=TOPIC):
    return await adapter._try_send_rich("12345", TEXT, "42", dict(metadata))


@pytest.mark.asyncio
async def test_rich_reply_carries_one_anchor_and_binding_matches_sent_message(tmp_path):
    adapter = _adapter()
    result = await _send(adapter)
    (markdown,) = _sent_markdowns(adapter)
    names = ANCHOR_TAG.findall(markdown)
    assert len(names) == 1 and markdown.count("<a name=") == 1
    anchor = _delivered_reply_anchor(result)
    assert anchor == {"name": names[0], "chat_id": "12345", "message_id": "123"}

    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "s1", "telegram")
        row = _append(store)
        assert _stamp(store, row, "123", anchor)
        binding = store.messages.reply_anchor_binding(names[0])
    assert binding == {"anchor": names[0], "session_id": "s1", "message_row_id": row.id,
                       "chat_id": "12345", "platform_message_id": "123"}
    print("PROOF (a): exactly 1 anchor", names[0], "binding", binding)


@pytest.mark.asyncio
async def test_binding_survives_restart(tmp_path):
    adapter = _adapter()
    anchor = _delivered_reply_anchor(await _send(adapter))
    scope = profile_scope(home=tmp_path)
    with open_persistence(scope) as store:
        seed_session(store, "s1", "telegram")
        assert _stamp(store, _append(store), "123", anchor)
        before = store.messages.reply_anchor_binding(anchor["name"])
        assert before is not None
        original = raw_holder(store)
    with open_persistence(scope) as reopened:
        assert raw_holder(reopened) is not original
        assert reopened.messages.reply_anchor_binding(anchor["name"]) == before
    print("PROOF (b): binding identical after reopening the database")


@pytest.mark.asyncio
async def test_absent_duplicate_and_rejected_anchor_yield_no_binding(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "s1", "telegram")
        row = _append(store)
        lookup = store.messages.reply_anchor_binding
        assert lookup("hx-0000000000000000") is None
        assert lookup("not-an-anchor") is None
        assert _stamp(store, row, "123") is True
        assert lookup("hx-0000000000000000") is None

        # A second successful delivery with the same name makes both receipts ambiguous.
        anchor = {"name": "hx-aaaaaaaaaaaaaaaa", "chat_id": "12345"}
        assert _stamp(store, _append(store, "other"), "124", anchor)
        assert lookup(anchor["name"]) is not None
        assert _stamp(store, _append(store, "duplicate"), "125", anchor)
        assert lookup(anchor["name"]) is None

    # rejected anchor: Telegram refuses the anchored payload, the send retries once without it and succeeds
    calls = []

    async def api(method, api_kwargs):
        calls.append(api_kwargs["rich_message"]["markdown"])
        if "<a name=" in calls[-1]:
            raise BadRequest("Bad Request: can't parse rich message block")
        return SimpleNamespace(message_id=124)

    adapter = _adapter(AsyncMock(side_effect=api))
    result = await _send(adapter)
    assert result.success and result.message_id == "124"
    assert len(calls) == 2 and "<a name=" not in calls[1]
    assert _delivered_reply_anchor(result) is None
    print("PROOF (c): absent/duplicate/rejected -> no binding; rejected send succeeded without anchor")


@pytest.mark.asyncio
async def test_unanchored_paths_and_visible_text(tmp_path):
    # non-topic send, interim send and copy blocks never carry an anchor
    for metadata in ({}, {**TOPIC, "_interim_send": True}, {**TOPIC, "copy_block": True}):
        adapter = _adapter()
        result = await _send(adapter, metadata)
        assert result is None or _delivered_reply_anchor(result) is None
        assert all("<a name=" not in m for m in _sent_markdowns(adapter))

    plain, anchored = _adapter(), _adapter()
    await plain._try_send_rich("12345", TEXT, "42", {})
    await _send(anchored)
    (base,), (marked,) = _sent_markdowns(plain), _sent_markdowns(anchored)
    assert ANCHOR_TAG.sub("", marked) == base
    assert project_rich_message({"blocks": [{"type": "paragraph", "text": "x"}, {"type": "anchor", "name": "hx-1"}]}).text == \
        project_rich_message({"blocks": [{"type": "paragraph", "text": "x"}]}).text
    print("PROOF (d): visible markdown identical once the anchor tag is removed")


def test_binding_uses_only_the_active_generation(tmp_path):
    anchor = {"name": "hx-bbbbbbbbbbbbbbbb", "chat_id": "12345"}
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "s1", "telegram")
        row = _append(store)
        assert _stamp(store, row, "123", anchor)

        # A compaction/branch copy keeps the same anchor on an inactive row.
        raw_holder(store)._execute_write(lambda conn: conn.execute(
            "INSERT INTO messages (session_id, role, content, timestamp, platform_message_id, display_metadata, active) "
            "SELECT session_id, role, content, timestamp, platform_message_id, display_metadata, 0 FROM messages "
            "WHERE id = ?", (row.id,)))
        binding = store.messages.reply_anchor_binding(anchor["name"])
        assert binding is not None and binding["platform_message_id"] == "123"
        assert binding["message_row_id"] == row.id
        # A retired session's rows are invisible while paged deletion is pending.
        store.state_meta.set(retired_session_key("s1"), '{"cleanup": {}}')
        assert store.messages.reply_anchor_binding(anchor["name"]) is None


@pytest.mark.asyncio
async def test_split_reply_anchors_only_its_first_part():
    from plugins.platforms.telegram.rich_parts import _deliver_parts, resume_rich_parts
    from gateway.platforms.base import SendResult

    ids = iter(range(500, 510))
    adapter = _adapter(AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(message_id=next(ids))))
    result = await _deliver_parts(adapter, "12345", ["part one", "part two", "part three"], [], "42", dict(TOPIC), 3)
    markdowns = _sent_markdowns(adapter)
    assert len(markdowns) == 3
    assert len(ANCHOR_TAG.findall(markdowns[0])) == 1 and markdowns[0].count("<a name=") == 1
    assert all("<a name=" not in m for m in markdowns[1:])
    anchor = _delivered_reply_anchor(result)
    assert anchor == {"name": ANCHOR_TAG.findall(markdowns[0])[0], "chat_id": "12345", "message_id": "500"}

    # a resumed tail after a partial failure never anchors (its first id is not the reply's)
    tail = _adapter()
    partial = SendResult(success=False, raw_response={"undelivered_rich_parts": ("part three",),
                                                      "delivered_message_ids": ("500", "501")})
    resumed = await resume_rich_parts(tail, "12345", partial, dict(TOPIC))
    assert all("<a name=" not in m for m in _sent_markdowns(tail))
    assert _delivered_reply_anchor(resumed) is None
    print("PROOF (a, chunked): first part carries exactly 1 anchor bound to its message id; later and resumed parts none")


@pytest.mark.asyncio
async def test_split_reply_resumed_after_partial_failure_keeps_first_part_binding(monkeypatch):
    """Part 1 lands anchored, part 2 never leaves, the retry resumes it: the reply still binds to part 1."""
    import httpx
    from plugins.platforms.telegram import rich_parts

    ids = iter(range(700, 710))
    calls = {"n": 0}

    async def api(*_a, **_k):
        calls["n"] += 1
        if calls["n"] == 2:  # the 2nd part never reached Telegram (connect error), so it is resumable
            raise httpx.ConnectError("connect failed")
        return SimpleNamespace(message_id=next(ids))

    adapter = _adapter(AsyncMock(side_effect=api))
    monkeypatch.setattr(rich_parts, "_fitting_parts", lambda *_a: ["part one", "part two", "part three"])
    monkeypatch.setattr(adapter, "_should_attempt_rich", lambda *_a, **_k: False)
    monkeypatch.setattr(adapter, "_needs_rich_rendering", lambda *_a: True)
    monkeypatch.setattr("gateway.platforms.base.asyncio.sleep", AsyncMock())
    result = await adapter._send_with_retry(chat_id="12345", content="x" * 40000, reply_to="42", metadata=dict(TOPIC))

    markdowns = _sent_markdowns(adapter)
    assert result.success and calls["n"] == 4 and len(markdowns) == 4
    (name,) = ANCHOR_TAG.findall(markdowns[0])
    assert all("<a name=" not in m for m in markdowns[1:])
    assert _delivered_reply_anchor(result) == {"name": name, "chat_id": "12345", "message_id": "700"}
    print("PROOF (a, resumed): a split reply resumed after a partial failure still binds its first-part anchor")
