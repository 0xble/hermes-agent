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


def test_icon_history_is_profile_scoped_and_bounded(db):
    apply_telegram_topic_migration(raw_holder(db))
    for index in range(14):
        db.routing.record_topic_icon_history(
            chat_id="chat", emoji=f"e{index}", custom_emoji_id=str(index), profile_name="profile-a"
        )
    db.routing.record_topic_icon_history(chat_id="chat", emoji="other", profile_name="profile-b")

    assert list(db.routing.recent_topic_icons(chat_id="chat", limit=24, profile_name="profile-a")) == [
        *(f"e{index}" for index in range(13, 1, -1))
    ]
    assert list(db.routing.recent_topic_icons(chat_id="chat", limit=24, profile_name="profile-b")) == ["other"]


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


def test_legacy_archived_fork_icon_tables_are_rebuilt(tmp_path):
    """The archived fork left ``ownership``/``observed_at`` state rows and a NOT NULL
    ``custom_emoji_id`` history PK. Migration must rebuild both so writes succeed, keeping
    manual ownership and collapsing ``default`` to ``auto``."""
    import sqlite3

    path = tmp_path / "state.db"
    seed = open_persistence(profile_scope(home=tmp_path), eager=True)
    seed.close()
    with sqlite3.connect(path) as conn:
        # The current schema creates both tables; replace them with the archived fork's shapes.
        conn.executescript("""
            DROP TABLE IF EXISTS telegram_topic_icon_state;
            DROP TABLE IF EXISTS telegram_topic_icon_history;
            CREATE TABLE telegram_topic_icon_state (
                profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                custom_emoji_id TEXT,
                ownership TEXT NOT NULL CHECK (ownership IN ('auto','manual','default')),
                observed_at REAL NOT NULL, PRIMARY KEY (profile_name, chat_id, thread_id));
            INSERT INTO telegram_topic_icon_state VALUES
                ('default','c','1','m-id','manual',1.0), ('default','c','2','a-id','auto',1.0),
                ('default','c','3',NULL,'default',1.0);
            CREATE TABLE telegram_topic_icon_history (
                profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL,
                custom_emoji_id TEXT NOT NULL, emoji TEXT NOT NULL, selected_at REAL NOT NULL,
                PRIMARY KEY (profile_name, chat_id, custom_emoji_id));
        """)

    db = open_persistence(profile_scope(home=tmp_path))
    try:
        apply_telegram_topic_migration(raw_holder(db))
        assert db.routing.get_topic_icon_state(chat_id="c", thread_id="1").owner == "manual"
        assert db.routing.get_topic_icon_state(chat_id="c", thread_id="3").owner == "auto"
        db.routing.record_topic_icon_history(chat_id="c", emoji="x")  # custom_emoji_id=None must be accepted
        db.routing.record_topic_icon_history(chat_id="c", emoji="x")  # and duplicates are not a PK conflict
        assert list(db.routing.recent_topic_icons(chat_id="c")) == ["x", "x"]
        db.routing.record_topic_icon(chat_id="c", thread_id="9", custom_emoji_id=None, emoji="y", owner="auto")
        assert db.routing.get_topic_icon_state(chat_id="c", thread_id="9").emoji == "y"
    finally:
        db.close()
