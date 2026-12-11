"""Topic icon recovery accepts presentation variants, and an unsupported identity never blocks a create."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.telegram_topic_sessions import CreateIcon, TopicRequestError, _create_icon, topic_icon_id


@pytest.mark.asyncio
async def test_topic_create_and_edit_accept_catalog_presentation_variants():
    adapter = SimpleNamespace(get_forum_topic_icon_options=AsyncMock(return_value=[
        {"emoji": "⚡", "custom_emoji_id": "lightning"},
        {"emoji": "✈️", "custom_emoji_id": "plane"},
    ]))
    assert await _create_icon(adapter, "⚡️") == CreateIcon("lightning", "⚡️")
    assert await topic_icon_id(adapter, "✈") == "plane"


@pytest.mark.asyncio
async def test_unsupported_create_icon_falls_back_to_the_closest_catalog_spelling():
    adapter = SimpleNamespace(get_forum_topic_icon_options=AsyncMock(return_value=[
        {"emoji": "👨", "custom_emoji_id": "person"},
        {"emoji": "⚡", "custom_emoji_id": "lightning"},
    ]))
    icon = await _create_icon(adapter, "👨‍💻")
    assert (icon.custom_emoji_id, icon.emoji, icon.fallback) == ("person", "👨", True)
    assert "'👨‍💻'" in icon.warnings[0] and "Available icons: 👨 ⚡" in icon.warnings[0]


@pytest.mark.asyncio
async def test_unsupported_edit_icon_still_refuses_and_suggests_only_catalog_choices():
    adapter = SimpleNamespace(get_forum_topic_icon_options=AsyncMock(return_value=[
        {"emoji": "👨", "custom_emoji_id": "person"},
        {"emoji": "⚡", "custom_emoji_id": "lightning"},
    ]))
    with pytest.raises(TopicRequestError) as exc:
        await topic_icon_id(adapter, "🍕")
    assert "Closest" not in str(exc.value)
    assert "Available icons: 👨 ⚡" in str(exc.value)
