"""Session title mixin for SessionDB: sanitizing, auto/user provenance ranking, and
lineage-aware lookups."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional

from agent.message_sanitization import _sanitize_surrogates
from hermes_state_deletion import visible_session_sql
from hermes_state_common import (
    _COMPRESSION_CHILD_SQL, _RECOVERABLE_END_REASONS, _RECOVERABLE_END_REASONS_SQL,
    _non_continuation_child_sql, escape_like as _escape_like,
)

def bot_chat_title_released(archived: Any, auto_archived: Any, tip_end_reason: Optional[str]) -> bool:
    """An explicitly archived Bot Chat no longer reserves its canonical title."""
    return bool(archived) and not auto_archived and (tip_end_reason or "") not in _RECOVERABLE_END_REASONS

# caplog tests pin the "hermes_state" logger name.
logger = logging.getLogger("hermes_state")

# ASCII controls (keeping \t \n \r for the whitespace collapse), then zero-width,
# bidi override, object-replacement and interlinear-annotation code points.
_TITLE_CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_TITLE_INVISIBLE_RE = re.compile(r'[\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\ufffc\ufff9-\ufffb]')
_NUMBERED_TITLE_RE = re.compile(r'^(.*?) #(\d+)$')

# Lineage rows are "<base>" plus every "<base> #..." title. The " #" prefix is matched as a
# half-open binary range so the unique title index answers it. A LIKE pattern cannot use that
# index (LIKE folds ASCII case, the index is BINARY), so it scanned every session row, inside
# write transactions on the title paths. The range is case-sensitive, matching the index that
# decides what actually collides.
LINEAGE_TITLES_SQL = "(title = ? OR (title >= ? AND title < ?))"


def lineage_title_params(base: str) -> tuple[str, str, str]:
    """Bound values for ``LINEAGE_TITLES_SQL``: the exact base, then the ``"<base> #"`` prefix range."""
    return base, f"{base} #", f"{base} $"  # "$" is the code point after "#"


def _auto_title_matches(stored: str, candidate: str) -> bool:
    """Only a stored alias can lose its suffix, never the requested subject's number."""
    return stored.casefold() == candidate or _NUMBERED_TITLE_RE.sub(r'\1', stored).casefold() == candidate


def auto_title_holders(conn, title: str, exclude_session_id: str, columns: str = "id"):
    """Cursor over every other session holding *title* under the automatic-title equivalence
    rule. The one predicate for the collision check, the reclaim write that clears those
    holders, and the privacy projection that must see each holder the reclaim may clear."""
    # SQLite's lower()/NOCASE do not implement Unicode casefolding.
    conn.create_function("auto_title_matches", 2, _auto_title_matches, deterministic=True)
    return conn.execute(
        f"SELECT {columns} FROM sessions WHERE id != ? AND title IS NOT NULL "
        "AND auto_title_matches(title, ?)",
        (exclude_session_id or "", title.casefold()),
    )


def _auto_title_collides(conn, title: str, exclude_session_id: str) -> bool:
    """True when another session holds *title* under the automatic-title equivalence rule."""
    return auto_title_holders(conn, title, exclude_session_id, "1").fetchone() is not None


def next_title_in_lineage(conn, base_title: str) -> str:
    """Next title in a lineage ("my session" -> "my session #2") as seen by *conn*: strip any
    " #N" suffix, then increment the highest existing number."""
    match = _NUMBERED_TITLE_RE.match(base_title)
    base = match.group(1) if match else base_title
    rows = conn.execute(
        f"SELECT title FROM sessions WHERE {LINEAGE_TITLES_SQL}", lineage_title_params(base)).fetchall()
    if not rows:
        return base
    # The unnumbered original counts as #1.
    numbers = [int(m.group(2)) for m in (_NUMBERED_TITLE_RE.match(row[0]) for row in rows) if m]
    return f"{base} #{max([1, *numbers]) + 1}"


