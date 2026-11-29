"""Regression: a link unfurl must not become a second user turn.

Reproduction (Snow/adminbot, 2026-08-22 02:23:30-31Z, channel C0BF1EYUA9H):

    02:23:30.718  listener=message      ts=...409.908499  dedup_hit=False
    02:23:30.737  listener=app_mention  ts=...409.908499  dedup_hit=True
    02:23:31.675  listener=message      ts=...411.012100  dedup_hit=False
                  subtype=message_changed          <-- LEAKED

The user posted ONE message containing two Slack permalinks. While the first
copy was still resolving those permalinks (several awaits against the Slack
API), Slack's link unfurl fired `message_changed` for the same message with a
*different* event ts. That ts legitimately misses `_dedup`, so the
`_processed_message_ts` guard is the only thing standing between it and a
duplicate turn — but that guard was only populated at the very END of
`_handle_slack_message`, i.e. after the in-flight work had finished.

Result: spurious "Interrupting current task" plus the same answer twice.

The fix claims the message ts immediately after the dedup check. These tests
pin the behaviour at that seam.
"""

import asyncio
import importlib
import logging
import sys
import time
from importlib.machinery import PathFinder
from types import ModuleType
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import PlatformConfig


def _load_installed_package(name):
    if PathFinder.find_spec(name) is None:
        return None
    prefix = f"{name}."
    displaced = {
        m: sys.modules.pop(m)
        for m in tuple(sys.modules)
        if (m == name or m.startswith(prefix)) and not isinstance(sys.modules[m], ModuleType)
    }
    try:
        return importlib.import_module(name)
    except ImportError:
        sys.modules.update(displaced)
        return None


_load_installed_package("slack_bolt")
_load_installed_package("slack_sdk")

_slack_mod = importlib.import_module("plugins.platforms.slack.adapter")
SlackAdapter = _slack_mod.SlackAdapter

CHANNEL = "C0BF1EYUA9H"
TEAM = "T025KND0E"
ORIGINAL_TS = "1787365409.908499"
UNFURL_EVENT_TS = "1787365411.012100"
USER = "U0374GH838U"


def _make_adapter(delivered):
    adapter = SlackAdapter(PlatformConfig(enabled=True, token="xoxb-fake"))
    adapter._bot_user_id = "U0BCLP7DB7B"

    async def _capture(event):
        delivered.append(event)

    adapter.handle_message = _capture
    return adapter


def _original_event():
    return {
        "type": "message",
        "user": USER,
        "text": "<@U0BCLP7DB7B> see https://example.com/a and https://example.com/b",
        "channel": CHANNEL,
        "channel_type": "channel",
        "ts": ORIGINAL_TS,
        "team": TEAM,
        "client_msg_id": "cmid-1",
    }


def _unfurl_event():
    """Slack's link-unfurl edit: same message, different event ts."""
    return {
        "type": "message",
        "subtype": "message_changed",
        "channel": CHANNEL,
        "channel_type": "channel",
        "team": TEAM,
        "ts": UNFURL_EVENT_TS,
        "event_ts": UNFURL_EVENT_TS,
        "message": {
            "type": "message",
            "user": USER,
            "text": "<@U0BCLP7DB7B> see https://example.com/a and https://example.com/b",
            "ts": ORIGINAL_TS,
            "client_msg_id": "cmid-1",
            "attachments": [{"title": "unfurled"}],
        },
    }


def _body():
    return {"team_id": TEAM, "event_id": "Ev0BRUTU4GP7"}


class TestUnfurlDuringInflightMessage:
    def test_unfurl_arriving_mid_flight_does_not_create_second_turn(self):
        """THE regression: unfurl lands while the original is still awaiting."""
        delivered = []
        adapter = _make_adapter(delivered)

        release = asyncio.Event()
        entered = asyncio.Event()
        calls = {"n": 0}

        async def _slow_user_name_resolve(*a, **k):
            # Stand in for the real in-flight work. In the production
            # reproduction the first copy was resolving TWO Slack permalinks
            # (~950ms) when the unfurl arrived. Any await AFTER the point
            # where the handler has committed to delivering the event
            # reproduces the same window; `_resolve_user_name` is such an
            # await and, unlike permalink resolution, it is reached for this
            # event shape on a plain channel message.
            #
            # Only the FIRST copy parks. Otherwise a leaked second copy would
            # block here too and the test would deadlock instead of reporting
            # the duplicate.
            calls["n"] += 1
            if calls["n"] == 1:
                entered.set()
                await release.wait()
            return "richard"

        adapter._resolve_user_name = _slow_user_name_resolve

        async def scenario():
            first = asyncio.create_task(
                adapter._handle_slack_message(_original_event(), _body())
            )
            # The test is only meaningful if the first copy really is parked
            # mid-handler when the unfurl lands.
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            await asyncio.wait_for(
                adapter._handle_slack_message(_unfurl_event(), _body()),
                timeout=5.0,
            )

            release.set()
            await asyncio.wait_for(first, timeout=5.0)

        asyncio.run(scenario())

        assert len(delivered) == 1, (
            f"unfurl became a duplicate user turn ({len(delivered)} deliveries); "
            "this is the spurious-interrupt bug"
        )

    def test_unfurl_after_completion_still_suppressed(self):
        """Sequential case must keep working (the pre-existing guarantee)."""
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")

        async def scenario():
            await adapter._handle_slack_message(_original_event(), _body())
            await adapter._handle_slack_message(_unfurl_event(), _body())

        asyncio.run(scenario())
        assert len(delivered) == 1


