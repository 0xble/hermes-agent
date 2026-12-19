"""Automatic title rejection does not change manual title authority or numeric subjects."""

import pytest

from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE, TitleSource
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session


def _open(tmp_path):
    return open_persistence(profile_scope(home=tmp_path))


def _source(db, session_id):
    source = db.sessions.get_title_source(session_id)
    return None if source is None else source.value


@pytest.mark.parametrize("existing,candidate,expected", [
    ("INFLUENCE AND PERSUASION #2", "Influence and Persuasion", True),
    ("Review PR #586", "Review PR #597", False),
    ("Review PR #586", "review pr #586", True),
    ("Review PR #586 #2", "Review PR #586", True),
    ("Influence and Persuasion", "Influence and Persuasion #3", False),
    ("Straße #2", "STRASSE", True),
    ("100%_Ready #2", "100%_Ready", True),
    ("100XXReady #2", "100%_Ready", False),
    ("Research #two", "Research", False),
])
def test_auto_title_collision_lookup(tmp_path, existing, candidate, expected):
    with _open(tmp_path) as db:
        seed_session(db, "taken", "telegram")
        db.sessions.set_title("taken", existing)
        seed_session(db, "active", "telegram")
        assert db.sessions.auto_title_collides(candidate, excluding="active") is expected
        assert db.sessions.auto_title_collides(candidate, excluding="taken") is False


def test_manual_titles_can_still_share_a_subject(tmp_path):
    with _open(tmp_path) as db:
        for session_id in ("first", "second"):
            seed_session(db, session_id, "telegram")
            db.sessions.set_title_in_lineage(session_id, "Shared Manual Subject")
        assert db.sessions.get_title("first") == "Shared Manual Subject"
        assert db.sessions.get_title("second") == "Shared Manual Subject #2"
        assert _source(db, "second") == "user"


@pytest.mark.parametrize("first, second, first_writer, expected", [
    ("Q3 Billing", "q3 billing", "a", {"a": "Q3 Billing"}),
    ("Q3 Billing", "q3 billing", "b", {"b": "q3 billing"}),
    ("Q3 Billing #2", "Q3 Billing", "a", {"a": "Q3 Billing #2"}),
    ("Q3 Billing #2", "Q3 Billing", "b", {"a": "Q3 Billing #2", "b": "Q3 Billing"}),
    ("Straße", "STRASSE", "a", {"a": "Straße"}),
    ("Straße", "STRASSE", "b", {"b": "STRASSE"}),
])
def test_concurrent_final_titles_respect_collision_contract_after_stale_checks(
    tmp_path, first, second, first_writer, expected,
):
    """Both reads are stale, then exercise each write order without relying on scheduling.

    Only a stored alias loses its suffix. A numbered candidate after an unnumbered
    title is a distinct subject, but an unnumbered candidate after an alias collides.
    """
    import threading
    from unittest.mock import patch
    from agent.title_generator import auto_title_session

    with _open(tmp_path) as db:
        for session_id in ("a", "b"):
            seed_session(db, session_id, "telegram")
        checked = threading.Barrier(2, timeout=10)
        first_written = threading.Event()
        real_check = db.sessions.auto_title_collides
        real_write = db.sessions.set_auto_title
        read_results = {}

        def stale_check(title, *, excluding=None):
            result = real_check(title, excluding=excluding)
            read_results[excluding] = result
            checked.wait()
            return result

        def ordered_write(session_id, title, **kwargs):
            if session_id != first_writer:
                assert first_written.wait(10), "first title write did not finish"
            try:
                return real_write(session_id, title, **kwargs)
            finally:
                if session_id == first_writer:
                    first_written.set()

        titles = {"a": first, "b": second}
        with patch.object(db.sessions, "auto_title_collides", side_effect=stale_check), \
             patch.object(db.sessions, "set_auto_title", side_effect=ordered_write), \
             patch("agent.title_generator.generate_title",
                   side_effect=lambda message, **_: titles[message]):
            workers = [threading.Thread(target=auto_title_session, args=(db, sid, sid)) for sid in ("a", "b")]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(10)
            assert all(not worker.is_alive() for worker in workers)
        assert read_results == {"a": False, "b": False}
        stored = {sid: (db.sessions.get_title(sid), _source(db, sid)) for sid in ("a", "b")}
        assert stored == {sid: (expected[sid], "llm") if sid in expected else (None, None)
                          for sid in ("a", "b")}


def test_atomic_collision_rejection_never_blocks_a_manual_title(tmp_path):
    with _open(tmp_path) as db:
        for session_id in ("a", "b"):
            seed_session(db, session_id, "telegram")
        assert db.sessions.set_auto_title("a", "Q3 Billing", source=TitleSource.LLM, reject_collision=True)
        assert not db.sessions.set_auto_title("b", "q3 billing", source=TitleSource.LLM, reject_collision=True)
        assert db.sessions.get_title("b") is None
        db.sessions.set_title("b", "q3 billing")
        assert db.sessions.get_title("b") == "q3 billing"
        assert _source(db, "b") == "user"


