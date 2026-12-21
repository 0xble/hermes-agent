"""Tests for hermes_cli/loops.py — /loop recurring in-session wakeups."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest


# ──────────────────────────────────────────────────────────────────────
# Fixtures
# ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME so state_meta writes don't clobber the real one."""
    from pathlib import Path

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    from hermes_cli.goals import manager as goals
    from persistence_assembly import close_stores_under

    # These tests own fresh temporary DB files, never live process-held generations.
    # Enumerating every host FD on each open/close dominates the loop tests on macOS;
    # native retired-WAL detection is exercised by the hermes_state tests instead.
    monkeypatch.setattr("persistence.sqlite._state.darwinfds.iter_darwin_fd_targets", lambda: iter(()))
    goals._DB_CACHE.clear()
    yield home
    goals._DB_CACHE.clear()
    close_stores_under(home)


# ──────────────────────────────────────────────────────────────────────
# Interval / argument parsing
# ──────────────────────────────────────────────────────────────────────


class TestParseIntervalToken:
    def test_minutes(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("5m") == 300

    def test_seconds(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("30s") == 30

    def test_hours(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("2h") == 7200

    def test_compound(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("1h30m") == 5400

    def test_case_insensitive(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("5M") == 300

    def test_bare_number_is_not_interval(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("3") is None

    def test_prose_is_not_interval(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("check") is None
        assert parse_interval_token("") is None
        assert parse_interval_token("5x") is None

    def test_zero_rejected(self):
        from hermes_cli.loops import parse_interval_token

        assert parse_interval_token("0m") is None
        assert parse_interval_token("0s") is None


class TestParseLoopArgs:
    def test_fixed_interval(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("5m check the deploy status")
        assert p["interval_seconds"] == 300
        assert p["prompt"] == "check the deploy status"
        assert p["error"] is None

    def test_every_sugar(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("every 10m /recap")
        assert p["interval_seconds"] == 600
        assert p["prompt"] == "/recap"

    def test_self_paced(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("keep refining the failing test until the suite passes")
        assert p["interval_seconds"] is None
        assert p["prompt"].startswith("keep refining")

    def test_times_flag(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("2m poll CI --times 30")
        assert p["interval_seconds"] == 120
        assert p["prompt"] == "poll CI"
        assert p["times"] == 30

    def test_until_flag(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("5m watch the queue --until queue depth reaches zero")
        assert p["interval_seconds"] == 300
        assert p["prompt"] == "watch the queue"
        assert p["until"] == "queue depth reaches zero"

    def test_until_and_times_together(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("2m poll --times 5 --until it is green")
        assert p["times"] == 5
        assert p["until"] == "it is green"
        assert p["prompt"] == "poll"

    def test_bad_times(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("2m poll --times zero")
        assert p["error"] is not None


    def test_start_now_word_in_prompt_kept_verbatim(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("1h read the file called start-now.md")
        assert p["prompt"] == "read the file called start-now.md"

    def test_interval_only_is_error(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("5m")
        assert p["error"] is not None

    def test_empty(self):
        from hermes_cli.loops import parse_loop_args

        assert parse_loop_args("")["error"] == "empty"

    def test_prompt_with_leading_number_not_eaten(self):
        from hermes_cli.loops import parse_loop_args

        p = parse_loop_args("3 things to verify in the repo")
        assert p["interval_seconds"] is None
        assert p["prompt"].startswith("3 things")


class TestFormatInterval:
    def test_render(self):
        from hermes_cli.loops import format_interval

        assert format_interval(30) == "30s"
        assert format_interval(300) == "5m"
        assert format_interval(5400) == "1h30m"
        assert format_interval(90) == "1m30s"
        assert format_interval(0) == "0s"


# ──────────────────────────────────────────────────────────────────────
# LOOP_COMPLETE marker
# ──────────────────────────────────────────────────────────────────────


class TestResponseSignalsComplete:
    def test_marker_on_own_line(self):
        from hermes_cli.loops import response_signals_complete

        assert response_signals_complete("Deploy is live.\nLOOP_COMPLETE") is True

    def test_marker_with_trailing_period(self):
        from hermes_cli.loops import response_signals_complete

        assert response_signals_complete("done\nLOOP_COMPLETE.") is True

    def test_marker_mid_sentence_does_not_count(self):
        from hermes_cli.loops import response_signals_complete

        assert response_signals_complete("I will emit LOOP_COMPLETE when finished") is False

    def test_no_marker(self):
        from hermes_cli.loops import response_signals_complete

        assert response_signals_complete("still building") is False
        assert response_signals_complete("") is False


# ──────────────────────────────────────────────────────────────────────
# LoopState round-trip
# ──────────────────────────────────────────────────────────────────────


class TestLoopStateSerde:
    def test_round_trip(self):
        from hermes_cli.loops import LoopState

        s = LoopState(
            prompt="check CI",
            mode="interval",
            interval_seconds=300.0,
            current_delay=300.0,
            times=5,
            until="ci is green",
            ticks_fired=2,
            route={"platform": "telegram", "chat_id": "123"},
        )
        s2 = LoopState.from_json(s.to_json())
        assert s2.prompt == "check CI"
        assert s2.interval_seconds == 300.0
        assert s2.times == 5
        assert s2.until == "ci is green"
        assert s2.ticks_fired == 2
        assert s2.route == {"platform": "telegram", "chat_id": "123"}

    def test_old_row_missing_fields(self):
        from hermes_cli.loops import LoopState

        s = LoopState.from_json('{"prompt": "p"}')
        assert s.prompt == "p"
        assert s.status == "active"
        assert s.route == {}


# ──────────────────────────────────────────────────────────────────────
# Persistence
# ──────────────────────────────────────────────────────────────────────


class TestPersistence:
    def test_save_load_clear(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="sess-1")
        mgr.set("check the deploy", interval_seconds=300)
        loaded = load_loop("sess-1")
        assert loaded is not None
        assert loaded.prompt == "check the deploy"
        assert loaded.status == "active"

        assert mgr.clear() is True
        cleared = load_loop("sess-1")
        assert cleared is not None and cleared.status == "cleared"

    def test_list_active_loops(self, hermes_home):
        from hermes_cli.loops import LoopManager, list_active_loops

        LoopManager(session_id="a").set("task a", interval_seconds=60)
        mgr_b = LoopManager(session_id="b")
        mgr_b.set("task b", interval_seconds=60)
        mgr_b.pause()

        active = dict(list_active_loops())
        assert "a" in active
        assert "b" not in active

    def test_migrate_to_session(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop, migrate_loop_to_session

        LoopManager(session_id="parent").set("watch it", interval_seconds=60)
        assert migrate_loop_to_session("parent", "child", reason="compression") is True
        child = load_loop("child")
        assert child is not None and child.prompt == "watch it"
        parent = load_loop("parent")
        assert parent is not None and parent.status == "cleared"

    def test_migrate_no_source(self, hermes_home):
        from hermes_cli.loops import migrate_loop_to_session

        assert migrate_loop_to_session("nope", "child2") is False
        assert migrate_loop_to_session("same", "same") is False

    def test_migrate_does_not_clobber_child(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop, migrate_loop_to_session

        LoopManager(session_id="p2").set("parent loop", interval_seconds=60)
        LoopManager(session_id="c2").set("child loop", interval_seconds=60)
        assert migrate_loop_to_session("p2", "c2") is False
        assert load_loop("c2").prompt == "child loop"


# ──────────────────────────────────────────────────────────────────────
# Tick lifecycle
# ──────────────────────────────────────────────────────────────────────


class TestTickLifecycle:
    def test_due_immediately_on_create(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t1")
        mgr.set("poll", interval_seconds=300)
        assert mgr.is_due() is True

    def test_due_after_interval(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t2")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        assert mgr.is_due() is True

    def test_not_due_once_rescheduled(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t2a")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() + 300
        assert mgr.is_due() is False

    def test_self_paced_due_immediately_on_create(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t2c")
        state = mgr.set("keep refining")
        assert state.mode == "self_paced"
        assert mgr.is_due() is True

    def test_fire_marks_awaiting_and_blocks_refire(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t3")
        state = mgr.set("poll the build", interval_seconds=300)
        state.next_due_at = time.time() - 1
        wakeup = mgr.fire_tick()
        assert wakeup is not None
        assert "[/loop wakeup #1" in wakeup
        assert "poll the build" in wakeup
        assert "LOOP_COMPLETE" in wakeup
        assert mgr.state.awaiting_response is True
        assert mgr.is_due() is False  # can't double-fire mid-turn
        assert mgr.fire_tick() is None

    def test_wakeup_prompt_allows_quiet_no_change_reply(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t3-prompt")
        mgr.set("check the queue", interval_seconds=300)
        wakeup = mgr.fire_tick()
        assert wakeup is not None
        assert "the /loop the user set" not in wakeup
        assert "reply with exactly [SILENT] and nothing else" in wakeup
        # No-change, acknowledgement and "still waiting" ticks must stay silent, and the old
        # report-every-tick instruction must be gone (it overrode the silence contract).
        assert "plain acknowledgements" in wakeup
        assert '"still waiting"' in wakeup
        assert "one or two short lines" in wakeup
        assert "Report concisely what you found" not in wakeup

    def test_loop_reply_rules_keep_goal_silence_but_not_goal_evidence(self, hermes_home):
        """Loop wakeups share the goal contract's no-change silence paragraph verbatim, but a
        visible loop reply, including the completing one, stays one or two short lines with no
        Evidence section. Goal continuations keep their own done-with-evidence wording."""
        from hermes_cli.goals import CONTINUATION_PROMPT_TEMPLATE, _AUTONOMOUS_REPLY_RULES
        from hermes_cli.loops import WAKEUP_PROMPT_TEMPLATE, WAKEUP_PROMPT_WITH_UNTIL_TEMPLATE

        silence = _AUTONOMOUS_REPLY_RULES.split("\n", 1)[0]
        assert "The FIRST time you claim the goal is done, include an Evidence section" in CONTINUATION_PROMPT_TEMPLATE
        for template in (WAKEUP_PROMPT_TEMPLATE, WAKEUP_PROMPT_WITH_UNTIL_TEMPLATE):
            assert silence + "\n" in template
            assert "Evidence section)" not in template
            assert "with the evidence" not in template
            assert "No Evidence section" in template
            assert "say so in the same one or two short lines, then put LOOP_COMPLETE on its own line" in template

    def test_every_stored_wakeup_wording_is_still_a_quiet_wakeup(self, hermes_home):
        from hermes_cli import loops

        fields = {"tick": 3, "cadence": ", every 5m", "prompt": "check CI", "until": "CI is green"}
        for name in ("_ORIGINAL_WAKEUP_PROMPT_TEMPLATE", "_PREVIOUS_WAKEUP_PROMPT_TEMPLATE",
                     "_SILENCE_CONTRACT_WAKEUP_PROMPT_TEMPLATE", "_GOAL_RULES_WAKEUP_PROMPT_TEMPLATE"):
            for suffix in ("", "_WITH_UNTIL"):
                template = getattr(loops, name.replace("_PROMPT_TEMPLATE", f"_PROMPT{suffix}_TEMPLATE"))
                assert loops.is_quiet_wakeup_prompt(template.format(**fields)), name + suffix

    def test_until_wakeup_prompt_no_longer_demands_evidence_every_tick(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t3-until-prompt")
        mgr.set("watch the queue", interval_seconds=300, until="queue is empty")
        wakeup = mgr.fire_tick()
        assert "Stop condition: queue is empty" in wakeup
        assert "reply with exactly [SILENT] and nothing else" in wakeup
        assert "show concrete evidence of the stop condition's status" not in wakeup

    def test_slash_prompt_returned_raw(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t4")
        state = mgr.set("/recap", interval_seconds=300)
        state.next_due_at = time.time() - 1
        assert mgr.fire_tick() == "/recap"

    def test_abandon_tick_skips_without_refund(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t5")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.abandon_tick()
        assert mgr.state.awaiting_response is False
        assert mgr.state.status == "active"
        assert mgr.state.ticks_fired == 1

    def test_complete_tick_marker_stops(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t6")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        decision = mgr.complete_tick("The deploy is live.\nLOOP_COMPLETE")
        assert decision["stopped"] is True
        assert decision["status"] == "done"

    def test_complete_tick_times_cap(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t7")
        state = mgr.set("poll", interval_seconds=300, times=1)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        decision = mgr.complete_tick("still building")
        assert decision["stopped"] is True
        assert decision["status"] == "done"
        assert "1/1" in decision["message"]

    def test_complete_tick_continues_and_reschedules(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t8")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        decision = mgr.complete_tick("still building")
        assert decision["stopped"] is False
        assert decision["status"] == "active"
        assert mgr.state.awaiting_response is False
        assert mgr.state.next_due_at > time.time() + 250

    def test_complete_tick_max_ticks_pauses(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t9")
        state = mgr.set("poll", interval_seconds=300)
        state.max_ticks = 1
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        decision = mgr.complete_tick("still building")
        assert decision["stopped"] is True
        assert decision["status"] == "paused"

    @pytest.mark.parametrize("change, expected", [
        ("pause", "paused"),
        ("clear", "cleared"),
        ("stop_then_set", "active"),
    ])
    @pytest.mark.parametrize("response", ["still building", "The deploy is live.\nLOOP_COMPLETE"])
    def test_change_during_tick_survives_completion(self, hermes_home, change, expected, response):
        """A pause, stop or re-set that lands mid-tick is never overwritten by the tick's outcome."""
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="t-mid")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        other = LoopManager(session_id="t-mid")
        if change == "pause":
            other.pause("paused from another session")
        elif change == "clear":
            other.clear()
        else:
            other.clear()
            time.sleep(0.01)
            LoopManager(session_id="t-mid").set("a different task", interval_seconds=600)
        decision = mgr.complete_tick(response)
        stored = load_loop("t-mid")
        assert stored.status == expected
        assert decision["stopped"] is False
        if change == "stop_then_set":
            assert stored.prompt == "a different task"
            assert stored.awaiting_response is False

    @pytest.mark.parametrize("change, expected", [
        ("pause", "paused"),
        ("clear", "cleared"),
        ("stop_then_set", "active"),
    ])
    def test_change_before_fire_is_not_resurrected(self, hermes_home, change, expected):
        """A scheduler's preloaded manager cannot fire a loop paused, stopped or re-set since load."""
        from hermes_cli.loops import LoopManager, load_loop, save_loop

        state = LoopManager(session_id="t-pre").set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        save_loop("t-pre", state)
        scheduler = LoopManager(session_id="t-pre")
        assert scheduler.is_due()
        other = LoopManager(session_id="t-pre")
        if change == "pause":
            other.pause("paused from another session")
        elif change == "clear":
            other.clear()
        else:
            other.clear()
            time.sleep(0.01)
            LoopManager(session_id="t-pre").set("a different task", interval_seconds=600)
        assert scheduler.fire_tick() is None
        stored = load_loop("t-pre")
        assert stored.status == expected
        assert stored.awaiting_response is False
        assert stored.ticks_fired == 0
        if change == "stop_then_set":
            assert stored.prompt == "a different task"

    def test_revise_before_fire_fires_the_revised_prompt(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop, save_loop

        state = LoopManager(session_id="t-prerev").set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        save_loop("t-prerev", state)
        scheduler = LoopManager(session_id="t-prerev")
        quote = "Please switch the loop to polling the revised target"
        revised = LoopManager(session_id="t-prerev").revise(
            reason="new target", prompt="poll the revised target",
            user_quote="switch the loop to polling the revised target", user_messages=[quote])
        assert revised["ok"] is True, revised
        wakeup = scheduler.fire_tick()
        assert wakeup and "poll the revised target" in wakeup
        after = load_loop("t-prerev")
        assert after.awaiting_response is True and after.ticks_fired == 1
        assert after.prompt == "poll the revised target" and after.version == 2

    def test_prompt_revision_resets_self_paced_delay(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="t-revise-backoff")
        state = mgr.set("watch A")
        state.current_delay = 4 * 60 * 60
        state.backoff_level = 2
        state.last_response_digest = "old"
        state.next_due_at = time.time() + 4 * 60 * 60
        mgr._save()
        quote = "Please switch the loop to watching B"
        result = LoopManager(session_id="t-revise-backoff").revise(
            reason="new target", prompt="watch B", user_quote="switch the loop to watching B",
            user_messages=[quote])
        assert result["ok"] is True, result
        revised = load_loop("t-revise-backoff")
        assert revised.current_delay == 60
        assert revised.backoff_level == 0
        assert revised.last_response_digest == ""
        assert revised.next_due_at <= time.time() + 60 + 1

    def test_revise_after_fire_does_not_inherit_the_old_stop_verdict(self, hermes_home):
        """LOOP_COMPLETE answering prompt A cannot finish the loop after it was revised to B."""
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="t-oldv")
        state = mgr.set("poll prompt A", interval_seconds=300)
        state.next_due_at = time.time() - 1
        assert mgr.fire_tick()
        revised = LoopManager(session_id="t-oldv").revise(
            reason="new target", prompt="poll prompt B",
            user_quote="switch the loop to polling prompt B",
            user_messages=["Please switch the loop to polling prompt B now"])
        assert revised["ok"] is True, revised
        decision = mgr.complete_tick("All done.\nLOOP_COMPLETE")
        stored = load_loop("t-oldv")
        assert decision["stopped"] is False
        assert stored.status == "active" and stored.prompt == "poll prompt B"
        assert stored.awaiting_response is False

    def test_old_manager_completion_cannot_settle_a_new_instance_tick(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop

        old = LoopManager(session_id="t-newi")
        state = old.set("old task", interval_seconds=300)
        state.next_due_at = time.time() - 1
        assert old.fire_tick()
        LoopManager(session_id="t-newi").clear()
        time.sleep(0.01)
        fresh = LoopManager(session_id="t-newi")
        new_state = fresh.set("new task", interval_seconds=300)
        new_state.next_due_at = time.time() - 1
        assert fresh.fire_tick()
        decision = old.complete_tick("All done.\nLOOP_COMPLETE")
        stored = load_loop("t-newi")
        assert decision["stopped"] is False
        assert stored.status == "active" and stored.prompt == "new task"
        assert stored.awaiting_response is True

    def test_cadence_revise_before_fire_postpones_the_tick(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop, save_loop

        state = LoopManager(session_id="t-cad").set("poll", interval_seconds=30)
        state.next_due_at = time.time() - 1
        save_loop("t-cad", state)
        scheduler = LoopManager(session_id="t-cad")
        assert scheduler.is_due()
        revised = LoopManager(session_id="t-cad").revise(
            reason="slow down", interval_seconds=900,
            user_quote="slow the loop down to every fifteen minutes",
            user_messages=["Please slow the loop down to every fifteen minutes"])
        assert revised["ok"] is True, revised
        assert load_loop("t-cad").next_due_at > time.time() + 60
        assert scheduler.fire_tick() is None
        stored = load_loop("t-cad")
        assert stored.ticks_fired == 0 and stored.awaiting_response is False

    def test_resume_since_load_postpones_a_stale_scheduler(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop, save_loop

        state = LoopManager(session_id="t-pr").set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        save_loop("t-pr", state)
        scheduler = LoopManager(session_id="t-pr")
        assert scheduler.is_due()
        LoopManager(session_id="t-pr").pause("hold on")
        resumed = LoopManager(session_id="t-pr")
        resumed.resume()
        assert not LoopManager(session_id="t-pr").is_due()
        assert scheduler.fire_tick() is None
        stored = load_loop("t-pr")
        assert stored.ticks_fired == 0 and stored.awaiting_response is False

    def test_reset_under_a_frozen_clock_is_a_new_instance(self, hermes_home, monkeypatch):
        """Clear-then-set at the same clock reading must not let the old scheduler or tick match."""
        from hermes_cli.loops import LoopManager, load_loop, save_loop

        frozen = 1_800_000_000.0
        monkeypatch.setattr(time, "time", lambda: frozen)
        state = LoopManager(session_id="t-frz").set("old task", interval_seconds=300)
        state.next_due_at = frozen - 1
        save_loop("t-frz", state)
        scheduler = LoopManager(session_id="t-frz")
        inflight = LoopManager(session_id="t-frz")
        assert inflight.fire_tick()
        LoopManager(session_id="t-frz").clear()
        fresh = LoopManager(session_id="t-frz").set("new task", interval_seconds=300)
        assert fresh.created_at > state.created_at
        fresh.next_due_at = frozen - 1
        save_loop("t-frz", fresh)
        assert scheduler.fire_tick() is None
        decision = inflight.complete_tick("All done.\nLOOP_COMPLETE")
        stored = load_loop("t-frz")
        assert decision["stopped"] is False
        assert stored.status == "active" and stored.prompt == "new task" and stored.ticks_fired == 0

    @pytest.mark.parametrize("cap", ["times", "max_ticks"])
    @pytest.mark.parametrize("response", ["check complete", "All done.\nLOOP_COMPLETE"])
    def test_cadence_revise_mid_tick_does_not_lift_run_caps(self, hermes_home, cap, response):
        """A revise changes the definition version but never grants extra runs."""
        from hermes_cli.loops import LoopManager, load_loop, save_loop

        mgr = LoopManager(session_id="t-cap")
        state = mgr.set("poll", interval_seconds=60, times=1 if cap == "times" else 0)
        if cap == "max_ticks":
            state.max_ticks = 1
        state.next_due_at = time.time() - 1
        save_loop("t-cap", state)
        assert mgr.fire_tick()
        revised = LoopManager(session_id="t-cap").revise(
            reason="slow down", interval_seconds=120,
            user_quote="slow the loop down to every two minutes",
            user_messages=["Please slow the loop down to every two minutes"])
        assert revised["ok"] is True, revised
        decision = mgr.complete_tick(response)
        stored = load_loop("t-cap")
        expected = "done" if cap == "times" else "paused"
        assert decision["stopped"] is True and stored.status == expected
        assert stored.awaiting_response is False and stored.interval_seconds == 120

    def test_revise_during_tick_survives_completion(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="t-rev")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        stored = load_loop("t-rev")
        stored.revisions.append({"reason": "slow down"})
        stored.interval_seconds = 900.0
        from hermes_cli.loops import save_loop
        save_loop("t-rev", stored)
        mgr.complete_tick("still building")
        after = load_loop("t-rev")
        assert after.interval_seconds == 900.0
        assert after.revisions == [{"reason": "slow down"}]
        assert after.awaiting_response is False
        assert after.current_delay == 900.0
        later = LoopManager(session_id="t-rev")
        assert later.is_due(time.time() + 901)
        later.state.next_due_at = time.time() - 1
        assert later.fire_tick() is not None

    def test_revise_during_until_judge_keeps_loop_schedulable(self, hermes_home):
        """A revise landing while the --until judge runs is kept and the tick still settles."""
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="t-judge")
        state = mgr.set("poll", interval_seconds=300, until="the suite is green")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()

        def judge(*_args, **_kwargs):
            LoopManager(session_id="t-judge").revise(reason="slow down", interval_seconds=900)
            return ("continue", "not yet", False, None, False)

        with patch("hermes_cli.goals.judge_goal", side_effect=judge):
            decision = mgr.complete_tick("still red")
        after = load_loop("t-judge")
        assert decision["status"] == "active"
        assert after.interval_seconds == 900.0
        assert after.version == 2
        assert after.awaiting_response is False
        assert LoopManager(session_id="t-judge").is_due(time.time() + 86400)

    @pytest.mark.parametrize("verdict", ["done", "blocked"])
    def test_condition_revised_during_judge_discards_stale_verdict(self, hermes_home, verdict):
        """A done/blocked verdict on the old condition must not end or pause the revised loop."""
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="t-cond")
        state = mgr.set("poll", interval_seconds=300, until="the build finishes")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()

        def judge(*_args, **_kwargs):
            quote = "watch the production deploy instead"
            revised = LoopManager(session_id="t-cond").revise(
                reason="watch the deploy instead", until="production deploy finishes",
                user_quote=quote, user_messages=[quote])
            assert revised["ok"] is True
            return (verdict, "the build finished", False, None, False)

        with patch("hermes_cli.goals.judge_goal", side_effect=judge):
            decision = mgr.complete_tick("Build finished green.")
        after = load_loop("t-cond")
        assert decision["stopped"] is False
        assert after.status == "active"
        assert after.until == "production deploy finishes"
        assert after.awaiting_response is False
        assert LoopManager(session_id="t-cond").is_due(time.time() + 86400)

    def test_abandon_after_external_pause_keeps_pause(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop

        mgr = LoopManager(session_id="t-ab")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        LoopManager(session_id="t-ab").pause("paused elsewhere")
        mgr.abandon_tick()
        stored = load_loop("t-ab")
        assert stored.status == "paused"
        assert stored.ticks_fired == 1

    def test_until_judge_done_stops(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t10")
        state = mgr.set("poll", interval_seconds=300, until="the suite is green")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        with patch("hermes_cli.goals.judge_goal", return_value=("done", "suite green", False, None, False)):
            decision = mgr.complete_tick("All 500 tests passed.")
        assert decision["stopped"] is True
        assert decision["status"] == "done"

    def test_until_judge_continue_loops(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t11")
        state = mgr.set("poll", interval_seconds=300, until="the suite is green")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        with patch("hermes_cli.goals.judge_goal", return_value=("continue", "3 failures", False, None, False)):
            decision = mgr.complete_tick("3 tests still failing")
        assert decision["stopped"] is False

    @pytest.mark.parametrize("verdict", ["blocked", "needs_user", "needs_external"])
    def test_until_judge_blocked_backoffs_but_stays_active(self, hermes_home, verdict):
        """An unachievable stop condition backs off instead of pausing the loop."""
        from hermes_cli.loops import LoopManager, _NO_PROGRESS_BACKOFF_S

        mgr = LoopManager(session_id="t11b")
        state = mgr.set("poll", interval_seconds=300, until="the deleted repo's CI is green")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        with patch("hermes_cli.goals.judge_goal", return_value=(verdict, "repo no longer exists", False, None, False)):
            decision = mgr.complete_tick("The repository was deleted; there is no CI to watch.")
        assert decision["stopped"] is False
        assert decision["status"] == "active"
        assert mgr.state is not None
        assert mgr.state.status == "active"
        assert mgr.state.next_due_at >= time.time() + max(300, _NO_PROGRESS_BACKOFF_S[0]) - 1
        assert ("needs user action" if verdict == "needs_user" else "unachievable") in decision["message"]

    def test_until_judge_blocked_honors_times_cap(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t11b-cap-times")
        state = mgr.set("poll", interval_seconds=300, until="the deleted repo's CI is green", times=1)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        with patch("hermes_cli.goals.judge_goal", return_value=("blocked", "repo no longer exists", False, None, False)):
            decision = mgr.complete_tick("The repository was deleted; there is no CI to watch.")
        assert decision["stopped"] is True
        assert decision["status"] == "done"

    def test_until_judge_blocked_honors_max_ticks_cap(self, hermes_home, monkeypatch):
        from hermes_cli.loops import LoopManager

        monkeypatch.setattr("hermes_cli.loops.max_ticks_default", lambda: 1)
        mgr = LoopManager(session_id="t11b-cap-max")
        state = mgr.set("poll", interval_seconds=300, until="the deleted repo's CI is green")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        with patch("hermes_cli.goals.judge_goal", return_value=("blocked", "repo no longer exists", False, None, False)):
            decision = mgr.complete_tick("The repository was deleted; there is no CI to watch.")
        assert decision["stopped"] is True
        assert decision["status"] in {"done", "paused"}

    def test_until_judge_is_not_called_for_a_silent_tick(self, hermes_home):
        """A bare [SILENT] is the wakeup prompt's no-change reply: no evidence, so no model call."""
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t11c")
        state = mgr.set("poll", interval_seconds=300, until="the suite is green")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        with patch("hermes_cli.goals.judge_goal", side_effect=AssertionError("judge called")) as judge:
            decision = mgr.complete_tick("[SILENT]")
        judge.assert_not_called()
        assert decision["stopped"] is False
        assert decision["status"] == "active"

    def test_until_judge_error_fails_open(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="t12")
        state = mgr.set("poll", interval_seconds=300, until="green")
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        with patch("hermes_cli.goals.judge_goal", side_effect=RuntimeError("api down")):
            decision = mgr.complete_tick("some output")
        assert decision["stopped"] is False  # fail-open: keep looping


class TestSelfPacedBackoff:
    def test_superseded_self_paced_release_uses_floor_when_delay_missing(self, hermes_home):
        from copy import deepcopy
        from hermes_cli.loops import LoopManager, _get_session_db, self_paced_floor_seconds
        from hermes_cli.loops_snapshot import _release_superseded_tick

        mgr = LoopManager(session_id="sp-superseded-floor")
        mgr.set("watch the queue")
        mgr.fire_tick()
        mgr.state.current_delay = 0.0
        mgr.state.interval_seconds = 0.0
        mgr._save()
        original = deepcopy(mgr.state)
        before = time.time()
        _release_superseded_tick(mgr, original, _get_session_db())
        assert mgr.state.awaiting_response is False
        assert mgr.state.next_due_at >= before + self_paced_floor_seconds()

    def test_backoff_uses_shared_ladder_and_resets_on_change(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="sp1")
        state = mgr.set("watch the queue")  # self-paced
        floor = state.current_delay
        assert state.mode == "self_paced"

        # Tick 1: response A → delay stays at floor (change from empty digest).
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("queue depth is 5")
        assert mgr.state.current_delay == floor

        # Tick 2: same response → first shared no-progress step (15m).
        mgr.state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("queue depth is 5")
        assert mgr.state.current_delay == 15 * 60

        # Tick 3: same again → 1h.
        mgr.state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("queue depth is 5")
        assert mgr.state.current_delay == 60 * 60

        # Tick 4: same again → 4h.
        mgr.state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("queue depth is 5")
        assert mgr.state.current_delay == 4 * 60 * 60

        # Tick 5: same again → 24h cap.
        mgr.state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("queue depth is 5")
        assert mgr.state.current_delay == 24 * 60 * 60

        # Tick 6: changed response → snaps back to floor.
        mgr.state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("queue depth is 2 — draining")
        assert mgr.state.current_delay == floor

    def test_external_event_makes_one_delayed_tick_due_without_duplicates(self, hermes_home):
        from hermes_cli.loops import LoopManager, wake_loop_for_external_event

        mgr = LoopManager(session_id="external-wake")
        state = mgr.set("watch the queue")
        state.next_due_at = time.time() + 60 * 60
        state.backoff_level = 3
        mgr._save()
        assert wake_loop_for_external_event("external-wake") is True
        assert wake_loop_for_external_event("external-wake") is False
        fresh = LoopManager(session_id="external-wake")
        assert fresh.is_due()
        assert fresh.state is not None and fresh.state.backoff_level == 0
        assert fresh.fire_tick() is not None
        assert fresh.fire_tick() is None
        assert wake_loop_for_external_event("external-wake") is False
        fresh.complete_tick("changed evidence")
        assert fresh.state is not None
        fresh.state.last_fired_at = time.time() - 61
        fresh.state.next_due_at = time.time() + 60 * 60
        fresh._save()
        assert wake_loop_for_external_event("external-wake") is True

    def test_external_wake_state_survives_reload(self, hermes_home):
        from hermes_cli.loops import LoopManager, load_loop, wake_loop_for_external_event

        mgr = LoopManager(session_id="external-wake-reload")
        state = mgr.set("watch the queue")
        state.next_due_at = time.time() + 3600
        mgr._save()
        assert wake_loop_for_external_event("external-wake-reload") is True
        saved = load_loop("external-wake-reload")
        assert saved is not None
        assert saved.last_external_wake_tick == saved.ticks_fired == 0
        assert saved.backoff_level == 0

    def test_external_event_resets_blocked_until_ladder_for_interval_loops(self, hermes_home):
        from hermes_cli.loops import LoopManager, wake_loop_for_external_event

        mgr = LoopManager(session_id="external-interval-wake")
        state = mgr.set("watch the queue", interval_seconds=300, until="queue is empty")
        state.next_due_at = time.time() + 60 * 60
        state.backoff_level = 3
        state.last_response_digest = "old"
        mgr._save()
        assert wake_loop_for_external_event("external-interval-wake") is True
        fresh = LoopManager(session_id="external-interval-wake")
        assert fresh.state is not None
        assert fresh.state.backoff_level == 0
        assert fresh.state.last_response_digest == ""
        assert fresh.state.current_delay == 300

    def test_backoff_treats_consecutive_silent_wakeups_as_unchanged(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="sp-silent")
        state = mgr.set("watch the queue")
        _floor = state.current_delay

        for _ in range(2):
            mgr.state.next_due_at = time.time() - 1
            mgr.fire_tick()
            mgr.complete_tick("[SILENT]")

        assert mgr.state.current_delay == 15 * 60

    def test_backoff_treats_every_silence_marker_form_as_unchanged(self, hermes_home):
        """The digest uses the judge skip's marker set, so NO_REPLY and '[SILENT].' back off too."""
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="sp-silent-forms")
        state = mgr.set("watch the queue")
        _floor = state.current_delay

        for reply in ("[SILENT]", "NO_REPLY", "[SILENT].", " no reply ", "NO_REPLY"):
            mgr.state.next_due_at = time.time() - 1
            mgr.fire_tick()
            mgr.complete_tick(reply)

        assert mgr.state.current_delay == 24 * 60 * 60

    def test_timestamp_only_changes_do_not_reset(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="sp2")
        state = mgr.set("watch")
        _floor = state.current_delay
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("Still building. Checked at 14:02:33")
        mgr.state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.complete_tick("Still building. Checked at 14:07:33")
        assert mgr.state.current_delay == 15 * 60  # digest ignored the clock


# ──────────────────────────────────────────────────────────────────────
# Controls (pause/resume/clear) + min interval + status
# ──────────────────────────────────────────────────────────────────────


class TestControls:
    def test_min_interval_enforced(self, hermes_home):
        from hermes_cli.loops import LoopManager, min_interval_seconds

        mgr = LoopManager(session_id="c1")
        state = mgr.set("poll", interval_seconds=1)
        assert state.interval_seconds >= min_interval_seconds()

    def test_pause_resume(self, hermes_home):
        from hermes_cli.loops import LoopManager, self_paced_floor_seconds

        mgr = LoopManager(session_id="c2")
        state = mgr.set("poll")
        state.next_due_at = time.time() - 1
        mgr.pause()
        assert mgr.is_active() is False
        assert mgr.is_due() is False
        assert mgr.state is not None
        mgr.state.backoff_level = 3
        mgr.state.current_delay = 4 * 60 * 60
        mgr.state.last_response_digest = "old"
        mgr._save()
        mgr.resume()
        assert mgr.is_active() is True
        assert mgr.state.backoff_level == 0
        assert mgr.state.current_delay == self_paced_floor_seconds()
        assert mgr.state.last_response_digest == ""

    def test_paused_mid_tick_clears_awaiting(self, hermes_home):
        from hermes_cli.loops import LoopManager

        mgr = LoopManager(session_id="c3")
        state = mgr.set("poll", interval_seconds=300)
        state.next_due_at = time.time() - 1
        mgr.fire_tick()
        mgr.pause(reason="user-interrupted")
        assert mgr.state.awaiting_response is False

    def test_control_fence_is_assigned_by_the_save_chokepoint(self, hermes_home):
        """Every control bumps the stored fence; a definition-only revise and the tick's own
        claim/start do not; a stale cached copy can never write an older fence back."""
        from hermes_cli.loops import LoopManager, load_loop, loop_control_generation

        mgr = LoopManager(session_id="c4")
        mgr.set("poll", interval_seconds=300)
        gens = [load_loop("c4").control_generation]
        stale = LoopManager(session_id="c4")
        for control in (lambda m: m.pause(), lambda m: m.resume(), lambda m: m.clear()):
            control(LoopManager(session_id="c4"))
            gens.append(load_loop("c4").control_generation)
        assert gens == sorted(set(gens)), gens
        stale.state.status = "active"
        stale._save()  # stale whole-row saves must not revive a newer clear or advance its fence
        assert load_loop("c4").status == "cleared"
        assert load_loop("c4").control_generation == gens[-1]
        assert loop_control_generation("c4", default=None) is None  # retired: sync fence fails closed

        fresh = LoopManager(session_id="c5")
        fresh.set("poll", interval_seconds=300)
        before = load_loop("c5").control_generation
        assert fresh.fire_tick()
        assert fresh.state.claim_phase == "started"
        assert fresh.revise(reason="slower", interval_seconds=600)["ok"]
        assert load_loop("c5").control_generation == before



# ──────────────────────────────────────────────────────────────────────
# /goal mixing
# ──────────────────────────────────────────────────────────────────────


class TestGoalMixing:
    def test_active_goal_blocks_tick(self, hermes_home):
        from hermes_cli.goals import GoalManager
        from hermes_cli.loops import goal_blocks_loop_tick

        GoalManager(session_id="g1").set("finish the migration")
        assert goal_blocks_loop_tick("g1") is True

    def test_no_goal_does_not_block(self, hermes_home):
        from hermes_cli.loops import goal_blocks_loop_tick

        assert goal_blocks_loop_tick("g2") is False

    def test_paused_goal_does_not_block(self, hermes_home):
        from hermes_cli.goals import GoalManager
        from hermes_cli.loops import goal_blocks_loop_tick

        gm = GoalManager(session_id="g3")
        gm.set("finish it")
        gm.pause()
        assert goal_blocks_loop_tick("g3") is False

    def test_parked_goal_does_not_block(self, hermes_home):
        from hermes_cli.goals import GoalManager
        from hermes_cli.loops import goal_blocks_loop_tick

        gm = GoalManager(session_id="g4")
        gm.set("finish it")
        gm.wait_for_seconds(3600, reason="waiting on CI")
        assert goal_blocks_loop_tick("g4") is False


# ──────────────────────────────────────────────────────────────────────
# dispatch_loop_command (shared slash handler)
# ──────────────────────────────────────────────────────────────────────


class TestDispatchLoopCommand:

    @pytest.mark.parametrize("goal_status", ["active", "waiting", "paused", "done", "absent"])
    def test_set_warning_matches_goal_deferral(self, hermes_home, goal_status):
        from hermes_cli.goals import GoalManager
        from hermes_cli.loops import LoopManager, dispatch_loop_command, goal_blocks_loop_tick, load_loop

        goal = GoalManager(session_id="d-goal")
        if goal_status != "absent":
            goal.set("ship the release")
        if goal_status == "waiting":
            goal.wait_for_seconds(3600, reason="waiting on CI")
        elif goal_status == "paused":
            goal.pause()
        elif goal_status == "done":
            goal.mark_done("release shipped")
        result = dispatch_loop_command(LoopManager(session_id="d-goal"), "5m check CI")
        stored = load_loop("d-goal")
        assert result["created"] is True
        assert stored is not None
        assert goal_blocks_loop_tick("d-goal") is (goal_status == "active")
        if goal_status == "active":
            assert "loop ticks defer now" in result["output"]
            assert "only while the goal is actively taking turns" in result["output"]
            assert "parked/waiting, paused, or done" in result["output"]
            assert stored.goal_warning and stored.goal_warning in result["output"]
        else:
            assert stored.goal_warning is None
            assert "loop ticks defer" not in result["output"]

    def test_create_self_paced(self, hermes_home):
        from hermes_cli.loops import LoopManager, dispatch_loop_command

        mgr = LoopManager(session_id="d2")
        result = dispatch_loop_command(mgr, "keep fixing the tests")
        assert result["created"] is True
        assert "Self-paced" in result["output"]

    def test_create_fires_immediately(self, hermes_home):
        from hermes_cli.loops import LoopManager, dispatch_loop_command

        mgr = LoopManager(session_id="d2a")
        result = dispatch_loop_command(mgr, "1h check the deploy")
        assert result["created"] is True
        assert "Loop set" in result["output"]
        assert "fires now" in result["output"]
        assert mgr.is_due() is True

    def test_status_empty(self, hermes_home):
        from hermes_cli.loops import LoopManager, dispatch_loop_command

        mgr = LoopManager(session_id="d3")
        result = dispatch_loop_command(mgr, "")
        assert result["created"] is False
        assert "No loop set" in result["output"]

    @pytest.mark.parametrize("word", ["stop", "clear", "cancel", "off"])
    def test_pause_resume_stop(self, hermes_home, word):
        from agent.notice_style import ContextNotice
        from hermes_cli.loops import LoopManager, dispatch_loop_command

        mgr = LoopManager(session_id="d4")
        dispatch_loop_command(mgr, "5m poll")
        assert "paused" in dispatch_loop_command(mgr, "pause")["output"].lower()
        assert "resumed" in dispatch_loop_command(mgr, "resume")["output"].lower()
        notice = dispatch_loop_command(mgr, word)["output"]
        assert isinstance(notice, ContextNotice)
        assert "stopped" in notice.lower()
        assert "No active loop" in dispatch_loop_command(mgr, "stop")["output"]

    def test_route_stored(self, hermes_home):
        from hermes_cli.loops import LoopManager, dispatch_loop_command, load_loop

        mgr = LoopManager(session_id="d5")
        route = {"platform": "telegram", "chat_id": "42", "chat_type": "private"}
        dispatch_loop_command(mgr, "5m ping", route=route)
        assert load_loop("d5").route == route


    def test_bad_times_error(self, hermes_home):
        from hermes_cli.loops import LoopManager, dispatch_loop_command

        mgr = LoopManager(session_id="d7")
        result = dispatch_loop_command(mgr, "5m poll --times banana")
        assert result["created"] is False
        assert "--times" in result["output"]


# ──────────────────────────────────────────────────────────────────────
# Command registry
# ──────────────────────────────────────────────────────────────────────




# ──────────────────────────────────────────────────────────────────────
# state_meta.list_prefix
# ──────────────────────────────────────────────────────────────────────


class TestListMetaPrefix:
    def test_prefix_scan(self, hermes_home):
        from persistence_assembly import open_persistence, profile_scope

        with open_persistence(profile_scope()) as store:
            store.state_meta.set("lmp-test:aaa", "1")
            store.state_meta.set("lmp-test:bbb", "2")
            store.state_meta.set("other:aaa", "3")
            rows = {entry.key: entry.value for entry in store.state_meta.list_prefix("lmp-test:")}
        assert rows == {"lmp-test:aaa": "1", "lmp-test:bbb": "2"}

    def test_wildcards_escaped(self, hermes_home):
        from persistence_assembly import open_persistence, profile_scope

        with open_persistence(profile_scope()) as store:
            store.state_meta.set("pre%fix:x", "1")
            store.state_meta.set("prefix:y", "2")
            assert [(entry.key, entry.value) for entry in store.state_meta.list_prefix("pre%")] == [("pre%fix:x", "1")]
