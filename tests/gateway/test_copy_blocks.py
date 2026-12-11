from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.platforms.base import SendResult
from gateway.copy_blocks import (
    protect_inline_copy_bodies,
    CopyMarkerStreamFilter,
    extract_copy_blocks,
    map_outside_copy_blocks,
    render_copy_blocks_inline,
    strip_copy_blocks,
)
from gateway.platforms.base import BasePlatformAdapter
from gateway.run_notifications import GatewayNotificationsMixin
from gateway.run_turn import GatewayTurnMixin


def test_extract_copy_blocks_preserves_body_and_order() -> None:
    text = "before\n[[copy]]\n*exact*  \nline `x`\nMEDIA:/tmp/literal.txt\n[[/copy]]\nafter\n[[copy]]\ntwo\n[[/copy]]"
    remaining, blocks = extract_copy_blocks(text)
    assert remaining == "before\nafter\n"
    assert blocks == ["*exact*  \nline `x`\nMEDIA:/tmp/literal.txt", "two"]


def test_extract_copy_blocks_fences_outside_are_literal_but_inside_are_body() -> None:
    text = "```\n[[copy]]\nliteral\n[[/copy]]\n```\n[[copy]]\n```\nbody\n```\n[[/copy]]"
    remaining, blocks = extract_copy_blocks(text)
    assert remaining == "```\n[[copy]]\nliteral\n[[/copy]]\n```\n"
    assert blocks == ["```\nbody\n```"]


def test_extract_copy_blocks_malformed_empty_and_stray_close() -> None:
    assert extract_copy_blocks("x\n[[/copy]]\ny")[0] == "x\ny"
    assert extract_copy_blocks("[[copy]]\n  \n[[/copy]]") == ("", [])
    assert extract_copy_blocks("prefix\n[[copy]]\nbody") == ("prefix\n", ["body"])


def test_extract_copy_blocks_empty_and_none_inputs() -> None:
    assert extract_copy_blocks("") == ("", [])
    assert extract_copy_blocks("plain reply") == ("plain reply", [])


def test_extract_copy_blocks_is_idempotent() -> None:
    text = "reply\n[[copy]]\ncode\n[[/copy]]\n"
    first = extract_copy_blocks(text)
    assert extract_copy_blocks(first[0]) == (first[0], [])


def test_extract_copy_blocks_crlf_and_inline_degrade() -> None:
    remaining, blocks = extract_copy_blocks("before\r\n[[copy]]\r\nbody\r\n[[/copy]]")
    assert remaining == "before\r\n"
    assert blocks == ["body"]
    assert render_copy_blocks_inline("before\n[[copy]]\nbody\n[[/copy]]") == "before\nbody\n"


def test_copy_marker_stream_filter_hides_split_markers_and_preserves_fences() -> None:
    stream = CopyMarkerStreamFilter()
    deltas = ["before\n[[co", "py]]\r\nbody\r\n[[/co", "py]]\r\nafter\n```\n[[copy]]\n"]
    rendered = "".join(stream.feed(delta) for delta in deltas) + stream.flush()
    assert rendered == "before\nbody\r\nafter\n```\n[[copy]]\n"


def test_copy_marker_stream_filter_handles_crlf_split_between_deltas() -> None:
    stream = CopyMarkerStreamFilter()
    assert stream.feed("before\r") == ""
    assert stream.feed("\n[[copy]]\r") == "before\r\n"
    assert stream.feed("\nbody\r\n[[/copy]]\r") == "body\r\n"
    assert stream.feed("\nafter") == "after"
    assert stream.flush() == ""


def test_copy_marker_stream_filter_passes_ordinary_partial_lines_immediately() -> None:
    stream = CopyMarkerStreamFilter()
    assert stream.feed("ordinary ") == "ordinary "
    assert stream.feed("text") == "text"
    assert stream.flush() == ""


def test_longer_fence_quotes_shorter_fences_and_markers() -> None:
    text = "````\n[[copy]]\nliteral\n[[/copy]]\n```\n[[copy]]\nbody\n[[/copy]]\n````\n"
    assert extract_copy_blocks(text) == (text, [])
    stream = CopyMarkerStreamFilter()
    assert "".join(stream.feed(ch) for ch in text) + stream.flush() == text


def test_fenced_marker_inside_copy_body_is_body_text() -> None:
    text = "[[copy]]\n```\n[[/copy]]\n```\n[[/copy]]\nafter\n"
    remaining, blocks = extract_copy_blocks(text)
    assert blocks == ["```\n[[/copy]]\n```"]
    assert remaining == "after\n"
    stream = CopyMarkerStreamFilter()
    rendered = "".join(stream.feed(ch) for ch in text) + stream.flush()
    assert rendered == "```\n[[/copy]]\n```\nafter\n"


