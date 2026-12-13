"""``hermes kanban create`` from a topic's terminal subscribes that topic to the card's completion.

The CLI path recorded the creating session but never a notify subscription, so a card filed from
a topic's terminal finished with nobody told. The ``kanban_create`` tool already subscribed.
"""
import argparse
import json
import threading

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kn
from hermes_cli.kanban import kanban_command
from hermes_cli.kanban_parser import build_parser


def _create(args, capsys):
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers())
    assert kanban_command(parser.parse_args(args)) == 0
    return json.loads(capsys.readouterr().out)


def _topic_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_CHAT_ID", "2027045491")
    monkeypatch.setenv("HERMES_SESSION_CHAT_TYPE", "dm")
    monkeypatch.setenv("HERMES_SESSION_THREAD_ID", "320785")
    kb.init_db()


def test_cli_create_from_a_topic_subscribes_that_topic(tmp_path, monkeypatch, capsys):
    _topic_env(monkeypatch, tmp_path)
    out = _create(["kanban", "create", "re-verify pay", "--json"], capsys)
    assert out["subscribed"] is True
    with kbc.connect_closing() as conn:
        subs = kn.list_notify_subs(conn, out["id"])
    assert [(s["platform"], s["chat_id"], s["thread_id"]) for s in subs] == [("telegram", "2027045491", "320785")]
    assert subs[0]["delivery_mode"] == "notify+wake"


def test_cli_create_without_a_topic_subscribes_nobody(tmp_path, monkeypatch, capsys):
    _topic_env(monkeypatch, tmp_path)
    for name in ("HERMES_SESSION_PLATFORM", "HERMES_SESSION_CHAT_ID", "HERMES_SESSION_THREAD_ID"):
        monkeypatch.delenv(name)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    out = _create(["kanban", "create", "plain", "--json"], capsys)
    assert out["subscribed"] is False
    with kbc.connect_closing() as conn:
        assert not kn.list_notify_subs(conn, out["id"])


def test_cli_create_honours_the_auto_subscribe_switch(tmp_path, monkeypatch, capsys):
    _topic_env(monkeypatch, tmp_path)
    (tmp_path / "config.yaml").write_text("kanban:\n  auto_subscribe_on_create: false\n")
    out = _create(["kanban", "create", "quiet", "--json"], capsys)
    assert out["subscribed"] is False


def _complete_right_after_create(monkeypatch):
    """Make a concurrent writer (a dispatcher claiming and a worker finishing the card) append a
    ``completed`` event the moment the card's row exists. The writer waits briefly for the write
    lock: if create and subscribe share one transaction it can only land after both commit."""
    real_create, writers = kb.create_task, []

    def create_then_race(conn, **kwargs):
        task_id = real_create(conn, **kwargs)

        def finish():
            with kbc.connect_closing() as other, kb.write_txn(other):
                kb._append_event(other, task_id, "completed", {"summary": "done"})

        writer = threading.Thread(target=finish)
        writer.start()
        writer.join(timeout=0.5)
        writers.append(writer)
        return task_id

    monkeypatch.setattr(kb, "create_task", create_then_race)
    return writers


def test_cli_create_subscription_sees_a_completion_racing_the_create(tmp_path, monkeypatch, capsys):
    _topic_env(monkeypatch, tmp_path)
    writers = _complete_right_after_create(monkeypatch)
    out = _create(["kanban", "create", "fast card", "--json"], capsys)
    for writer in writers:
        writer.join()
    assert out["subscribed"] is True
    with kbc.connect_closing() as conn:
        _, events = kn.unseen_events_for_sub(
            conn, task_id=out["id"], platform="telegram", chat_id="2027045491", thread_id="320785")
    assert "completed" in [e.kind for e in events]


def test_cli_idempotent_retry_from_another_topic_keeps_the_ask_owner(tmp_path, monkeypatch, capsys):
    _topic_env(monkeypatch, tmp_path)
    first = _create(["kanban", "create", "once", "--idempotency-key", "k1", "--json"], capsys)
    monkeypatch.setenv("HERMES_SESSION_THREAD_ID", "999")
    again = _create(["kanban", "create", "once", "--idempotency-key", "k1", "--json"], capsys)
    assert again["id"] == first["id"]
    with kbc.connect_closing() as conn:
        assert kn.ask_owner_key(conn, first["id"]) == ("telegram", "2027045491", "320785")
        threads = sorted(s["thread_id"] for s in kn.list_notify_subs(conn, first["id"]))
    assert threads == ["320785", "999"]


def test_cli_invalid_retry_does_not_subscribe_the_retrying_topic(tmp_path, monkeypatch, capsys):
    _topic_env(monkeypatch, tmp_path)
    args = ["kanban", "create", "once", "--idempotency-key", "k1", "--json"]
    first = _create(args, capsys)
    monkeypatch.setenv("HERMES_SESSION_THREAD_ID", "999")
    parser = argparse.ArgumentParser()
    build_parser(parser.add_subparsers())
    retry = parser.parse_args([*args, "--completion-contract", "OWNER/REPO"])
    assert kanban_command(retry) != 0
    assert "placeholder" in capsys.readouterr().err
    with kbc.connect_closing() as conn:
        assert [s["thread_id"] for s in kn.list_notify_subs(conn, first["id"])] == ["320785"]
