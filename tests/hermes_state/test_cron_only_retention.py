"""Finished cron sessions that hold only their own fire age out on sessions.cron_retention_days;
anything a person touched keeps the general retention."""

import time

import pytest

from hermes_state import SessionDB
import json

from hermes_state_keys import CRON_PRINCIPAL_ID, POLICY_PREFIX, cron_request_id
from hermes_state_maintenance import cron_retention_days

DAY = 86400


@pytest.fixture
def db(tmp_path):
    return SessionDB(tmp_path / "state.db")


def _admit(db, sid, principal, request_id):
    db._conn.execute(
        "INSERT INTO session_admissions (admission_id, request_id, principal_id, target_session_id, lineage_json,"
        " payload_json, payload_digest, intent, status) VALUES (?, ?, ?, ?, '[]', '{}', 'd', 'queue', 'terminal')",
        (f"{sid}-{request_id}", request_id, principal, sid))


PROMPT = "Summarize the overnight inbox and flag anything urgent."


def _session(db, sid, *, source="cron", age_days=20, user_messages=1, extra_principal=None, fired=True,
             first_user=None):
    db.create_session(session_id=sid, source=source)
    if source == "cron":
        receipt = {"session_id": sid, "policy": {"request_json": json.dumps({"cron_job": {"prompt": PROMPT}})}}
        db._conn.execute("INSERT INTO state_meta(key, value) VALUES(?, ?)", (POLICY_PREFIX + sid, json.dumps(receipt)))
    for i in range(user_messages):
        default = f"[IMPORTANT: You are running as a scheduled cron job.]\n\n{PROMPT}" if i == 0 else f"turn {i}"
        db.append_message(sid, "user", first_user if (i == 0 and first_user is not None) else default)
    db.append_message(sid, "assistant", "done")
    if source == "cron" and fired:
        _admit(db, sid, CRON_PRINCIPAL_ID, cron_request_id("job", sid))
    if extra_principal:
        _admit(db, sid, extra_principal, "human-reply")
    db.end_session(sid, "cron_complete" if source == "cron" else "cli_close")
    old = time.time() - age_days * DAY
    db._conn.execute("UPDATE sessions SET started_at = ?, ended_at = ?, last_activity_at = ? WHERE id = ?",
                     (old, old, old, sid))
    db._conn.execute("UPDATE messages SET timestamp = ? WHERE session_id = ?", (old, sid))
    db._conn.commit()


def _ids(db):
    return {row["id"] for row in db._conn.execute("SELECT id FROM sessions")}


def test_cron_only_sessions_age_out_at_14_days_and_human_sessions_are_kept(db, monkeypatch):
    import hermes_cli.maintenance_window
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    _session(db, "cron-fire-only")                                  # pruned: 20 days, only its fire
    _session(db, "cron-fire-no-prompt", user_messages=0)            # pruned: a reaped fire with no prompt row
    _session(db, "cron-human-reply", extra_principal="human")       # kept: a person replied in it
    _session(db, "cron-second-user-turn", user_messages=2)          # kept: a second user message
    _session(db, "cron-recent", age_days=10)                        # kept: inside 14 days
    _session(db, "cli-chat", source="cli", user_messages=3)         # kept: a person's chat, under 30 days
    _session(db, "cron-legacy-no-admission", fired=False)           # kept: nothing proves it was a fire

    result = db.maybe_auto_prune_and_vacuum(retention_days=30, min_interval_hours=0, vacuum=False,
                                            cron_retention_days=14)

    assert result["pruned_cron"] == 2
    assert _ids(db) == {"cron-human-reply", "cron-second-user-turn", "cron-recent", "cli-chat",
                        "cron-legacy-no-admission"}


def test_unset_cron_retention_changes_nothing(db, monkeypatch):
    import hermes_cli.maintenance_window
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    _session(db, "cron-fire-only")

    result = db.maybe_auto_prune_and_vacuum(retention_days=30, min_interval_hours=0, vacuum=False)

    assert "pruned_cron" not in result
    assert _ids(db) == {"cron-fire-only"}


def test_a_human_turn_is_never_pruned_at_the_cron_retention_even_when_old(db, monkeypatch):
    """Brian's conversations keep the general retention however old the cron session they started in."""
    import hermes_cli.maintenance_window
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    _session(db, "cron-human-reply", age_days=25, extra_principal="human")

    db.maybe_auto_prune_and_vacuum(retention_days=30, min_interval_hours=0, vacuum=False, cron_retention_days=14)

    assert _ids(db) == {"cron-human-reply"}


@pytest.mark.parametrize("raw, days", [(14, 14), (14.9, 14), (0, 0), (None, None), (-1, None), ("14", None), (True, None),
                                       (float("inf"), None), (float("nan"), None), (10 ** 400, None)])
def test_cron_retention_days_setting(raw, days):
    assert cron_retention_days({"cron_retention_days": raw}) == days


def test_an_archived_human_turn_still_keeps_the_session(db, monkeypatch):
    """Compaction archives turns (active=0); a person's reply counts even after that."""
    import hermes_cli.maintenance_window
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    _session(db, "cron-archived-reply", user_messages=2)
    db._conn.execute("UPDATE messages SET active = 0 WHERE session_id = ? AND content = 'turn 1'",
                     ("cron-archived-reply",))
    db._conn.commit()

    db.maybe_auto_prune_and_vacuum(retention_days=30, min_interval_hours=0, vacuum=False, cron_retention_days=14)

    assert _ids(db) == {"cron-archived-reply"}


def test_compaction_copies_of_the_fire_prompt_count_once(db, monkeypatch):
    """In-place compaction keeps an archived copy of the prompt under the same message_uid."""
    import hermes_cli.maintenance_window
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    _session(db, "cron-compacted-fire")
    uid = db._conn.execute("SELECT message_uid FROM messages WHERE session_id = ? AND role = 'user'",
                           ("cron-compacted-fire",)).fetchone()[0]
    db.append_message("cron-compacted-fire", "user", "turn 0", message_uid=uid, archived=True)
    old = time.time() - 20 * DAY
    db._conn.execute("UPDATE messages SET timestamp = ? WHERE session_id = ?", (old, "cron-compacted-fire"))
    db._conn.execute("UPDATE sessions SET last_activity_at = ? WHERE id = ?", (old, "cron-compacted-fire"))
    db._conn.commit()

    result = db.maybe_auto_prune_and_vacuum(retention_days=30, min_interval_hours=0, vacuum=False,
                                            cron_retention_days=14)

    assert result["pruned_cron"] == 1 and _ids(db) == set()


def test_a_fire_someone_branched_from_is_kept_but_delegate_children_do_not_block(db, monkeypatch):
    import hermes_cli.maintenance_window
    monkeypatch.setattr(hermes_cli.maintenance_window, "deletion_window_open", lambda: True)
    _session(db, "cron-branched")
    db.create_session(session_id="branch-chat", source="gui", parent_session_id="cron-branched")
    _session(db, "cron-with-delegate")
    db.create_session(session_id="delegate", source="subagent", parent_session_id="cron-with-delegate")

    db.maybe_auto_prune_and_vacuum(retention_days=30, min_interval_hours=0, vacuum=False, cron_retention_days=14)

    left = _ids(db)
    assert {"cron-branched", "branch-chat"} <= left
    assert "cron-with-delegate" not in left

