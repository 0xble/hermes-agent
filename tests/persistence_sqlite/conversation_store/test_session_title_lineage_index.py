"""Title lineage lookups are index ranges, not session scans, and keep LIKE's ASCII case folding."""

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema import next_title_in_lineage
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.titles import get_next_title_in_lineage, set_session_title

# The production statements, verbatim: next_title_in_lineage and worker session.next_title.
_LINEAGE_SQL = (
    "SELECT title FROM sessions WHERE title = ? OR title LIKE ? ESCAPE '\\'",
    "SELECT title FROM sessions WHERE title=? OR title LIKE ? ESCAPE '\\'",
)


@pytest.fixture()
def db(tmp_path):
    holder = StoreHolder(db_path=tmp_path / "state.db")
    yield holder
    holder.close()


@pytest.mark.parametrize("sql", _LINEAGE_SQL)
def test_lineage_lookup_uses_title_indexes(db, sql):
    plan = " | ".join(row[-1] for row in db._conn.execute(f"EXPLAIN QUERY PLAN {sql}", ("Plan", "Plan #%")))
    assert "SCAN sessions" not in plan
    assert "idx_sessions_title_nocase" in plan


@pytest.mark.parametrize("existing,base,expected", [
    ([], "Plan", "Plan"),
    (["Plan", "Plan #2", "Plan #7"], "Plan #3", "Plan #8"),
    (["Plan", "Planning #4", "Plan#9", "Plan #x"], "Plan", "Plan #2"),
    # LIKE folds ASCII case, so differently-cased numbered titles still count.
    (["Plan", "plan #5"], "Plan", "Plan #6"),
    # LIKE wildcards in the base stay literal.
    (["50% off_now", "50% off_now #3", "50X offXnow #9"], "50% off_now", "50% off_now #4"),
])
def test_next_title_in_lineage_numbers(db, existing, base, expected):
    for i, title in enumerate(existing):
        create_session(db, f"s{i}", source="cli")
        set_session_title(db, f"s{i}", title)
    assert next_title_in_lineage(db._conn, base) == expected
    assert get_next_title_in_lineage(db, base) == expected