def test_tilde_and_backtick_fences_do_not_close_each_other() -> None:
    text = "~~~\n```\n[[copy]]\nx\n[[/copy]]\n~~~\n"
    assert extract_copy_blocks(text) == (text, [])


def test_drop_bodies_filter_hides_blocks_across_any_split() -> None:
    text = "intro\n[[copy]]\nSECRET body\n[[/copy]]\nafter [[ text\n```\n[[copy]]\n```\n"
    expected = strip_copy_blocks(text)
    for size in (1, 2, 3, 5, 8, 13, len(text)):
        stream = CopyMarkerStreamFilter(drop_bodies=True)
        out = "".join(stream.feed(text[i:i + size]) for i in range(0, len(text), size))
        out += stream.flush()
        assert out == expected
        assert "SECRET" not in out


def test_drop_bodies_filter_never_emits_partial_markers() -> None:
    stream = CopyMarkerStreamFilter(drop_bodies=True)
    assert stream.feed("before\n[[co") == "before\n"
    assert stream.feed("py]]\npartial bo") == ""
    assert stream.feed("dy\n[[/co") == ""
    assert stream.feed("py]]\naft") == "aft"
    assert stream.flush() == ""


def test_strip_copy_blocks_leaves_marker_free_text_unchanged() -> None:
    text = "ordinary reply\nwith `code` and [[link]] text"
    assert strip_copy_blocks(text) == text
    stream = CopyMarkerStreamFilter(drop_bodies=True)
    assert stream.feed(text) + stream.flush() == text


def test_inline_render_matches_streamed_render_for_any_split() -> None:
    import random
    rng = random.Random(7)
    pieces = ["a\n", "[[copy]]\n", "[[/copy]]\n", "```\n", "~~~~\n", "x [[copy]]\n", "\r\n", "[[co", "b"]
    for _ in range(300):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
        stream = CopyMarkerStreamFilter()
        i, out = 0, []
        while i < len(text):
            n = rng.randint(1, 5)
            out.append(stream.feed(text[i:i + n]))
            i += n
        assert "".join(out) + stream.flush() == render_copy_blocks_inline(text), repr(text)


def test_map_outside_copy_blocks_never_rewrites_bodies() -> None:
    def resolve(text: str) -> str:
        return text.replace("MEDIA:/a.png", "data:image/png")

    text = "hi MEDIA:/a.png\n[[copy]]\nMEDIA:/a.png\n[[/copy]]\nbye MEDIA:/a.png\n"
    assert map_outside_copy_blocks(text, resolve) == "hi data:image/png\nMEDIA:/a.png\nbye data:image/png\n"
    kept = map_outside_copy_blocks(text, resolve, keep_markers=True)
    stream = CopyMarkerStreamFilter()
    assert stream.feed(kept) + stream.flush() == map_outside_copy_blocks(text, resolve)
    assert map_outside_copy_blocks("plain MEDIA:/a.png", resolve) == "plain data:image/png"


def test_open_marker_inside_a_block_closes_it_on_every_renderer() -> None:
    # A mistyped close: the second [[copy]] ends the block, and nothing leaks or is swallowed.
    text = "Reply.\n\n[[copy]]\nHi\n[[copy]]\n\n[^1]: x\n"
    assert extract_copy_blocks(text) == ("Reply.\n\n\n[^1]: x\n", ["Hi"])
    assert render_copy_blocks_inline(text) == "Reply.\n\nHi\n\n[^1]: x\n"
    stream = CopyMarkerStreamFilter(drop_bodies=True)
    assert "".join(stream.feed(ch) for ch in text) + stream.flush() == "Reply.\n\n\n[^1]: x\n"
    protected, bodies = protect_inline_copy_bodies(text)
    assert "[[copy]]" not in protected and list(bodies.values()) == ["Hi\n"]
    assert "[[copy]]" not in map_outside_copy_blocks(text, lambda part: part)
    # Toggling pairs work too, and a stray close after them stays control syntax.
    assert extract_copy_blocks("[[copy]]\nA\n[[copy]]\nmid\n[[copy]]\nB\n[[copy]]\n[[/copy]]\n") == (
        "mid\n", ["A", "B"])


def test_fenced_open_marker_inside_a_block_is_still_body_text() -> None:
    text = "[[copy]]\n```\n[[copy]]\n```\n[[/copy]]\n"
    assert extract_copy_blocks(text) == ("", ["```\n[[copy]]\n```"])


def test_extracted_response_keeps_legacy_constructor() -> None:
    from gateway.platforms.base import _ExtractedResponse
    extracted = _ExtractedResponse(
        text_content="", images=[], media_files=[], local_files=[],
        force_document_attachments=False, pre_extract="")
    assert extracted.copy_blocks == []