class SessionTitlesMixin:
    """Sanitizing, ranking auto/user titles, lineage-aware lookups."""

    @classmethod
    def _title_rank(cls, source: Optional[str]) -> int:
        """Rank a stored title_source. NULL (pre-provenance rows) is indistinguishable from a
        manual ``/title`` of that era, so it ranks as ``user``."""
        rank = cls._TITLE_SOURCE_RANK
        return rank[cls.TITLE_SOURCE_USER] if source is None else rank.get(str(source), 0)

    @staticmethod
    def sanitize_title(title: Optional[str]) -> Optional[str]:
        """Strip control/zero-width/bidi chars (and lone surrogates sqlite3 cannot bind),
        collapse whitespace, normalize empty to None. ValueError past MAX_TITLE_LENGTH."""
        from hermes_state import SessionDB
        if not title:
            return None
        cleaned = _TITLE_INVISIBLE_RE.sub('', _TITLE_CONTROL_RE.sub('', _sanitize_surrogates(title)))
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        if not cleaned:
            return None
        if len(cleaned) > SessionDB.MAX_TITLE_LENGTH:
            raise ValueError(f"Title too long ({len(cleaned)} chars, max {SessionDB.MAX_TITLE_LENGTH})")
        return cleaned

    def _is_compression_ancestor(self, conn, *, ancestor_id: str, descendant_id: str) -> bool:
        """True if *ancestor_id* is a compression predecessor of *descendant_id*, via the
        canonical continuation edge ``_COMPRESSION_CHILD_SQL`` (excludes delegate/branch
        children that also carry ``parent_session_id``, even under a compressed parent)."""
        if not ancestor_id or not descendant_id or ancestor_id == descendant_id:
            return False
        edge = _COMPRESSION_CHILD_SQL.format(a="child") + _non_continuation_child_sql("child.", "parent.id")
        return conn.execute(f"""
            WITH RECURSIVE ancestors(id) AS (
                SELECT ?
                UNION
                SELECT parent.id
                FROM ancestors a
                JOIN sessions child ON child.id = a.id
                JOIN sessions parent ON parent.id = child.parent_session_id
                WHERE {edge}
            )
            SELECT 1 FROM ancestors WHERE id = ? AND id != ? LIMIT 1
            """, (descendant_id, ancestor_id, descendant_id)).fetchone() is not None

    def _set_session_title(self, session_id: str, title: str, *, source: str,
                           reject_auto_collision: bool = False) -> bool:
        """Write a title, enforcing provenance precedence. A ``user`` write always lands;
        ``derived``/``llm`` land only when the row is untitled or holds strictly lower
        authority (derived upgrades to llm exactly once, nothing overwrites a user name,
        re-running the titler on an llm row is a no-op). No writer may move a hidden
        canonical Bot Chat off its title. Read and write are one compare-and-swap
        transaction, so a manual ``/title`` racing an in-flight generation is not clobbered.
        ``reject_auto_collision`` refuses an automatic title equivalent to another session's
        inside that same write transaction, so concurrent workers cannot both pass a check."""
        return bool(self._execute_write(
            lambda conn: self._set_session_title_in_transaction(
                conn, session_id, title, source=source, reject_auto_collision=reject_auto_collision,
            ),
            session_ids=(session_id,), skip_result=False))

    def _set_session_title_in_transaction(self, conn, session_id: str, title: str, *, source: str,
                                          reject_auto_collision: bool = False):
        """Reuse title rules within an authority-owned transaction; never commit here."""
        title = self.sanitize_title(title)
        is_user = source == self.TITLE_SOURCE_USER
        new_rank = self._title_rank(source) if not is_user else None
        affected = []

        current = conn.execute(
            "SELECT title, title_source, hidden FROM sessions WHERE id = ?", (session_id,),
        ).fetchone()
        if current is None:
            return []
        # The canonical Bot Chat's NAME is its identity (Bot Mode resolves it by
        # exact-title lookup on every open), so a rename orphans the conversation. Hidden
        # is the discriminator: canonical chats are born hidden; a visible session merely
        # named "Bot Chat" stays renameable. Provenance-blind.
        if ((current["title"] or "") == self.CANONICAL_BOT_CHAT_TITLE and bool(current["hidden"])
                and title != self.CANONICAL_BOT_CHAT_TITLE):
            if is_user:
                raise ValueError("This is the bot's canonical Bot Chat — its name is its "
                                 "identity, and renaming it would orphan the conversation. "
                                 "To start fresh, create a new bot instead.")
            return []
        if not is_user and current["title"] is not None and self._title_rank(current["title_source"]) >= new_rank:
            return []
        if reject_auto_collision and not is_user and title and _auto_title_collides(conn, title, session_id):
            conflicts = auto_title_holders(
                conn, title, session_id,
                f"id, title, archived, auto_archived, hidden, {self._EMPTY_SESSION_WHERE} AS ghost",
            ).fetchall()
            # The advisory read above can be stale, and reclaimable holders are not
            # legitimate automatic-title collisions. Classify every holder before
            # clearing any of them so a later legitimate holder cannot leave a partial
            # reclaim behind in this transaction.
            if any(self._title_conflict_kind(conn, session_id, conflict) == "legitimate"
                   for conflict in conflicts):
                return []
            for conflict in conflicts:
                cleared = self._resolve_title_conflict(conn, session_id, conflict["title"])
                if cleared:
                    affected.append(cleared)
        if title:
            cleared = self._resolve_title_conflict(conn, session_id, title)
            if cleared:
                affected.append(cleared)
        # CAS on the values just read (``IS`` is NULL-safe): a concurrent write between
        # the SELECT and here loses instead of being overwritten.
        changed = conn.execute(
            "UPDATE sessions SET title = ?, title_source = ? WHERE id = ? AND title IS ? AND title_source IS ?",
            (title, source if title else None, session_id, current["title"], current["title_source"]),
        ).rowcount
        return [*affected, session_id] if changed else affected

    def _title_conflict_kind(self, conn, session_id: str, conflict, title: Optional[str] = None) -> str:
        """Classify a title holder for the shared reclaim contract."""
        conflict_id = conflict["id"]
        if self._is_compression_ancestor(conn, ancestor_id=conflict_id, descendant_id=session_id):
            return "compression_ancestor"
        retired = (title or conflict["title"]) == self.CANONICAL_BOT_CHAT_TITLE and bot_chat_title_released(
            conflict["archived"], conflict["auto_archived"], conn.execute(
                "SELECT end_reason FROM sessions WHERE id = ?",
                (self._compression_tip_on(conn, conflict_id),)).fetchone()[0])
        if retired or (conflict["ghost"] and not conflict["hidden"]):
            return "reclaimable"
        return "legitimate"

    def _resolve_title_conflict(self, conn, session_id: str, title: str) -> Optional[str]:
        """Free ``title`` for ``session_id`` inside the caller's write transaction, or raise
        ValueError when another session legitimately holds it. The one place the uniqueness
        rule lives, shared by renames and the API server's create-with-title. Returns the id
        whose title was cleared (an affected row for mutation receipts), else None."""
        conflict = conn.execute(
            f"SELECT id, archived, auto_archived, hidden, {self._EMPTY_SESSION_WHERE} AS ghost "
            "FROM sessions WHERE title = ? AND id != ?", (title, session_id),
        ).fetchone()
        if not conflict:
            return None
        conflict_id = conflict["id"]
        kind = self._title_conflict_kind(conn, session_id, conflict, title)
        # A hidden compressed ancestor holding the title cannot be freed by the
        # user, so transfer it onto the tip (uniqueness + lineage kept).
        if kind == "compression_ancestor":
            conn.execute("UPDATE sessions SET title = NULL WHERE id = ?", (conflict_id,))
            return conflict_id
        # A deliberately archived Bot Chat is a retired registry entry, not a live identity
        # (same predicate the title lookup skips). Retire its name in the same title
        # transaction so a replacement can become the sole canonical row; the old session
        # remains archived and otherwise untouched.
        # An ended, empty, visible ghost (abandoned new chat that listings filter
        # out, so the user cannot find it to free the name) yields too (#81888).
        # The full index stays: a ``message_count > 0`` partial index would make
        # the ghost's first append_message fail with IntegrityError.
        if kind == "reclaimable":
            conn.execute(
                "UPDATE sessions SET title = NULL, title_source = NULL WHERE id = ?",
                (conflict_id,),
            )
            return conflict_id
        raise ValueError(f"Title '{title}' is already in use by session {conflict_id}")

    def set_session_title_in_lineage(self, session_id: str, title: str) -> str:
        """Store the user's exact title, or the next free ``<title> #N`` alias when that exact text
        is held by another session. Returns the stored text. Each attempt goes through
        ``_set_session_title`` so the canonical Bot Chat guard, compression-ancestor transfer and
        compare-and-swap all apply; only a uniqueness collision advances to the next alias."""
        clean = self.sanitize_title(title)
        if not clean:
            raise ValueError("title cannot be empty")
        from hermes_state import SessionDB
        max_length = SessionDB.MAX_TITLE_LENGTH
        candidate = clean
        for _attempt in range(50):
            try:
                if not self._set_session_title(session_id, candidate, source=self.TITLE_SOURCE_USER):
                    raise ValueError(f"session not found: {session_id}")
                return candidate
            except ValueError as exc:
                if "already in use" not in str(exc):
                    raise
            # Collision: strip any existing " #N" from the requested text, then pick the next number.
            match = _NUMBERED_TITLE_RE.match(candidate)
            base = match.group(1) if match else candidate
            n = int(match.group(2)) + 1 if match else 2
            rows = self._read_all(
                f"SELECT title FROM sessions WHERE id != ? AND {LINEAGE_TITLES_SQL}",
                (session_id, *lineage_title_params(base)))
            numbers = [int(m.group(2)) for m in (_NUMBERED_TITLE_RE.match(str(r["title"])) for r in rows) if m]
            n = max([n, *[k + 1 for k in numbers]])
            suffix = f" #{n}"
            alias_base = base[:max_length - len(suffix)].rstrip()
            if not alias_base:
                raise ValueError("title is too long to reserve a unique lineage alias")
            candidate = f"{alias_base}{suffix}"
        raise ValueError(f"could not reserve a unique lineage alias for {clean!r}")

    def set_session_title(self, session_id: str, title: str) -> bool:
        """Set a title on the user's behalf (``user`` provenance). Empty clears it. Raises
        ValueError on conflict or validation failure."""
        return self._set_session_title(session_id, title, source=self.TITLE_SOURCE_USER)

    def set_auto_title(self, session_id: str, title: str, *, source: str, reject_collision: bool = False) -> bool:
        """Set an automatic title; False (untouched) when a higher-authority title holds the row,
        or, with ``reject_collision``, when another session holds an equivalent title."""
        if source not in (self.TITLE_SOURCE_DERIVED, self.TITLE_SOURCE_LLM):
            raise ValueError(f"invalid automatic title source: {source!r}")
        return self._set_session_title(session_id, title, source=source, reject_auto_collision=reject_collision)

    def get_session_title(self, session_id: str) -> Optional[str]:
        """Get the title for a session, or None."""
        row = self._read_one(f"SELECT title FROM sessions WHERE {visible_session_sql('sessions.id')} AND id = ?", (session_id,))
        return row["title"] if row else None

    def has_auto_title_collision(self, title: str, *, exclude_session_id: Optional[str] = None) -> bool:
        """Check one candidate without transferring or sorting the title inventory."""
        if not title:
            return False
        with self._read_ctx() as conn:
            return _auto_title_collides(conn, title, exclude_session_id or "")

    def list_recent_session_titles(self, exclude_session_id: Optional[str] = None, limit: int = 20):
        """Return non-empty titles, newest first, excluding the active session."""
        params = []
        where = f"{visible_session_sql('sessions.id')} AND title IS NOT NULL AND TRIM(title) != ''"
        if exclude_session_id:
            where += " AND id != ?"
            params.append(str(exclude_session_id))
        params.append(max(1, min(100, int(limit))))
        rows = self._read_all(
            f"SELECT title FROM sessions WHERE {where} ORDER BY started_at DESC LIMIT ?",
            tuple(params),
        )
        return [row["title"] for row in rows if row["title"]]

    def get_session_title_source(self, session_id: str) -> Optional[str]:
        """Get the provenance of a session's title, or None when untitled."""
        row = self._read_one(f"SELECT title, title_source FROM sessions WHERE {visible_session_sql('sessions.id')} AND id = ?", (session_id,))
        return row["title_source"] if row and row["title"] is not None else None

    def set_session_title_source(self, session_id: str, source: str) -> bool:
        """Overwrite a title's provenance without touching the text (a title copied across a
        compression rotation keeps the original's authority)."""
        if source not in self._TITLE_SOURCE_RANK:
            raise ValueError(f"invalid title source: {source!r}")
        return self._write_rowcount(
            "UPDATE sessions SET title_source = ? WHERE id = ? AND title IS NOT NULL", (source, session_id), session_ids=(session_id,)) > 0

    def _retire_canonical_bot_chat_in_transaction(self, conn, session_id: str) -> list[str]:
        """A DELIBERATE archive (user, CLI, API, Desktop's sidebar mutation) of the canonical
        Bot Chat retires its name, so the next bot click or delivery mints a fresh "Bot Chat"
        (#139779). Hidden (Desktop-minted) and visible (minted by a delivery, cron or
        ``chat -c "Bot Chat" --create-if-missing``) rows alike.

        Runs whether or not the row was already archived: a chat the ws-orphan / startup reaper
        already closed (``ws_orphan_reap``, ``startup_orphan_reap``, ``agent_close``) is still the
        user's chat, and their Archive means "done with it". So the lineage's recoverable
        ``end_reason`` is cleared (``ended_at`` stays, so no orphan sweep re-stamps the closed row
        recoverable and nothing resurrects it), its "Bot Chat" title is NULLed and it is un-hidden:
        it is an ordinary archived conversation now, listed under Archived and back in the sidebar
        if the user unarchives it. The idle sweep, bulk archive and the reapers never call this.
        Returns the ids whose title was released."""
        from hermes_state_sessions import _LINEAGE_CTE_SQL
        lineage = (session_id, session_id)
        # Visible reaped rows retire too: no reaper archives, so this call is always the user's.
        # A legacy accidental archive (old code, title + recoverable stamp kept) never comes here
        # and still resurrects via #92687.
        held = [sid for (sid,) in conn.execute(
            _LINEAGE_CTE_SQL + "SELECT id FROM sessions WHERE id IN (SELECT id FROM lineage) AND title = ?",
            (*lineage, self.CANONICAL_BOT_CHAT_TITLE),
        ).fetchall()]
        if not held:
            return []
        conn.execute(
            _LINEAGE_CTE_SQL + "UPDATE sessions SET end_reason = CASE WHEN end_reason IN "
            f"({_RECOVERABLE_END_REASONS_SQL}) THEN NULL ELSE end_reason END, hidden = 0 "
            "WHERE id IN (SELECT id FROM lineage)", lineage)
        conn.executemany("UPDATE sessions SET title = NULL, title_source = NULL WHERE id = ?",
                         [(sid,) for sid in held])
        return held

    def get_session_by_title(self, title: str) -> Optional[dict[str, Any]]:
        """Look up a session by exact title. Returns session dict or None.

        A deliberately archived canonical "Bot Chat" (:func:`bot_chat_title_released`, judged on
        the compression tip like ``unarchive_recoverable_session``) is a retired name: skipped, so
        Bot Mode mints a fresh one (#139779). Recoverable auto-archives stay visible for #92687
        resurrection. Every other title keeps returning its archived row (``-c``, ``/resume``).
        """
        row = self._read_one(
            "SELECT s.*, COALESCE(sp.prompt, s.system_prompt) AS _system_prompt_resolved "
            "FROM sessions s LEFT JOIN system_prompts sp ON sp.hash = s.system_prompt_hash "
            f"WHERE {visible_session_sql('s.id')} AND s.title = ?", (title,))
        if not row:
            return None
        session = self._session_row_dict(row)
        if title != self.CANONICAL_BOT_CHAT_TITLE or not session.get("archived"):
            return session
        tip_id = self.get_compression_tip(session["id"]) or session["id"]
        tip = (self.get_session(tip_id) or session) if tip_id != session["id"] else session
        released = bot_chat_title_released(session["archived"], session.get("auto_archived"), tip.get("end_reason"))
        return None if released else session

    def resolve_session_by_title(self, title: str) -> Optional[str]:
        """Resolve a title to a session ID, preferring the latest "title #N" continuation."""
        exact = self.get_session_by_title(title)
        # Exception to the "#N continuation" preference: the canonical Bot Chat's identity
        # IS its exact title (Bot Mode re-resolves it by name on every open, no id pointer).
        # A "<title> #N" sibling — a Desktop branch or a client-minted numbered row — is NOT
        # a Bot Mode session: it is visible, unmanaged, and the message_agent gate is off in
        # it. Every DM transport (``hermes -p <bot> chat --in ~ -c "Bot Chat"``: message_agent,
        # bot_relay, cron delivery) resolves through here, so letting the numbered row win
        # silently routes teammates' messages into a chat whose bot cannot answer back.
        # A retired (deliberately archived) Bot Chat must not fall through to "#N" either:
        # lookup returning None is what lets Desktop mint a fresh canonical chat (#139779).
        if title == self.CANONICAL_BOT_CHAT_TITLE:
            return exact["id"] if exact is not None else None
        # Escape LIKE wildcards so "%"/"_" in titles cannot false-match.
        numbered = self._read_all(
            "SELECT id, title, started_at FROM sessions "
            f"WHERE {visible_session_sql('sessions.id')} AND title LIKE ? ESCAPE '\\' ORDER BY started_at DESC",
            (f"{_escape_like(title)} #%",))
        return numbered[0]["id"] if numbered else (exact["id"] if exact else None)

    def get_next_title_in_lineage(self, base_title: str) -> str:
        """Next title in a lineage ("my session" -> "my session #2")."""
        return self._read_retrying_ioerr(lambda conn: next_title_in_lineage(conn, base_title))


def lineage_title_on_conn(conn, base_title: str) -> str:
    """``get_next_title_in_lineage`` inside an authority-owned transaction (same connection, so a
    sibling branch committed in this transaction is counted)."""
    return next_title_in_lineage(conn, base_title)