def test_auto_title_reclaims_an_ended_empty_visible_ghost(tmp_path):
    with _open(tmp_path) as db:
        seed_session(db, "ghost", "telegram")
        db.sessions.set_title("ghost", "Billing Review")
        db.sessions.end("ghost", "abandoned")
        seed_session(db, "active", "telegram")

        assert db.sessions.set_auto_title("active", "Billing Review", source=TitleSource.LLM, reject_collision=True)
        assert db.sessions.get_title("active") == "Billing Review"
        assert db.sessions.get_title("ghost") is None


def test_auto_title_reclaims_a_hidden_compression_ancestor(tmp_path):
    with _open(tmp_path) as db:
        seed_session(db, "ancestor", "telegram")
        db.sessions.set_title("ancestor", "Billing Review")
        db.sessions.end("ancestor", "compression")
        db.sessions.set_hidden("ancestor", True)
        seed_session(db, "continuation", "telegram", parent_session_id="ancestor")

        assert db.sessions.set_auto_title("continuation", "Billing Review", source=TitleSource.LLM, reject_collision=True)
        assert db.sessions.get_title("continuation") == "Billing Review"
        assert db.sessions.get_title("ancestor") is None


def test_auto_title_reclaims_a_retired_hidden_bot_chat(tmp_path):
    with _open(tmp_path) as db:
        seed_session(db, "retired", "telegram")
        db.sessions.set_title("retired", CANONICAL_BOT_CHAT_TITLE)
        db.sessions.set_hidden("retired", True)
        # A legacy deliberate archive kept the title and hidden flag: today's
        # set_session_archived() releases both itself, which would leave nothing
        # for set_auto_title() to reclaim.
        raw_holder(db)._execute_write(lambda conn: conn.execute(
            "UPDATE sessions SET archived = 1, auto_archived = 0 WHERE id = 'retired'"))
        seed_session(db, "replacement", "telegram")
        held = raw_holder(db)._read_one(
            "SELECT title, hidden, archived, auto_archived FROM sessions WHERE id = 'retired'", ())
        assert tuple(held) == (CANONICAL_BOT_CHAT_TITLE, 1, 1, 0)
        assert db.sessions.auto_title_collides(CANONICAL_BOT_CHAT_TITLE, excluding="replacement")

        assert db.sessions.set_auto_title(
            "replacement", CANONICAL_BOT_CHAT_TITLE, source=TitleSource.LLM, reject_collision=True,
        )
        assert db.sessions.get_title("replacement") == CANONICAL_BOT_CHAT_TITLE
        assert raw_holder(db)._read_one("SELECT title FROM sessions WHERE id = 'retired'", ())[0] is None


def test_auto_title_rejects_a_visible_legitimate_holder(tmp_path):
    with _open(tmp_path) as db:
        seed_session(db, "holder", "telegram")
        db.sessions.set_title("holder", "Billing Review #2")
        seed_session(db, "active", "telegram")

        assert not db.sessions.set_auto_title("active", "Billing Review", source=TitleSource.LLM, reject_collision=True)
        assert db.sessions.get_title("holder") == "Billing Review #2"
        assert db.sessions.get_title("active") is None


def test_auto_title_worker_reclaims_a_ghost_after_advisory_collision(tmp_path):
    from unittest.mock import patch
    from agent.title_generator import auto_title_session

    with _open(tmp_path) as db:
        seed_session(db, "ghost", "telegram")
        db.sessions.set_title("ghost", "Billing Review")
        db.sessions.end("ghost", "abandoned")
        seed_session(db, "active", "telegram")

        with patch("agent.title_generator.generate_title", return_value="Billing Review"), \
             patch("agent.title_generator._hold_until_reply_enabled", return_value=True):
            auto_title_session(
                db, "active", "Review billing", conversation_history=[
                    {"role": "user", "content": "Review billing"},
                ],
            )

        assert db.sessions.get_title("active") == "Billing Review"
        assert db.sessions.get_title("ghost") is None


def _ghost_holding(db, title):
    seed_session(db, "ghost", "telegram")
    db.sessions.set_title("ghost", title)
    db.sessions.end("ghost", "abandoned")
    seed_session(db, "active", "telegram")


def _run_held_auto_title(db, generated, message):
    from unittest.mock import patch
    from agent.title_generator import auto_title_session

    with patch("agent.title_generator.generate_title", return_value=generated), \
         patch("agent.title_generator._hold_until_reply_enabled", return_value=True):
        auto_title_session(db, "active", message, conversation_history=[{"role": "user", "content": message}])


def test_reclaimed_greeting_placeholder_stays_provisional(tmp_path):
    """A reclaimed greeting keeps derived authority, so a later substantive turn still upgrades it."""
    with _open(tmp_path) as db:
        _ghost_holding(db, "Friendly greeting")

        _run_held_auto_title(db, "Friendly greeting", "hi there")
        assert (db.sessions.get_title("active"), _source(db, "active")) == (
            "Friendly greeting", "derived",
        )

        _run_held_auto_title(db, "Billing Review", "Review billing")
        assert (db.sessions.get_title("active"), _source(db, "active")) == (
            "Billing Review", "llm",
        )


def test_reclaim_never_persists_a_junk_title(tmp_path):
    with _open(tmp_path) as db:
        _ghost_holding(db, "Slack")

        _run_held_auto_title(db, "Slack", "slack")

        assert db.sessions.get_title("active") is None
        assert _source(db, "active") is None
        assert db.sessions.get_title("ghost") == "Slack"