class _FakeAdapter(BasePlatformAdapter):
    @property
    def name(self):
        return "fake"

    async def connect(self):
        return None

    async def disconnect(self):
        return None

    async def get_chat_info(self, chat_id):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        return SimpleNamespace(success=True)


@pytest.mark.asyncio
async def test_copy_blocks_use_final_ledger_in_source_order_without_sleep(caplog) -> None:
    adapter = object.__new__(_FakeAdapter)
    calls = []
    caplog.set_level(logging.DEBUG, logger="gateway.platforms.base")

    async def send_final_ledgered(event, session_key, content, metadata, **kwargs):
        calls.append((content, metadata.copy(), kwargs))
        return SimpleNamespace(success=True, message_id=None), adapter

    adapter.send_final_ledgered = send_final_ledgered
    results = []
    await adapter._send_copy_blocks(
        SimpleNamespace(source=SimpleNamespace(chat_id="chat")),
        "session",
        ["first *literal*", "second _literal_"],
        {"notify": True},
        results.append,
    )
    assert [call[0] for call in calls] == ["first *literal*", "second _literal_"]
    assert [call[1]["copy_block_index"] for call in calls] == [0, 1]
    assert all(call[1]["copy_block"] and call[1]["plain"] for call in calls)
    assert all(result.success for result in results)
    assert any("inter-message start gap:" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_copy_block_failure_is_recorded_and_does_not_disappear() -> None:
    adapter = object.__new__(_FakeAdapter)
    results = []
    attempts = 0

    async def send_final_ledgered(event, session_key, content, metadata, **kwargs):
        nonlocal attempts
        attempts += 1
        return SimpleNamespace(success=attempts == 1, error=None if attempts == 1 else "blocked"), adapter

    adapter.send_final_ledgered = send_final_ledgered
    await adapter._send_copy_blocks(
        SimpleNamespace(source=SimpleNamespace(chat_id="chat")), "session", ["ok", "failed"], {}, results.append)
    assert [result.success for result in results] == [True, False]
    assert attempts == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "1. ", "  - "])
async def test_streamed_copy_blocks_use_ledgered_delivery(prefix) -> None:
    runner = object.__new__(GatewayTurnMixin)
    sent = []

    async def send_copy_blocks(event, session, blocks, metadata, record, **kwargs):
        sent.append((blocks, metadata, kwargs))
        record(SimpleNamespace(success=True))

    adapter = SimpleNamespace(
        platform="telegram",
        _streaming_tts_turn_completed=lambda *_args, **_kwargs: False,
        _send_copy_blocks=send_copy_blocks,
    )
    runner._delivery_adapter_for = lambda _source: adapter
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._event_thread_metadata = lambda *_args: {"thread_id": "t"}
    async def no_media(_response, _event, _adapter, *, thread_metadata=None, footer_line="", footer_captioned=None):
        return False
    runner._deliver_media_from_response = no_media
    event = SimpleNamespace(source=SimpleNamespace(chat_id="chat", platform=Platform.TELEGRAM))
    result = {"already_sent": True, "is_ephemeral_response": True, "ephemeral_ttl": 7}
    returned = await runner._hmwa_deliver_turn_response(
        event, event.source, None, "session", None, result, [], f"{prefix}[[copy]]\nbody\n[[/copy]]", None, False,
    )
    assert returned is None
    assert sent == [(["body"], {"thread_id": "t"}, {"is_ephemeral_response": True, "ephemeral_ttl": 7})]

    # The queued lane already sent (or ledgered) this response's blocks: completion must not.
    sent.clear()
    result = {"already_sent": True, "copy_already_delivered": True}
    await runner._hmwa_deliver_turn_response(
        event, event.source, None, "session", None, result, [], f"{prefix}[[copy]]\nbody\n[[/copy]]", None, False,
    )
    assert sent == []


@pytest.mark.asyncio
async def test_interrupted_turn_does_not_send_partial_copy_block() -> None:
    runner = object.__new__(GatewayTurnMixin)
    sent = []

    async def send_copy_blocks(*args, **kwargs):
        sent.append((args, kwargs))

    adapter = SimpleNamespace(
        _streaming_tts_turn_completed=lambda *_args, **_kwargs: False,
        _send_copy_blocks=send_copy_blocks,
    )
    runner._delivery_adapter_for = lambda _source: adapter
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._event_thread_metadata = lambda *_args: {"thread_id": "t"}
    async def no_media(_response, _event, _adapter, *, thread_metadata=None, footer_line="", footer_captioned=None):
        return False
    runner._deliver_media_from_response = no_media
    event = SimpleNamespace(source=SimpleNamespace(chat_id="chat", platform=Platform.TELEGRAM))
    returned = await runner._hmwa_deliver_turn_response(
        event, event.source, None, "session", None, {"already_sent": True, "interrupted": True}, [],
        "[[copy]]\npartial", None, False,
    )
    assert returned is None
    assert sent == []


