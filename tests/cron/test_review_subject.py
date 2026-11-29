"""Resolve reviewed report topics only from current, unique bindings."""
import pytest

from cron.scheduler_review import _resolve_review_subject
import sqlite3

from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def subjects(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = open_persistence(profile_scope(home=tmp_path))
    # Use the production schema, including topic binding migrations.
    db.routing.prepare_topic_storage()

    def add(sid, thread, title, **flags):
        ended_at = flags.pop("ended_at", None)
        seed_session(db, sid, "telegram", title=title, **flags)
        if ended_at is not None:
            # An end stamp without a reason: no verb writes one, so stamp the column directly.
            with sqlite3.connect(tmp_path / "state.db") as conn:
                conn.execute("UPDATE sessions SET ended_at=? WHERE id=?", (ended_at, sid))
        db.routing.bind_topic(chat_id="chat", thread_id=thread, user_id="user", session_key=f"key-{sid}",
                              session_id=sid)
    yield add
    db.close()


def test_exact_thread_and_title_match(subjects):
    subjects("stripe", "139328", "Stripe Priorities")
    for subject in ("139328", "Stripe Priorities"):
        assert _resolve_review_subject({"subject": subject})["session_id"] == "stripe"
    with pytest.raises(ValueError, match="0 live topics"):
        _resolve_review_subject({"subject": "Stripe"})


def test_ambiguous_thread_or_title_is_refused(subjects):
    subjects("a", "1", "First")
    subjects("b", "2", "1")
    with pytest.raises(ValueError, match="2 live topics"):
        _resolve_review_subject({"subject": "1"})


@pytest.mark.parametrize("thread, flags", [
    ("3", {"ended_at": 1}),
    ("4", {"end_reason": "merged"}), ("5", {"archived": True}), ("6", {"hidden": True}),
])
def test_ineligible_topics_are_excluded(subjects, thread, flags):
    subjects("excluded", thread, "Excluded", **flags)
    for subject in (thread, "Excluded"):
        with pytest.raises(ValueError, match="0 live topics"):
            _resolve_review_subject({"subject": subject})


def test_excluded_threads_are_loaded_from_profile_config_and_default_empty(subjects, tmp_path):
    subjects("topic", "255600", "Report Topic")
    assert _resolve_review_subject({"subject": "255600"})["session_id"] == "topic"
    (tmp_path / "config.yaml").write_text("cron:\n  review:\n    excluded_threads: [255600]\n")
    for subject in ("255600", "Report Topic"):
        with pytest.raises(ValueError, match="0 live topics"):
            _resolve_review_subject({"subject": subject})
