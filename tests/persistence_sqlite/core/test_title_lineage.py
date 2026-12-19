import pytest

from persistence.conversation.sessions import CANONICAL_BOT_CHAT_TITLE, TitleSource
from persistence.sqlite.gateway._routes import apply_telegram_topic_migration
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def db(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    yield store
    store.close()


def test_lineage_title_reservation_uses_next_alias_atomically(db):
    seed_session(db, "one", "telegram")
    seed_session(db, "two", "telegram")
    assert db.sessions.set_title_in_lineage("one", "Shared topic") == "Shared topic"
    assert db.sessions.set_title_in_lineage("two", "Shared topic") == "Shared topic #2"
    assert db.sessions.get("one").title == "Shared topic"
    assert db.sessions.get("two").title == "Shared topic #2"


def test_user_typed_numbered_title_is_kept_when_free(db):
    seed_session(db, "a", "telegram")
    assert db.sessions.set_title_in_lineage("a", "Sprint #3") == "Sprint #3"
    assert db.sessions.get("a").title == "Sprint #3"
    assert db.sessions.get_title_source("a") is TitleSource.USER


def test_lineage_alias_respects_canonical_bot_chat_guard(db):
    seed_session(db, "bot", "cli")
    db.sessions.set_title("bot", CANONICAL_BOT_CHAT_TITLE)
    raw_holder(db)._write_sql("UPDATE sessions SET hidden = 1 WHERE id = ?", ("bot",))
    with pytest.raises(ValueError, match="canonical Bot Chat"):
        db.sessions.set_title_in_lineage("bot", "Renamed")


def test_legacy_archived_fork_icon_state_is_rebuilt(tmp_path):
    """Keep manual ownership and collapse the archived default owner to auto."""
    import sqlite3

    path = tmp_path / "state.db"
    seed = open_persistence(profile_scope(home=tmp_path), eager=True)
    seed.close()
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            DROP TABLE IF EXISTS telegram_topic_icon_state;
            CREATE TABLE telegram_topic_icon_state (
                profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                custom_emoji_id TEXT,
                ownership TEXT NOT NULL CHECK (ownership IN ('auto','manual','default')),
                observed_at REAL NOT NULL, PRIMARY KEY (profile_name, chat_id, thread_id));
            INSERT INTO telegram_topic_icon_state VALUES
                ('default','c','1','m-id','manual',1.0), ('default','c','2','a-id','auto',1.0),
                ('default','c','3',NULL,'default',1.0);
        """)

    db = open_persistence(profile_scope(home=tmp_path))
    try:
        apply_telegram_topic_migration(raw_holder(db))
        assert db.routing.get_topic_icon_state(chat_id="c", thread_id="1").owner == "manual"
        assert db.routing.get_topic_icon_state(chat_id="c", thread_id="3").owner == "auto"
        db.routing.record_topic_icon(chat_id="c", thread_id="9", custom_emoji_id=None, emoji="y", owner="auto")
        assert db.routing.get_topic_icon_state(chat_id="c", thread_id="9").emoji == "y"
    finally:
        db.close()