class TestClaimDoesNotSwallowRealMessages:
    def test_a_different_message_is_unaffected(self):
        """Claiming one ts must not suppress an unrelated message."""
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")

        other = _original_event()
        other["ts"] = "1787365500.000100"
        other["client_msg_id"] = "cmid-2"

        async def scenario():
            await adapter._handle_slack_message(_original_event(), _body())
            await adapter._handle_slack_message(other, _body())

        asyncio.run(scenario())
        assert len(delivered) == 2

    def test_a_genuine_user_edit_is_still_suppressed(self):
        """A real edit of an already-answered message must not re-trigger.

        Same contract as before the fix — re-answering an edited message the
        bot already replied to was never wanted.
        """
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")

        edit = _unfurl_event()
        edit["message"]["text"] = "<@U0BCLP7DB7B> edited text"
        edit["message"]["edited"] = {"user": USER, "ts": "1787365412.000000"}

        async def scenario():
            await adapter._handle_slack_message(_original_event(), _body())
            await adapter._handle_slack_message(edit, _body())

        asyncio.run(scenario())
        assert len(delivered) == 1


class TestClaimHelperBounded:
    def test_claim_map_is_evicted_oldest_first(self):
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._PROCESSED_MESSAGE_TS_MAX = 10

        for i in range(25):
            adapter._remember_processed_message_ts(f"{i}.0")
            time.sleep(0.001)

        assert len(adapter._processed_message_ts) <= 10
        # newest survive, oldest evicted
        assert "24.0" in adapter._processed_message_ts
        assert "0.0" not in adapter._processed_message_ts

    def test_empty_ts_is_ignored(self):
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._remember_processed_message_ts("")
        assert adapter._processed_message_ts == {}


