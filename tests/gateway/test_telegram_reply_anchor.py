"""A rich Telegram reply to a DM topic carries one invisible anchor, and its binding is stored with the row."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.base import _delivered_reply_anchor
from hermes_state import SessionDB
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


def _db(path):
    db = SessionDB(db_path=path)
    db.create_session("s1", "telegram")
    row = {"role": "assistant", "content": TEXT}
    db.append_messages_batch("s1", [row])
    return db, row["message_uid"]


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

    db, uid = _db(tmp_path / "state.db")
    try:
        assert db.record_outbound_platform_message("s1", "123", "", message_uid=uid, anchor=anchor)
        binding = db.reply_anchor_binding(names[0])
    finally:
        db.close()
    assert binding is not None
    assert (binding["session_id"], binding["chat_id"], binding["platform_message_id"]) == ("s1", "12345", "123")
    print("PROOF (a): exactly 1 anchor", names[0], "binding", binding)


@pytest.mark.asyncio
async def test_binding_survives_restart(tmp_path):
    adapter = _adapter()
    anchor = _delivered_reply_anchor(await _send(adapter))
    db, uid = _db(tmp_path / "state.db")
    db.record_outbound_platform_message("s1", "123", "", message_uid=uid, anchor=anchor)
    before = db.reply_anchor_binding(anchor["name"])
    db.close()
    reopened = SessionDB(db_path=tmp_path / "state.db")
    try:
        assert reopened.reply_anchor_binding(anchor["name"]) == before and before is not None
    finally:
        reopened.close()
    print("PROOF (b): binding identical after reopening the database")


@pytest.mark.asyncio
async def test_absent_duplicate_and_rejected_anchor_yield_no_binding(tmp_path):
    db, uid = _db(tmp_path / "state.db")
    try:
        # absent: unknown name, malformed name, and a send with no anchor stamped
        assert db.reply_anchor_binding("hx-0000000000000000") is None
        assert db.reply_anchor_binding("not-an-anchor") is None
        assert db.record_outbound_platform_message("s1", "123", "", message_uid=uid) is True
        assert db.reply_anchor_binding("hx-0000000000000000") is None

        # duplicate: the same name on 2 rows binds neither
        other = {"role": "assistant", "content": "other"}
        db.append_messages_batch("s1", [other])
        meta = {"reply_anchor": "hx-aaaaaaaaaaaaaaaa", "reply_anchor_chat": "12345"}
        db.record_outbound_platform_message("s1", "124", "", message_uid=other["message_uid"],
                                            anchor={"name": meta["reply_anchor"], "chat_id": "12345"})
        assert db.reply_anchor_binding(meta["reply_anchor"]) is not None
        db._conn.execute("UPDATE messages SET platform_message_id='123', display_metadata=? WHERE message_uid=?",
                         ('{"reply_anchor": "hx-aaaaaaaaaaaaaaaa", "reply_anchor_chat": "12345"}', uid))
        db._conn.commit()
        assert db.reply_anchor_binding(meta["reply_anchor"]) is None
    finally:
        db.close()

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
    db, uid = _db(tmp_path / "state.db")
    try:
        db.record_outbound_platform_message("s1", "123", "", message_uid=uid,
                                            anchor={"name": "hx-bbbbbbbbbbbbbbbb", "chat_id": "12345"})
        # a compaction/branch copy keeps the same anchor on an inactive row
        db._conn.execute("INSERT INTO messages (session_id, role, content, timestamp, platform_message_id, display_metadata, active) "
                         "SELECT session_id, role, content, timestamp, platform_message_id, display_metadata, 0 FROM messages")
        db._conn.commit()
        binding = db.reply_anchor_binding("hx-bbbbbbbbbbbbbbbb")
        assert binding is not None and binding["platform_message_id"] == "123"
    finally:
        db.close()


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
