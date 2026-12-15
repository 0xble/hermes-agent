"""Telegram DM topic-mode mixin for :class:`hermes_state.SessionDB`."""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from typing import Any, Dict, List, Optional

from hermes_state_common import _sql_preview_raw, _sql_session_last_active
from hermes_state_errors import StateDbReplacedError, is_sqlite_lock_error

# caplog tests pin the "hermes_state" logger name.
logger = logging.getLogger("hermes_state")


def _normalize_telegram_topic_profile_name(profile_name: Optional[str] = None) -> str:
    """Empty/missing → ``"default"`` (single namespace for non-multiplexed gateways).
    Multiplexed callers must pass the *routed* profile (``source.profile``), never the
    process-global active profile."""
    name = str(profile_name or "").strip()
    return name if name else "default"


# (table, column list, DDL body). profile_name leads the PK: a private chat_id is the
# user id, identical across bots sharing one state.db.
# Per-chat icon rotation window: history rows kept and recent icons the chooser avoids.
TELEGRAM_TOPIC_ICON_HISTORY_LIMIT = 12


def _rebuild_legacy_icon_tables(conn) -> None:
    """Rebuild icon tables left by the archived fork, whose shapes differ from this one.

    Legacy ``telegram_topic_icon_state`` used ``ownership IN ('auto','manual','default')`` and
    ``observed_at`` with no ``emoji``; legacy ``telegram_topic_icon_history`` had a NOT NULL
    ``custom_emoji_id`` in its primary key. ``CREATE TABLE IF NOT EXISTS`` would keep those shapes
    and every write here would fail on constraints. Manual ownership is the only state worth
    carrying forward; ``default`` collapses to ``auto`` and history is rebuilt from scratch."""
    def _columns(table: str) -> set:
        return {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")}

    state_cols = _columns("telegram_topic_icon_state")
    if state_cols and "owner" not in state_cols:
        # executescript would commit the caller's BEGIN IMMEDIATE before the rebuild,
        # leaving partial schema changes behind if this or a later migration stage fails.
        conn.execute("""
            CREATE TABLE telegram_topic_icon_state_new (
                profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL,
                thread_id TEXT NOT NULL, custom_emoji_id TEXT, emoji TEXT,
                owner TEXT NOT NULL CHECK(owner IN ('auto','manual')), updated_at REAL NOT NULL,
                PRIMARY KEY (profile_name, chat_id, thread_id)
            )
        """)
        conn.execute("""
            INSERT INTO telegram_topic_icon_state_new
                (profile_name, chat_id, thread_id, custom_emoji_id, emoji, owner, updated_at)
            SELECT profile_name, chat_id, thread_id, custom_emoji_id, NULL,
                   CASE WHEN ownership = 'manual' THEN 'manual' ELSE 'auto' END, observed_at
            FROM telegram_topic_icon_state
        """)
        conn.execute("DROP TABLE telegram_topic_icon_state")
        conn.execute("ALTER TABLE telegram_topic_icon_state_new RENAME TO telegram_topic_icon_state")
    history_cols = _columns("telegram_topic_icon_history")
    if history_cols:
        notnull = {row[1] for row in conn.execute("PRAGMA table_info('telegram_topic_icon_history')") if row[3]}
        pk = {row[1] for row in conn.execute("PRAGMA table_info('telegram_topic_icon_history')") if row[5]}
        if "custom_emoji_id" in notnull or pk:
            conn.execute("DROP TABLE telegram_topic_icon_history")


_TOPIC_TABLES = (
    (
        "telegram_dm_topic_mode",
        "profile_name, chat_id, user_id, enabled, activated_at, updated_at, "
        "has_topics_enabled, allows_users_to_create_topics, capability_checked_at, intro_message_id, pinned_message_id",
        """
                    profile_name TEXT NOT NULL DEFAULT 'default',
                    chat_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    activated_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    has_topics_enabled INTEGER,
                    allows_users_to_create_topics INTEGER,
                    capability_checked_at REAL,
                    intro_message_id TEXT,
                    pinned_message_id TEXT,
                    PRIMARY KEY (profile_name, chat_id)
                """,
    ),
    (
        "telegram_dm_topic_bindings",
        "profile_name, chat_id, thread_id, user_id, session_key, session_id, managed_mode, linked_at, updated_at",
        """
                    profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL, user_id TEXT NOT NULL, session_key TEXT NOT NULL,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    managed_mode TEXT NOT NULL DEFAULT 'auto', linked_at REAL NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY (profile_name, chat_id, thread_id)
                """,
    ),
    (
        "telegram_dm_topic_owners",
        "profile_name, chat_id, owner_key, thread_id, topic_name, status, canonical_owner_key, created_at, updated_at",
        """
                    profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL,
                    owner_key TEXT NOT NULL, thread_id TEXT, topic_name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('creating','active','unresolved','retired','conflict')),
                    canonical_owner_key TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    PRIMARY KEY (profile_name, chat_id, owner_key)
                """,
    ),
    (
        "telegram_topic_icon_state",
        "profile_name, chat_id, thread_id, custom_emoji_id, emoji, owner, updated_at",
        """
                    profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL, custom_emoji_id TEXT, emoji TEXT,
                    owner TEXT NOT NULL CHECK(owner IN ('auto','manual')), updated_at REAL NOT NULL,
                    PRIMARY KEY (profile_name, chat_id, thread_id)
                """,
    ),
    (
        "telegram_topic_icon_history",
        "profile_name, chat_id, emoji, custom_emoji_id, selected_at",
        """
                    profile_name TEXT NOT NULL DEFAULT 'default', chat_id TEXT NOT NULL,
                    emoji TEXT NOT NULL, custom_emoji_id TEXT, selected_at REAL NOT NULL
                """,
    ),
)

# Shared SELECT for the unlinked-session listing; the profile/bindings clauses are
# spliced in only when the bindings table exists.
_UNLINKED_SELECT_HEAD = f"""
                    SELECT s.*,
                        COALESCE(sp.prompt, s.system_prompt)
                            AS _system_prompt_resolved,
                        {_sql_preview_raw()},
                        {_sql_session_last_active("s")} AS last_active
                    FROM sessions s
                    LEFT JOIN system_prompts sp
                      ON sp.hash = s.system_prompt_hash
                    WHERE s.source = 'telegram'
                      AND s.user_id = ?
"""
_UNLINKED_SELECT_TAIL = """                    ORDER BY last_active DESC, s.started_at DESC
                    LIMIT ?
                    """
# sessions.profile_name is NULL/empty for legacy rows → treat as default.
_UNLINKED_SCOPE_CLAUSES = """                      AND COALESCE(NULLIF(TRIM(s.profile_name), ''), 'default') = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM telegram_dm_topic_bindings b
                          WHERE b.session_id = s.id
                      )
"""


class SessionTelegramTopicsMixin:
    """Telegram DM topic-mode tables, bindings and lookups. Read paths tolerate absent
    tables (nobody ran ``/topic``) by returning their empty value and never create them;
    pre-v3 tables left by an upgrade are self-healed on read."""

    def _topic_read(self, read, empty, *, strict=False):
        """Run ``read()``; an absent table reads as ``empty``. A pre-v3 table left by an upgrade
        (#103363) raises ``no such column: profile_name`` — heal it and retry, otherwise the
        write-only migration is never reached and topic mode silently reads as off forever.
        ``strict`` raises a held writer instead of reading it as ``empty``."""
        try:
            return read()
        except sqlite3.OperationalError as exc:
            if strict and is_sqlite_lock_error(exc):
                raise
            if "no such column: profile_name" not in str(exc):
                return empty
        try:
            self.apply_telegram_topic_migration()
        except (sqlite3.Error, StateDbReplacedError):
            logger.warning("telegram topic tables are pre-v3 and the heal failed; reading as empty", exc_info=True)
            return empty
        return read()

    def _topic_read_one(self, sql: str, params, *, strict=False):
        return self._topic_read(lambda: self._read_one(sql, params), None, strict=strict)

    def _topic_read_all(self, sql: str, params):
        return self._topic_read(lambda: self._read_all(sql, params), [])

    def apply_telegram_topic_migration(self) -> None:
        """Create Telegram DM topic-mode tables on explicit /topic opt-in. Deliberately NOT
        part of startup reconciliation: operators can upgrade and keep the old bot
        behavior until a user runs /topic. Also invoked by ``_topic_read`` to heal a
        pre-v3 table an upgrade left behind (#103363). Schema versions: v1 initial; v2 session_id FK
        ON DELETE CASCADE (pruning clears bindings); v3 ``profile_name`` on both tables so
        multiplexed gateways sharing one state.db isolate topic state per profile.
        v4 adds a stable owner registry for recurring automation topic delivery.

        See #76423.
        """
        def _do(conn):
            _rebuild_legacy_icon_tables(conn)
            for table, columns, ddl in _TOPIC_TABLES:
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({ddl})")
                have = {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')")}
                if "profile_name" in have:
                    continue
                # v1/v2 → v3. SQLite can't ALTER a PK or FK, so rebuild (also supplies v2's
                # ON DELETE CASCADE); _rebuild_table runs inside the open BEGIN IMMEDIATE so a crash
                # rolls back instead of stranding rows (#42004). A {table}_new left by an older
                # build's executescript crash is dropped first; its legacy table is still intact.
                # v1 bindings had no ON DELETE CASCADE, so pruned sessions left orphan rows that
                # the v3 FK (foreign_keys=ON on the writer) would reject — copy only live ones.
                legacy_columns = columns.replace("profile_name, ", "", 1)
                live = " WHERE EXISTS (SELECT 1 FROM sessions s WHERE s.id = session_id)" if "session_id" in columns else ""
                conn.execute(f"DROP TABLE IF EXISTS {table}_new")
                self._rebuild_table(
                    conn.cursor(), table, f"{table}_legacy", f"CREATE TABLE {table} ({ddl})",
                    f"INSERT INTO {table} ({columns}) SELECT 'default', {legacy_columns} FROM {table}_legacy{live}",
                )
            # Indexes after any rebuild: the user index needs profile_name.
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_telegram_dm_topic_bindings_session "
                "ON telegram_dm_topic_bindings(session_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_telegram_dm_topic_bindings_user "
                "ON telegram_dm_topic_bindings(profile_name, user_id, chat_id)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_telegram_dm_topic_owners_thread "
                "ON telegram_dm_topic_owners(profile_name, chat_id, thread_id)"
            )
            conn.execute(
                "INSERT INTO state_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("telegram_dm_topic_schema_version", "4"),
            )
        self._execute_write(_do)

    def enable_telegram_topic_mode(
        self, *, chat_id: str, user_id: str, profile_name: str="default", has_topics_enabled: Optional[bool]=None,
        allows_users_to_create_topics: Optional[bool]=None,
    ) -> None:
        """Enable Telegram DM topic mode for one private chat/user. Owns the explicit topic
        migration; SessionDB startup must not create these tables.

        ``profile_name`` namespaces rows under a shared multiplex ``state.db`` (issue #76423). Callers
        handling a multiplexed event must pass the routed profile from ``source.profile``, not the
        process-global active profile.
        """
        self.apply_telegram_topic_migration()
        now = time.time()
        profile_name = _normalize_telegram_topic_profile_name(profile_name)

        def _to_int(value: Optional[bool]) -> Optional[int]:
            return None if value is None else (1 if value else 0)

        self._write_sql("""
            INSERT INTO telegram_dm_topic_mode (
                profile_name, chat_id, user_id, enabled, activated_at, updated_at,
                has_topics_enabled, allows_users_to_create_topics,
                capability_checked_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_name, chat_id) DO UPDATE SET
                user_id = excluded.user_id,
                enabled = 1,
                updated_at = excluded.updated_at,
                has_topics_enabled = excluded.has_topics_enabled,
                allows_users_to_create_topics = excluded.allows_users_to_create_topics,
                capability_checked_at = excluded.capability_checked_at
            """, (profile_name, str(chat_id), str(user_id), now, now,
                  _to_int(has_topics_enabled), _to_int(allows_users_to_create_topics), now))

    def disable_telegram_topic_mode(
        self, *, chat_id: str, profile_name: str = "default", clear_bindings: bool = True
    ) -> None:
        """Disable Telegram DM topic mode for one private chat. ``clear_bindings`` also drops
        the chat's bindings so a later re-enable starts clean. Never creates the tables;
        absent tables are a no-op."""
        profile_name = _normalize_telegram_topic_profile_name(profile_name)

        def _do(conn):
            with contextlib.suppress(sqlite3.OperationalError):
                conn.execute(
                    "UPDATE telegram_dm_topic_mode SET enabled = 0, updated_at = ? "
                    "WHERE profile_name = ? AND chat_id = ?",
                    (time.time(), profile_name, str(chat_id)),
                )
                if clear_bindings:
                    conn.execute(
                        "DELETE FROM telegram_dm_topic_bindings WHERE profile_name = ? AND chat_id = ?",
                        (profile_name, str(chat_id)),
                    )
        self._execute_write(_do)

    def is_telegram_topic_mode_enabled(self, *, chat_id: str, user_id: str, profile_name: str = "default",
                                       strict: bool = False) -> bool:
        """Return whether Telegram DM topic mode is enabled for this chat/user. ``strict``: see ``_topic_read``."""
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        row = self._topic_read_one("""
                    SELECT enabled FROM telegram_dm_topic_mode
                    WHERE profile_name = ? AND chat_id = ? AND user_id = ?
                    """, (profile_name, str(chat_id), str(user_id)), strict=strict)
        return bool(row[0]) if row is not None else False

    def get_telegram_topic_binding(
        self, *, chat_id: str, thread_id: str, profile_name: str = "default"
    ) -> Optional[dict[str, Any]]:
        """Return the session binding for a Telegram DM topic, if present."""
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        row = self._topic_read_one("""
                    SELECT * FROM telegram_dm_topic_bindings
                    WHERE profile_name = ? AND chat_id = ? AND thread_id = ?
                    """, (profile_name, str(chat_id), str(thread_id)))
        return dict(row) if row else None

    def list_telegram_topic_bindings_for_chat(
        self, *, chat_id: str, profile_name: str = "default"
    ) -> list[dict[str, Any]]:
        """All bindings for one chat, newest first ([] when the table is absent)."""
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        rows = self._topic_read_all(
            "SELECT * FROM telegram_dm_topic_bindings WHERE profile_name = ? AND chat_id = ? ORDER BY updated_at DESC",
            (profile_name, str(chat_id)),
        )
        return [dict(row) for row in rows]

    def get_telegram_topic_owner(
        self, *, chat_id: str, owner_key: str, profile_name: str = "default",
    ) -> Optional[dict[str, Any]]:
        """Read one stable automation owner mapping."""
        self.apply_telegram_topic_migration()
        row = self._topic_read_one(
            """SELECT * FROM telegram_dm_topic_owners
               WHERE profile_name = ? AND chat_id = ? AND owner_key = ?""",
            (_normalize_telegram_topic_profile_name(profile_name), str(chat_id), str(owner_key)),
        )
        return dict(row) if row else None

    def get_telegram_topic_owner_for_thread(
        self, *, chat_id: str, thread_id: str, profile_name: str = "default",
    ) -> Optional[dict[str, Any]]:
        """Return the active automation owner for one numeric DM topic, if any."""
        self.apply_telegram_topic_migration()
        row = self._topic_read_one(
            """SELECT * FROM telegram_dm_topic_owners
               WHERE profile_name = ? AND chat_id = ? AND thread_id = ? AND status = 'active'""",
            (_normalize_telegram_topic_profile_name(profile_name), str(chat_id), str(thread_id)),
        )
        return dict(row) if row else None

    def resolve_telegram_topic_owner(
        self, *, chat_id: str, owner_key: str, profile_name: str = "default",
    ) -> Optional[dict[str, Any]]:
        """Follow explicit shared-owner redirects, including successive topic merges."""
        seen = set()
        while owner_key:
            if owner_key in seen:
                raise RuntimeError("Telegram topic owner redirect cycle")
            seen.add(owner_key)
            owner = self.get_telegram_topic_owner(
                chat_id=chat_id, owner_key=owner_key, profile_name=profile_name)
            if not owner or owner.get("status") != "active":
                return None
            if owner.get("thread_id"):
                return owner
            owner_key = str(owner.get("canonical_owner_key") or "")
        return None

    def reserve_telegram_topic_owner(
        self, *, chat_id: str, owner_key: str, topic_name: str, profile_name: str = "default",
    ) -> dict[str, Any]:
        """Reserve an automation owner before remote topic creation.

        The returned ``_reserved`` flag is process-local and tells the caller whether
        it won the reservation. A competing caller must not create a topic.
        """
        self.apply_telegram_topic_migration()
        now = time.time()
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        chat_id, owner_key, topic_name = map(str, (chat_id, owner_key, topic_name))

        def _do(conn):
            cur = conn.execute(
                """INSERT INTO telegram_dm_topic_owners
                   (profile_name, chat_id, owner_key, thread_id, topic_name, status, created_at, updated_at)
                   VALUES (?, ?, ?, NULL, ?, 'creating', ?, ?)
                   ON CONFLICT(profile_name, chat_id, owner_key) DO NOTHING""",
                (profile_name, chat_id, owner_key, topic_name, now, now),
            )
            row = conn.execute(
                """SELECT * FROM telegram_dm_topic_owners
                   WHERE profile_name = ? AND chat_id = ? AND owner_key = ?""",
                (profile_name, chat_id, owner_key),
            ).fetchone()
            if row is None:
                raise RuntimeError("Telegram topic owner reservation disappeared")
            result = dict(row)
            result["_reserved"] = bool(cur.rowcount)
            return result

        return self._execute_write(_do, skip_result={})

    def set_telegram_topic_owner_active(
        self, *, chat_id: str, owner_key: str, thread_id: str, topic_name: str,
        profile_name: str = "default",
    ) -> dict[str, Any]:
        """Publish the exact remote thread after a successful create/readback."""
        self.apply_telegram_topic_migration()
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        try:
            self._write_sql(
                """UPDATE telegram_dm_topic_owners
                      SET thread_id = ?, topic_name = ?, status = 'active', updated_at = ?
                    WHERE profile_name = ? AND chat_id = ? AND owner_key = ? AND status = 'creating'""",
                (str(thread_id), str(topic_name), time.time(), profile_name, str(chat_id), str(owner_key)),
            )
        except sqlite3.IntegrityError as exc:
            existing = self.get_telegram_topic_owner_for_thread(
                chat_id=str(chat_id), thread_id=str(thread_id), profile_name=profile_name)
            canonical = str(existing.get("owner_key")) if existing else None
            self.set_telegram_topic_owner_state(
                chat_id=str(chat_id), owner_key=str(owner_key), status="conflict",
                canonical_owner_key=canonical, profile_name=profile_name)
            detail = f" by {canonical}" if canonical else ""
            raise RuntimeError(
                f"Telegram topic thread {thread_id} is already owned{detail}; refusing duplicate owner"
            ) from exc
        return self.get_telegram_topic_owner(chat_id=str(chat_id), owner_key=str(owner_key), profile_name=profile_name) or {}

    def set_telegram_topic_owner_shared(
        self, *, chat_id: str, owner_key: str, canonical_owner_key: str, topic_name: str,
        profile_name: str = "default",
    ) -> dict[str, Any]:
        """Record a second automation owner sharing an existing canonical owner."""
        self.apply_telegram_topic_migration()
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        self._write_sql(
            """UPDATE telegram_dm_topic_owners
                  SET thread_id = NULL, topic_name = ?, status = 'active',
                      canonical_owner_key = ?, updated_at = ?
                WHERE profile_name = ? AND chat_id = ? AND owner_key = ?
                  AND status IN ('creating', 'conflict', 'retired')""",
            (str(topic_name), str(canonical_owner_key), time.time(), profile_name,
             str(chat_id), str(owner_key)),
        )
        return self.get_telegram_topic_owner(
            chat_id=str(chat_id), owner_key=str(owner_key), profile_name=profile_name) or {}

    def set_telegram_topic_owner_state(
        self, *, chat_id: str, owner_key: str, status: str,
        canonical_owner_key: Optional[str] = None, profile_name: str = "default",
    ) -> dict[str, Any]:
        """Record conflict, unresolved, or retired routing state."""
        if status not in {"unresolved", "retired", "conflict", "active"}:
            raise ValueError("invalid Telegram topic owner state")
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        self._write_sql(
            """UPDATE telegram_dm_topic_owners SET status = ?, canonical_owner_key = ?, updated_at = ?
                WHERE profile_name = ? AND chat_id = ? AND owner_key = ?""",
            (status, canonical_owner_key, time.time(), profile_name, str(chat_id), str(owner_key)),
        )
        return self.get_telegram_topic_owner(chat_id=str(chat_id), owner_key=str(owner_key), profile_name=profile_name) or {}

    def list_live_telegram_topic_title_candidates(
        self, *, chat_id: str, topic_name: str, profile_name: str = "default",
    ) -> list[dict[str, Any]]:
        """Find exact-title, bound sessions that are live, visible, and unarchived."""
        rows = self._topic_read_all(
            """SELECT b.*, s.title, s.ended_at, s.archived, s.hidden
                 FROM telegram_dm_topic_bindings b
                 JOIN sessions s ON s.id = b.session_id
                WHERE b.profile_name = ? AND b.chat_id = ? AND s.title = ?
                  AND COALESCE(NULLIF(TRIM(s.profile_name), ''), 'default') = b.profile_name
                  AND s.ended_at IS NULL AND COALESCE(s.archived, 0) = 0
                  AND COALESCE(s.hidden, 0) = 0
                ORDER BY b.updated_at DESC""",
            (_normalize_telegram_topic_profile_name(profile_name), str(chat_id), str(topic_name)),
        )
        return [dict(row) for row in rows]

    def list_telegram_topic_title_bindings(
        self, *, chat_id: str, topic_name: str, profile_name: str = "default",
    ) -> list[dict[str, Any]]:
        """Find every exact-title binding, including stale, hidden, and archived rows."""
        rows = self._topic_read_all(
            """SELECT b.*, s.title, s.ended_at, s.archived, s.hidden,
                         COALESCE(NULLIF(TRIM(s.profile_name), ''), 'default') AS session_profile_name
                 FROM telegram_dm_topic_bindings b
                 JOIN sessions s ON s.id = b.session_id
                WHERE b.profile_name = ? AND b.chat_id = ? AND s.title = ?
                ORDER BY b.updated_at DESC""",
            (_normalize_telegram_topic_profile_name(profile_name), str(chat_id), str(topic_name)),
        )
        return [dict(row) for row in rows]

    def set_telegram_topic_binding_managed_mode(
        self, *, chat_id: str, thread_id: str, managed_mode: str,
        profile_name: str = "default",
    ) -> int:
        """Mark a bound topic's provenance without replacing its session binding."""
        if managed_mode not in {"auto", "automation", "manual"}:
            raise ValueError("invalid Telegram topic managed mode")
        self.apply_telegram_topic_migration()
        return self._write_sql(
            """UPDATE telegram_dm_topic_bindings SET managed_mode = ?, updated_at = ?
                WHERE profile_name = ? AND chat_id = ? AND thread_id = ?""",
            (managed_mode, time.time(), _normalize_telegram_topic_profile_name(profile_name), str(chat_id), str(thread_id)),
        )

    def get_telegram_topic_binding_by_session(self, *, session_id: str) -> Optional[dict[str, Any]]:
        """Reverse lookup via the UNIQUE INDEX on session_id; None when unbound."""
        row = self._topic_read_one("""
                    SELECT * FROM telegram_dm_topic_bindings
                    WHERE session_id = ?
                    """, (str(session_id),))
        return dict(row) if row else None

    def delete_telegram_topic_binding(self, *, chat_id: str, thread_id: str, profile_name: str = "default") -> int:
        """Remove the binding row for one (chat, thread) pair. Called when the Bot API confirms
        a topic was deleted externally (``Thread not found`` after the same-thread retry
        failed); otherwise ``gateway.run._recover_telegram_topic_thread_id`` keeps
        redirecting inbound messages to the dead topic. If this removes the chat's *last*
        binding, ``telegram_dm_topic_mode`` is flipped to ``enabled = 0`` in the same
        transaction, or a user who disabled topics in the Telegram client (not via
        ``/topic off``) stays stuck. Returns the number of rows deleted; absent binding or
        unmigrated tables are silent no-ops (never raise from a cleanup hot path).

        Without this prune, the stale row keeps living in ``telegram_dm_topic_bindings`` and the recovery
        logic in ``gateway.run._recover_telegram_topic_thread_id`` cheerfully redirects future inbound
        messages to the deleted topic, causing tool progress, approvals, and replies to land in the wrong
        place. Issue #31501.
        """
        chat_id, thread_id = str(chat_id), str(thread_id)
        profile_name = _normalize_telegram_topic_profile_name(profile_name)

        def _do(conn) -> int:
            try:
                deleted = conn.execute("""
                    DELETE FROM telegram_dm_topic_bindings
                    WHERE profile_name = ? AND chat_id = ? AND thread_id = ?
                    """, (profile_name, chat_id, thread_id)).rowcount or 0
            except sqlite3.OperationalError:
                return 0
            if not deleted:
                return 0
            # Last binding gone → disable topic mode in the same transaction (no
            # read-after-prune race). telegram_dm_topic_mode absent — binding prune still stands.
            with contextlib.suppress(sqlite3.OperationalError):
                remaining = conn.execute("""
                    SELECT 1 FROM telegram_dm_topic_bindings
                    WHERE profile_name = ? AND chat_id = ? LIMIT 1
                    """, (profile_name, chat_id)).fetchone()
                if remaining is None:
                    conn.execute(
                        "UPDATE telegram_dm_topic_mode SET enabled = 0, updated_at = ? "
                        "WHERE profile_name = ? AND chat_id = ?",
                        (time.time(), profile_name, chat_id),
                    )
            return deleted

        return self._execute_write(_do, skip_result=0)

    def bind_telegram_topic(
        self, *, chat_id: str, thread_id: str, user_id: str, session_key: str,
        session_id: str, managed_mode: str = "auto", profile_name: str = "default",
        only_if_unbound: bool = False, expected_session_id: Optional[str] = None, move_session: bool = False,
    ) -> bool:
        """Bind one Telegram DM topic thread to one Hermes session. A session may be linked to
        only one topic: rebinding the same pair is idempotent; linking the session to a
        different topic raises ValueError, unless ``move_session`` (a handoff moves the
        conversation) and that topic is in the same profile: its row is dropped in this transaction.
        ``only_if_unbound`` preserves an existing owner, and ``expected_session_id`` makes a rebind
        compare-and-swap: it only replaces a row still naming that id (a concurrent /new or /topic off
        that rebound or cleared the topic wins). A refused CAS returns False.
        """
        self.apply_telegram_topic_migration()
        now = time.time()
        chat_id, thread_id, user_id = str(chat_id), str(thread_id), str(user_id)
        session_key, session_id = str(session_key), str(session_id)
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        on_conflict = "DO NOTHING" if only_if_unbound else """DO UPDATE SET
                    user_id = excluded.user_id,
                    session_key = excluded.session_key,
                    session_id = excluded.session_id,
                    managed_mode = excluded.managed_mode,
                    updated_at = excluded.updated_at"""

        def _do(conn):
            if expected_session_id is not None:
                current = conn.execute(
                    "SELECT session_id FROM telegram_dm_topic_bindings "
                    "WHERE profile_name = ? AND chat_id = ? AND thread_id = ?",
                    (profile_name, chat_id, thread_id),
                ).fetchone()
                if current is None or str(current[0]) != str(expected_session_id):
                    return False
            existing_session = conn.execute("""
                SELECT profile_name, chat_id, thread_id
                FROM telegram_dm_topic_bindings
                WHERE session_id = ?
                """, (session_id,)).fetchone()
            if existing_session is not None:
                linked_profile, linked_chat, linked_thread = existing_session
                if (str(linked_profile), str(linked_chat), str(linked_thread)) != (profile_name, chat_id, thread_id):
                    if not move_session or str(linked_profile) != profile_name:  # never across profiles
                        raise ValueError("session is already linked to another Telegram topic")
                    conn.execute("DELETE FROM telegram_dm_topic_bindings WHERE session_id = ?", (session_id,))
            conn.execute(f"""
                INSERT INTO telegram_dm_topic_bindings (
                    profile_name, chat_id, thread_id, user_id, session_key, session_id,
                    managed_mode, linked_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_name, chat_id, thread_id) {on_conflict}
                """, (profile_name, chat_id, thread_id, user_id, session_key, session_id, managed_mode, now, now))
            return True
        return self._execute_write(_do, session_ids=(session_id,))

    def is_telegram_session_linked_to_topic(self, *, session_id: str) -> bool:
        """True if the session is bound to any Telegram DM topic (absent tables → False)."""
        row = self._topic_read_one("""
                    SELECT 1 FROM telegram_dm_topic_bindings
                    WHERE session_id = ?
                    LIMIT 1
                    """, (str(session_id),))
        return row is not None

    def list_unlinked_telegram_sessions_for_user(
        self, *, chat_id: str, user_id: str, profile_name: str = "default", limit: int = 10
    ) -> list[dict[str, Any]]:
        """This user's Telegram sessions not bound to a topic. Read-only: if the bindings table
        is absent, every session is unlinked and the profile-unscoped query is used.
        Scoped by ``profile_name`` so multiplexed profiles do not surface each other.

        See #76423.
        """
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        with self._read_ctx() as conn:
            try:
                rows = conn.execute(
                    _UNLINKED_SELECT_HEAD + _UNLINKED_SCOPE_CLAUSES + _UNLINKED_SELECT_TAIL,
                    (str(user_id), profile_name, int(limit)),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute(
                    _UNLINKED_SELECT_HEAD + _UNLINKED_SELECT_TAIL, (str(user_id), int(limit)),
                ).fetchall()
        return [self._rich_row(row) for row in rows]

    def get_telegram_topic_icon_state(self, chat_id: str, thread_id: str, profile_name: str = "default") -> Optional[dict[str, Any]]:
        row = self._topic_read_one(
            "SELECT custom_emoji_id, emoji, owner, updated_at FROM telegram_topic_icon_state WHERE profile_name=? AND chat_id=? AND thread_id=?",
            (_normalize_telegram_topic_profile_name(profile_name), str(chat_id), str(thread_id)),
        )
        return dict(row) if row else None

    def record_telegram_topic_icon_state(self, chat_id: str, thread_id: str, *, custom_emoji_id=None, emoji=None, owner="auto", profile_name="default") -> None:
        if owner not in {"auto", "manual"}:
            raise ValueError("owner must be auto or manual")
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        now = time.time()
        self.apply_telegram_topic_migration()
        self._write_sql("""
            INSERT INTO telegram_topic_icon_state(profile_name,chat_id,thread_id,custom_emoji_id,emoji,owner,updated_at)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(profile_name,chat_id,thread_id) DO UPDATE SET
            custom_emoji_id=excluded.custom_emoji_id, emoji=excluded.emoji, owner=excluded.owner, updated_at=excluded.updated_at
        """, (profile_name, str(chat_id), str(thread_id), custom_emoji_id, emoji, owner, now))

    def record_telegram_topic_icon_history(self, chat_id: str, *, emoji: str, custom_emoji_id=None, profile_name="default") -> None:
        self.apply_telegram_topic_migration()
        profile_name = _normalize_telegram_topic_profile_name(profile_name)
        self._write_sql("INSERT INTO telegram_topic_icon_history(profile_name,chat_id,emoji,custom_emoji_id,selected_at) VALUES(?,?,?,?,?)",
                        (profile_name, str(chat_id), str(emoji), custom_emoji_id, time.time()))
        self._write_sql(
            """DELETE FROM telegram_topic_icon_history
               WHERE profile_name=? AND chat_id=? AND rowid NOT IN (
                   SELECT rowid FROM telegram_topic_icon_history
                   WHERE profile_name=? AND chat_id=?
                   ORDER BY selected_at DESC, rowid DESC LIMIT ?
               )""",
            (
                profile_name,
                str(chat_id),
                profile_name,
                str(chat_id),
                TELEGRAM_TOPIC_ICON_HISTORY_LIMIT,
            ),
        )

    def list_recent_telegram_topic_icons(self, chat_id: str, limit: int = TELEGRAM_TOPIC_ICON_HISTORY_LIMIT, profile_name: str = "default") -> list[str]:
        try:
            with self._read_ctx() as conn:
                rows = conn.execute("SELECT emoji FROM telegram_topic_icon_history WHERE profile_name=? AND chat_id=? ORDER BY selected_at DESC, rowid DESC LIMIT ?",
                                    (_normalize_telegram_topic_profile_name(profile_name), str(chat_id), max(1, int(limit)))).fetchall()
            return [row[0] for row in rows if row[0]]
        except sqlite3.OperationalError:
            return []