class TestClaimReleasedOnFailure:
    """A claim made by an invocation that raises must not swallow the turn.

    Trade-off pinned here: the entry-claim closes the unfurl race, but if the
    handler dies mid-enrichment while holding a fresh claim, a Slack retry or
    a user edit must still be able to re-drive the message. The wrapper in
    ``_handle_slack_message`` releases only claims taken by the failed
    invocation itself.
    """

    def test_failed_first_copy_releases_claim_so_edit_can_redrive(self):
        delivered = []
        adapter = _make_adapter(delivered)
        calls = {"n": 0}

        async def _flaky_user_name_resolve(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("slack api died mid-enrichment")
            return "richard"

        adapter._resolve_user_name = _flaky_user_name_resolve

        edit = _unfurl_event()
        edit["message"]["text"] = "<@U0BCLP7DB7B> edited text"
        edit["message"]["edited"] = {"user": USER, "ts": "1787365412.000000"}
        edit["ts"] = edit["event_ts"] = edit["message"]["edited"]["ts"]

        async def scenario():
            with pytest.raises(RuntimeError):
                await adapter._handle_slack_message(_original_event(), _body())
            # The failed invocation must not leave the ts claimed...
            assert ORIGINAL_TS not in adapter._processed_message_ts
            # ...so a user edit of the unanswered message still summons the bot.
            await adapter._handle_slack_message(edit, _body())

        asyncio.run(scenario())
        assert len(delivered) == 1

    def test_failure_does_not_release_a_preexisting_claim(self):
        """Sequential suppression survives a later failing duplicate."""
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")

        async def scenario():
            await adapter._handle_slack_message(_original_event(), _body())
            assert ORIGINAL_TS in adapter._processed_message_ts
            # A later invocation for the same ts that fails must not strip
            # the claim the successful turn already holds.
            adapter._resolve_user_name = AsyncMock(
                side_effect=RuntimeError("boom")
            )
            second = _original_event()
            second["client_msg_id"] = "cmid-replay"
            try:
                await adapter._handle_slack_message(second, _body())
            except RuntimeError:
                pass
            assert ORIGINAL_TS in adapter._processed_message_ts

        asyncio.run(scenario())
        assert len(delivered) == 1


def _set_reply_metadata(event, previous):
    event["message"].update(reply_count=4, latest_reply=UNFURL_EVENT_TS)


def _set_agent_session(event, previous):
    event["message"]["agent_session"] = {"status": "active", "title": "Thread"}


def _retain_edit_marker(event, previous):
    edit = {"user": USER, "ts": "1787365410.000000"}
    previous["edited"] = edit
    event["message"]["edited"] = edit


def _refresh_file_metadata(event, previous):
    previous["files"] = [{"id": "F123", "title": "upload", "size": 3}]
    event["message"]["files"] = [{"id": "F123", "title": "upload", "size": 4}]


def _unfurl_only(event, previous):
    """The base event already differs from its snapshot only by the unfurl attachment."""


# Each metadata-only variant mutates the unfurl event and its previous snapshot.
_METADATA_VARIANTS = {
    "reply_metadata": _set_reply_metadata,
    "agent_session": _set_agent_session,
    "retained_edit": _retain_edit_marker,
    "unfurl": _unfurl_only,
    "file_metadata": _refresh_file_metadata,
    "no_previous": _unfurl_only,
    "no_previous_retained_edit": _retain_edit_marker,
}


class TestColdCacheChanges:
    """Thread bookkeeping is not user input, even after restart or cache eviction.

    Related upstream reports: #118349 and #131688. Retained edited markers,
    agent-session status changes, and file metadata refreshes are also bookkeeping.
    """

    @pytest.mark.parametrize("variant", list(_METADATA_VARIANTS))
    def test_metadata_change_does_not_dispatch_a_user_turn(self, variant, caplog):
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")
        event = _unfurl_event()
        previous = dict(event["message"])
        previous.pop("attachments")
        event["previous_message"] = previous
        _METADATA_VARIANTS[variant](event, previous)
        if variant.startswith("no_previous"):
            event.pop("previous_message")

        with caplog.at_level(logging.INFO, logger="plugins.platforms.slack.message_changes"):
            asyncio.run(adapter._handle_slack_message(event, _body()))

        assert delivered == []
        assert ORIGINAL_TS not in adapter._processed_message_ts
        assert any(
            "Ignoring metadata-only message_changed" in record.getMessage()
            and f"message_ts={ORIGINAL_TS}" in record.getMessage()
            for record in caplog.records
        )

    @pytest.mark.parametrize("variant", ["text", "files", "edited_without_previous"])
    def test_genuine_change_dispatches_once_on_a_fresh_adapter(self, variant):
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")
        event = _unfurl_event()
        event["previous_message"] = dict(event["message"])
        if variant == "text":
            event["message"]["text"] = "<@U0BCLP7DB7B> corrected text"
        elif variant == "files":
            event["message"]["files"] = [{"id": "F_NEW", "mimetype": "text/plain"}]
        else:
            event.pop("previous_message")
            event["message"]["edited"] = {"user": USER, "ts": UNFURL_EVENT_TS}

        async def scenario():
            await adapter._handle_slack_message(event, _body())
            await adapter._handle_slack_message(event, _body())

        asyncio.run(scenario())
        assert len(delivered) == 1


class TestOldThreadRootMetadataUpdate:
    """Slack's reply-count refresh on a month-old DM thread root is not a new turn.

    Shape follows the Events API ``message_changed`` payload for a root that gained a
    reply: ``thread_ts == message.ts``, ``reply_count``/``latest_reply`` updated, the
    envelope ``ts`` newer than the root, and a ``previous_message`` snapshot. The live
    2026-10 redelivery carried a retained ``edited`` marker as well.
    """

    ROOT_TS = "1792890589.001579"
    CHANGE_TS = "1793761953.381539"
    DM = "D0CCRNV0XEC"

    def _root_update(self, *, previous: bool):
        root = {
            "type": "message", "user": USER, "text": "old opener", "ts": self.ROOT_TS,
            "thread_ts": self.ROOT_TS, "client_msg_id": "cmid-root",
            "edited": {"user": USER, "ts": "1792890600.000000"},
        }
        event = {
            "type": "message", "subtype": "message_changed", "channel": self.DM,
            "channel_type": "im", "hidden": True, "team": TEAM, "ts": self.CHANGE_TS, "event_ts": self.CHANGE_TS,
            "message": dict(root, reply_count=191, latest_reply=self.CHANGE_TS),
        }
        if previous:
            event["previous_message"] = dict(root, reply_count=190)
        return event

    @pytest.mark.parametrize("previous", [True, False])
    def test_old_root_metadata_update_is_rejected_with_a_logged_reason(self, previous, caplog):
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")

        with caplog.at_level(logging.INFO, logger="plugins.platforms.slack.message_changes"):
            asyncio.run(adapter._handle_slack_message(
                self._root_update(previous=previous), {"team_id": TEAM, "event_id": "Ev0ROOT"}))

        assert delivered == []
        assert self.ROOT_TS not in adapter._processed_message_ts
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "Ignoring metadata-only message_changed" in m and f"message_ts={self.ROOT_TS}" in m
            for m in messages)
        assert any("ingress:" in m and "subtype=message_changed" in m for m in messages)
        assert not any("old opener" in m for m in messages)

    def test_a_real_edit_of_the_same_root_still_dispatches(self):
        delivered = []
        adapter = _make_adapter(delivered)
        adapter._resolve_user_name = AsyncMock(return_value="richard")
        event = self._root_update(previous=True)
        event["message"]["text"] = "old opener, corrected"

        asyncio.run(adapter._handle_slack_message(event, {"team_id": TEAM, "event_id": "Ev0EDIT"}))

        assert len(delivered) == 1