@pytest.mark.asyncio
async def test_copy_block_ledger_rows_are_distinct_and_wrapped(monkeypatch) -> None:
    import gateway.delivery_ledger as ledger

    adapter = object.__new__(_FakeAdapter)
    adapter._final_delivery_adapter = lambda source: adapter
    captured = []
    monkeypatch.setattr(ledger, "ledger_enabled", lambda: True)
    monkeypatch.setattr(ledger, "record_obligation", lambda **kwargs: captured.append(kwargs))
    monkeypatch.setattr(ledger, "mark_attempting", lambda _oid: None)

    async def send_with_retry(**_kwargs):
        return SimpleNamespace(success=True, message_id=None, pre_send=False)

    adapter._send_with_retry = send_with_retry
    event = SimpleNamespace(
        source=SimpleNamespace(chat_id="chat", platform="telegram", thread_id=None), message_id="m1",
        text="request", ledger_message_id=None,
    )
    await adapter.send_final_ledgered(
        event, "session", "same", {"copy_block": True, "copy_block_index": 0}, reply_to=None)
    await adapter.send_final_ledgered(
        event, "session", "same", {"copy_block": True, "copy_block_index": 1}, reply_to=None)
    assert len({row["obligation_id"] for row in captured}) == 2
    assert [row["content"] for row in captured] == ["[[copy]]\nsame\n[[/copy]]"] * 2


