"""``hermes kanban create`` from a topic's terminal subscribes that topic to the card's completion.

The CLI path recorded the creating session but never a notify subscription, so a card filed from
a topic's terminal finished with nobody told. The ``kanban_create`` tool already subscribed.
"""
import argparse
import json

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