@pytest.mark.asyncio
async def test_queued_copy_blocks_keep_distinct_ledger_rows_and_never_resend_delivered_parts(monkeypatch) -> None:
    import gateway.delivery_ledger as ledger

    runner = object.__new__(GatewayNotificationsMixin)
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "telegram"
    adapter._final_delivery_adapter = lambda _source: adapter
    adapter.gateway_runner = None
    rows = []
    sends = []
    attempts = {"copy": 0}
    monkeypatch.setattr(ledger, "ledger_enabled", lambda: True)
    monkeypatch.setattr(ledger, "record_obligation", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(ledger, "mark_attempting", lambda _oid: None)
    monkeypatch.setattr(ledger, "mark_delivered", lambda _oid, _result=None: None)
    monkeypatch.setattr(ledger, "mark_failed", lambda _oid, _error: None)

    async def send_with_retry(*, chat_id, content, reply_to, metadata):
        sends.append((content, metadata.copy()))
        if metadata.get("copy_block"):
            attempts["copy"] += 1
            return SimpleNamespace(success=attempts["copy"] > 2, message_id=None, pre_send=True, error="blocked")
        return SimpleNamespace(success=True, message_id=None, pre_send=False, error=None)

    adapter._send_with_retry = send_with_retry

    async def _no_media(*args, **kwargs):
        return False

    runner._deliver_media_from_response = _no_media
    source = SimpleNamespace(chat_id="chat", platform="telegram", thread_id=None)
    response = "same\n[[copy]]\nsame\n[[/copy]]\n[[copy]]\nsame\n[[/copy]]"
    delivered = await runner._deliver_queued_first_response(
        response, source, adapter, event_message_id="reply", session_key="session", inbound_message_id="inbound")

    # The reply text landed, so the caller must not replay the whole response: the refused
    # blocks each hold their own failed ledger row and are redelivered from there.
    assert delivered is True
    # Block 1 was refused, so block 2 is held unsent behind it instead of overtaking it.
    from gateway.copy_blocks import copy_free_text_for
    assert [content for content, _metadata in sends] == [copy_free_text_for(adapter, response), "same"]
    copy_rows = [row for row in rows if row["content"] == "[[copy]]\nsame\n[[/copy]]"]
    assert len(copy_rows) == 2
    reply_rows = [row for row in rows if row["content"] != "[[copy]]\nsame\n[[/copy]]"]
    assert len({row["obligation_id"] for row in copy_rows + reply_rows}) == 3


@pytest.mark.asyncio
async def test_copy_blocks_propagate_ephemeral_ttl_and_delete() -> None:
    adapter = object.__new__(_FakeAdapter)
    deletes = []
    adapter._schedule_ephemeral_delete = lambda *args: deletes.append(args)

    async def send_final_ledgered(event, session_key, content, metadata, **kwargs):
        return SimpleNamespace(success=True, message_id=f"id-{content}"), adapter

    adapter.send_final_ledgered = send_final_ledgered
    await adapter._send_copy_blocks(
        SimpleNamespace(source=SimpleNamespace(chat_id="chat")), "session", ["one"], {}, lambda _r: None,
        is_ephemeral_response=True, ephemeral_ttl=7,
    )
    assert deletes == [("chat", "id-one", 7)]


def test_platforms_without_plain_copy_send_keep_blocks_inline() -> None:
    from gateway.copy_blocks import copy_free_text_for, split_copy_blocks_for
    text = "Intro\n[[copy]]\n**exact** text\n[[/copy]]\nAfter\n"
    telegram = SimpleNamespace(platform="telegram")
    discord = SimpleNamespace(platform="discord")
    assert split_copy_blocks_for(telegram, text) == (copy_free_text_for(telegram, text), ["**exact** text"])
    assert split_copy_blocks_for(discord, text) == ("Intro\n**exact** text\nAfter\n", [])
    from plugins.platforms.telegram.adapter import TelegramAdapter
    assert TelegramAdapter.format_message(None, copy_free_text_for(telegram, text)) == "Intro\n> \\*\\*exact\\*\\* text\nAfter\n"
    assert copy_free_text_for(discord, text) == "Intro\n**exact** text\nAfter\n"


@pytest.mark.asyncio
async def test_failed_copy_block_holds_later_blocks_in_order(monkeypatch) -> None:
    import gateway.delivery_ledger as ledger

    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "telegram"
    adapter._final_delivery_adapter = lambda _source: adapter
    adapter.gateway_runner = None
    rows, failed, sends, results = [], [], [], []
    monkeypatch.setattr(ledger, "ledger_enabled", lambda: True)
    monkeypatch.setattr(ledger, "record_obligation", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(ledger, "mark_attempting", lambda _oid: None)
    monkeypatch.setattr(ledger, "mark_delivered", lambda _oid, _result=None: None)
    monkeypatch.setattr(ledger, "mark_failed", lambda oid, _error: failed.append(oid))

    async def send_with_retry(*, chat_id, content, reply_to, metadata):
        sends.append(content)
        return SimpleNamespace(success=content != "two", message_id=None, pre_send=True, error="blocked")

    adapter._send_with_retry = send_with_retry
    source = SimpleNamespace(chat_id="chat", platform="telegram", thread_id=None)
    event = SimpleNamespace(source=source, message_id="m", ledger_message_id="m", text="")
    await adapter._send_copy_blocks(event, "session", ["one", "two", "three", "four"], {}, results.append)

    assert sends == ["one", "two"]
    assert [row["content"] for row in rows] == [f"[[copy]]\n{b}\n[[/copy]]" for b in ("one", "two", "three", "four")]
    assert len(failed) == 3 and len(set(failed)) == 3
    assert [getattr(r, "success", None) for r in results] == [True, False, False, False]


@pytest.mark.parametrize("body", ["\nlead", "trail\n", "\r\nboth\r\n", "lone cr\r", "plain"])
def test_ledger_wrapping_round_trips_body_bytes(body) -> None:
    from gateway.copy_blocks import wrap_copy_block
    assert extract_copy_blocks(wrap_copy_block(body)) == ("", [body])


def test_new_assistant_message_starts_on_a_new_line_for_copy_markers() -> None:
    stream = CopyMarkerStreamFilter(drop_bodies=True)
    out = stream.feed("Checking now.")
    stream.message_boundary()
    out += stream.feed("[[copy]]\nPASTE BODY\n[[/copy]]\nafter\n") + stream.flush()
    assert out == "Checking now.after\n"


@pytest.mark.asyncio
async def test_inline_copy_bodies_never_become_attachments(tmp_path) -> None:
    literal = tmp_path / "literal.txt"
    literal.write_text("x")
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "discord"
    event = SimpleNamespace(source=SimpleNamespace(chat_id="c", platform="discord"), text="")
    text = f"Intro\n[[copy]]\nMEDIA:{literal}\n[[/copy]]\n"
    extracted = await adapter._extract_response_content(text, event, "", is_ephemeral_response=True)
    assert extracted.media_files == [] and extracted.local_files == []
    assert extracted.copy_blocks == []
    assert extracted.text_content == f"Intro\nMEDIA:{literal}"


@pytest.mark.asyncio
async def test_queued_inline_copy_body_never_sends_an_attachment(tmp_path) -> None:
    literal = tmp_path / "literal.txt"
    literal.write_text("x")
    runner = object.__new__(GatewayNotificationsMixin)
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "discord"
    sends, media_texts = [], []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sends.append(content)
        return SimpleNamespace(success=True, message_id="m")

    async def media_from(response, *_args, **_kwargs):
        media_texts.append(response)
        return False

    adapter.send = send
    runner._deliver_media_from_response = media_from
    source = SimpleNamespace(chat_id="chat", platform="discord", thread_id=None)
    response = f"Intro\n[[copy]]\nMEDIA:{literal}\n[[/copy]]\n"
    assert await runner._deliver_queued_first_response(response, source, adapter, event_message_id="e")
    assert sends == [f"Intro\nMEDIA:{literal}"]
    assert all("MEDIA:" not in text for text in media_texts)


@pytest.mark.asyncio
async def test_api_commentary_renders_copy_blocks_inline() -> None:
    from gateway.platforms.api_server_openai_routes import _ResponsesStream
    stream = object.__new__(_ResponsesStream)
    stream.output_index, stream.emitted_items, written = 0, [], []

    async def _noop():
        return None

    async def _write(event, payload):
        written.append(payload)

    stream.close_reasoning_item, stream.write_event = _noop, _write
    await stream.emit_commentary("Note:\n[[copy]]\nexact\n[[/copy]]\n")
    assert "[[" not in repr(stream.emitted_items) and "[[" not in repr(written)
    assert "exact" in repr(stream.emitted_items)


@pytest.mark.asyncio
async def test_interrupted_turn_keeps_partial_block_inline_and_literal() -> None:
    runner = object.__new__(GatewayTurnMixin)
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "telegram"
    adapter._streaming_tts_turn_completed = lambda *_a, **_k: False
    runner._delivery_adapter_for = lambda _source: adapter
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    event = SimpleNamespace(source=SimpleNamespace(chat_id="chat", platform="telegram"), text="")
    text = "[[copy]]\n![paste this](https://example.com/literal.png)"
    returned = await runner._hmwa_deliver_turn_response(
        event, event.source, None, "session", None, {"interrupted": True}, [], text, None, False,
    )
    extracted = await adapter._extract_response_content(returned, event, "", is_ephemeral_response=True)
    assert extracted.copy_blocks == [] and extracted.images == []
    from plugins.platforms.telegram.adapter import TelegramAdapter
    assert TelegramAdapter.format_message(None, extracted.text_content) == "> \\!\\[paste this\\]\\(https://example\\.com/literal\\.png\\)"


def test_streaming_tts_never_speaks_copy_bodies() -> None:
    from gateway.streaming_tts_consumer import StreamingTTSConsumer
    consumer = object.__new__(StreamingTTSConsumer)
    consumer._aborted = consumer._finished = False
    consumer._streamer = object()
    spoken = []
    consumer._chunker = SimpleNamespace(feed=lambda t: [t], flush=list)
    consumer._enqueue_clauses = lambda clauses, *_a, **_k: spoken.extend(clauses)
    for delta in ["before\n[[copy]]\nPaste ", "exactly.\n[[/copy]]\nafter\n"]:
        consumer.on_delta(delta)
    assert "".join(spoken) == "before\nafter\n"


@pytest.mark.parametrize("body", ["```python\nprint(1)", "~~~\nopen [[/copy]]\n", "``` \nx\n```\ny\n```"])
def test_ledger_wrapping_round_trips_bodies_ending_in_an_open_fence(body) -> None:
    from gateway.copy_blocks import wrap_copy_block
    _, blocks = extract_copy_blocks("[[copy]]\n" + body)
    for extracted in blocks:
        assert extract_copy_blocks(wrap_copy_block(extracted)) == ("", [extracted])


@pytest.mark.asyncio
async def test_held_copy_blocks_are_ledgered_before_recovery_can_sweep(monkeypatch) -> None:
    import gateway.delivery_ledger as ledger

    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "telegram"
    adapter._final_delivery_adapter = lambda _source: adapter
    adapter.gateway_runner = None
    rows, seen_at_finalize = [], []
    monkeypatch.setattr(ledger, "ledger_enabled", lambda: True)
    monkeypatch.setattr(ledger, "record_obligation", lambda **kwargs: rows.append(kwargs))
    monkeypatch.setattr(ledger, "mark_attempting", lambda _oid: None)
    monkeypatch.setattr(ledger, "mark_failed", lambda _oid, _error: None)

    async def finalize(obligation_id, result, event, delivery_adapter):
        # A recovered adapter sweeps right here: every follower must already be in the ledger.
        seen_at_finalize.append(len(rows))

    adapter._finalize_delivery_obligation = finalize

    async def send_with_retry(*, chat_id, content, reply_to, metadata):
        return SimpleNamespace(success=False, message_id=None, pre_send=True, error="send_path_degraded")

    adapter._send_with_retry = send_with_retry
    source = SimpleNamespace(chat_id="chat", platform="telegram", thread_id=None)
    event = SimpleNamespace(source=source, message_id="m", ledger_message_id="m", text="")
    results = []
    await adapter._send_copy_blocks(event, "session", ["one", "two", "three"], {}, results.append)
    assert seen_at_finalize == [3]
    assert len(results) == 3 and not any(r.success for r in results)


def test_filter_reset_replays_complete_text_without_a_held_prefix() -> None:
    stream = CopyMarkerStreamFilter()
    assert stream.feed("[[copy]]") == ""  # held: may still become a marker line
    stream.reset()
    out = stream.feed("[[copy]]\nRecovered copy.\n[[/copy]]\n") + stream.flush()
    assert out == "Recovered copy.\n"


@pytest.mark.asyncio
async def test_interrupted_streamed_turn_does_not_repeat_inline_partial_copy_text() -> None:
    runner = object.__new__(GatewayTurnMixin)
    sends = []

    async def send(chat_id, content, metadata=None, **_kwargs):
        sends.append(content)
        return SimpleNamespace(success=True, message_id="m")

    adapter = SimpleNamespace(
        platform="telegram", send=send,
        _streaming_tts_turn_completed=lambda *_a, **_k: False,
    )
    runner._delivery_adapter_for = lambda _source: adapter
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._event_thread_metadata = lambda *_args: {}

    async def no_media(_response, _event, _adapter, *, thread_metadata=None, footer_line="", footer_captioned=None):
        return False

    runner._deliver_media_from_response = no_media
    event = SimpleNamespace(source=SimpleNamespace(chat_id="chat", platform=Platform.TELEGRAM))
    returned = await runner._hmwa_deliver_turn_response(
        event, event.source, None, "session", None, {"already_sent": True, "interrupted": True}, [],
        "Before\n[[copy]]\npartial paste text", None, False,
    )
    assert returned is None
    assert sends == []  # the already-delivered preview contains the partial quote


@pytest.mark.asyncio
async def test_auto_tts_never_speaks_inline_copy_bodies() -> None:
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "discord"
    event = SimpleNamespace(source=SimpleNamespace(chat_id="c", platform="discord"), text="")
    text = "Run this:\n[[copy]]\nrm -rf build\n[[/copy]]\nThen retry.\n"
    extracted = await adapter._extract_response_content(text, event, "", is_ephemeral_response=True)
    assert "rm -rf build" in extracted.text_content  # shown inline on Discord
    spoken_text = adapter._spoken_reply_text(extracted)
    assert "rm -rf build" not in spoken_text and "Run this:" in spoken_text and "Then retry." in spoken_text


def test_only_separate_send_platforms_promise_separate_copy_messages() -> None:
    from agent.prompt_builder import PLATFORM_HINTS
    from gateway.copy_blocks import platform_sends_copy_blocks
    for platform, hint in PLATFORM_HINTS.items():
        promises = "its own plain-text message" in hint
        assert promises == platform_sends_copy_blocks(platform), platform
        if promises:
            assert all(rule in hint for rule in ("top-level", "standalone lines", "numbered lists", "bullet lists", "quotes"))


@pytest.mark.parametrize("body", ["[[as_document]]", "![literal](https://example.com/literal.png)"])
def test_crash_left_reply_keeps_copy_bodies_literal(body) -> None:
    from types import SimpleNamespace
    from gateway.run import GatewayRunner
    runner = object.__new__(GatewayRunner)
    origin = SimpleNamespace(platform="telegram", chat_id="c")
    content = f"Intro\n[[copy]]\n{body}\n[[/copy]]\n"
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": content, "timestamp": 1_700_000_000}]
    text = runner._crash_left_reply(history, 0, origin)
    assert text is not None
    assert extract_copy_blocks(text)[1] == [body]


@pytest.mark.asyncio
async def test_queued_copy_refusal_without_a_ledger_keeps_the_completion_fallback(monkeypatch) -> None:
    import gateway.delivery_ledger as ledger
    runner = object.__new__(GatewayNotificationsMixin)
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "telegram"
    adapter._final_delivery_adapter = lambda _source: adapter
    adapter.gateway_runner = None
    monkeypatch.setattr(ledger, "ledger_enabled", lambda *_a: False)

    async def send_with_retry(*, chat_id, content, reply_to, metadata):
        return SimpleNamespace(success=False, message_id=None, pre_send=True, error="send_path_degraded")

    adapter._send_with_retry = send_with_retry

    async def _no_media(*args, **kwargs):
        return False

    runner._deliver_media_from_response = _no_media
    source = SimpleNamespace(chat_id="chat", platform="telegram", thread_id=None)
    delivered = await runner._deliver_queued_first_response(
        "[[copy]]\nonly copy\n[[/copy]]", source, adapter, event_message_id="e",
        session_key="session", inbound_message_id="in")
    assert delivered is False


@pytest.mark.parametrize("drop_bodies", [False, True])
def test_message_ending_on_a_close_marker_without_newline_closes_the_block(drop_bodies) -> None:
    f = CopyMarkerStreamFilter(drop_bodies=drop_bodies)
    out = f.feed("[[copy]]\nfirst body\n[[/copy]]")
    f.message_boundary()
    out += f.feed("Next assistant message.\n") + f.flush()
    assert out == ("" if drop_bodies else "first body\n") + "Next assistant message.\n"


def test_partial_marker_still_carries_across_a_message_boundary() -> None:
    f = CopyMarkerStreamFilter()
    out = f.feed("intro\n[[co")
    f.message_boundary()
    out += f.feed("py]]\nbody\n[[/copy]]\nafter\n") + f.flush()
    assert out == "intro\nbody\nafter\n"


@pytest.mark.asyncio
async def test_refused_copy_block_is_never_resent_with_a_fallback_banner() -> None:
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = "telegram"
    sends = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sends.append(content)
        return SendResult(success=False, error="Bad Request: message rejected", retryable=False)

    adapter.send = send
    result = await adapter._send_with_retry(
        chat_id="chat", content="exact body", reply_to=None,
        metadata={"copy_block": True, "copy_block_index": 0, "plain": True})
    assert result.success is False
    assert sends == ["exact body"]


@pytest.mark.asyncio
async def test_copy_block_recovered_from_a_deleted_topic_stays_exact() -> None:
    from gateway.config import Platform
    adapter = object.__new__(_FakeAdapter)
    adapter.platform = Platform.TELEGRAM
    sends = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sends.append((content, dict(metadata or {})))
        if (metadata or {}).get("thread_id"):
            return SendResult(success=False, error="Bad Request: message thread not found", retryable=False)
        return SendResult(success=True, message_id="9")

    adapter.send = send
    result = await adapter._send_with_retry(
        chat_id="chat", content="exact body", reply_to=None,
        metadata={"copy_block": True, "plain": True, "notify": True, "thread_id": "77",
                  "telegram_dm_topic_reply_fallback": True})
    assert result.success is True
    assert sends[-1][0] == "exact body"
    assert "thread_id" not in sends[-1][1] and sends[-1][1]["copy_block"] is True


# Shape of the 2026-10-29 FIFO copy-block incident: prose, then 1 top-level copy body
# opening with an @mention, then trailing prose.
_INCIDENT_REPLY = (
    "Here's the announcement for the team channel. It isn't posted yet. Tell me \"send\" "
    "and I'll post it.\n\n"
    "[[copy]]\n"
    "@Alex starting next week, please show customers a 2-hour arrival window instead of an "
    "exact time. Let me know once the booking confirmations are updated.\n"
    "[[/copy]]\n\n"
    "I'll trim the message before it goes if anything changes."
)


@pytest.mark.asyncio
async def test_fifo_delivery_sends_exact_incident_copy_block(monkeypatch) -> None:
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import MessageEvent, SessionSource
    from gateway.session_ingress import deliver_response

    adapter = _FakeAdapter(PlatformConfig(), Platform.TELEGRAM)
    event = MessageEvent(text="draft", source=SessionSource(
        platform=Platform.TELEGRAM, chat_id="chat", thread_id="topic"), message_id="1")
    sent = []

    async def send_final(event, session, content, metadata, **kwargs):
        sent.append((content, metadata, kwargs))
        return SendResult(success=True, message_id="2"), adapter

    monkeypatch.setattr(adapter, "send_final_ledgered", send_final)
    await deliver_response(adapter, event, "incident-session", _INCIDENT_REPLY)
    _prose, blocks = extract_copy_blocks(_INCIDENT_REPLY)
    assert len(blocks) == 1
    from gateway.copy_blocks import copy_free_text_for
    assert [item[0] for item in sent] == [copy_free_text_for(adapter, _INCIDENT_REPLY).strip(), *blocks]
    assert blocks[0].startswith("@Alex")
    assert sent[0][2]["release_marker"] is False
    assert sent[1][1].items() >= {"thread_id": "topic", "notify": True,
                                 "copy_block": True, "copy_block_index": 0, "plain": True}.items()
    assert sent[1][2]["release_marker"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_copy_send_failure_logs_session_count_and_notifies(monkeypatch, caplog, raises) -> None:
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.base import MessageEvent, SessionSource

    adapter = _FakeAdapter(PlatformConfig(), Platform.TELEGRAM)
    event = MessageEvent(text="draft", source=SessionSource(
        platform=Platform.TELEGRAM, chat_id="chat", thread_id="topic"), message_id="1")
    notices, results = [], []

    async def send_final(*args, **kwargs):
        if raises:
            raise RuntimeError("transport broke")
        return SendResult(success=False, error="transport refused"), adapter

    async def send(chat_id, content, **kwargs):
        notices.append((content, kwargs))
        return SendResult(success=True, message_id="notice")

    monkeypatch.setattr(adapter, "send_final_ledgered", send_final)
    monkeypatch.setattr(adapter, "send", send)
    await adapter._send_copy_blocks(event, "incident-session", ["@Alex exact"],
                                    {"thread_id": "topic"}, results.append)
    assert len(results) == 1 and not results[0].success
    assert any(r.levelno == logging.ERROR and "incident-session" in r.message
               and "1/1" in r.message for r in caplog.records)
    assert len(notices) == 1 and "copy" in notices[0][0].lower()
    assert notices[0][1]["metadata"]["thread_id"] == "topic"
