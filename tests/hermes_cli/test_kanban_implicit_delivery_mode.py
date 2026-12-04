"""Every implicit kanban subscription records ``kanban.auto_subscribe_delivery_mode``.

The setting was read only by the agent ``kanban_create`` tool, so a CLI ``notify-subscribe``, a
``/kanban create`` from chat or the dashboard home-subscribe stored the schema default ``notify``
and posted visible "done" alerts into a chat configured to stay quiet.
"""
import argparse
import asyncio
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

CONFIGURED_CASES = [("wake", "wake"), ("notify", "notify"), ("notify+wake", "notify+wake"), (None, "notify+wake")]


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        return kb.create_task(conn, title="card", assignee="worker")


def _configure(monkeypatch, configured):
    cfg = {} if configured is None else {"kanban": {"auto_subscribe_delivery_mode": configured}}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)


def _mode(task):
    with kbc.connect() as conn:
        [sub] = kbn.list_notify_subs(conn, task)
    return sub["delivery_mode"]


def _cli_subscribe(*argv):
    parser = argparse.ArgumentParser()
    kc.build_parser(parser.add_subparsers(dest="command"))
    assert kc.kanban_command(parser.parse_args(["kanban", "notify-subscribe", *argv])) == 0


@pytest.mark.parametrize(("configured", "expected"), CONFIGURED_CASES)
def test_add_notify_sub_without_a_mode_records_the_configured_mode(board, monkeypatch, configured, expected):
    _configure(monkeypatch, configured)
    with kbc.connect() as conn:
        kbn.add_notify_sub(conn, task_id=board, platform="telegram", chat_id="1")
    assert _mode(board) == expected


@pytest.mark.parametrize(("configured", "expected"), CONFIGURED_CASES)
def test_cli_notify_subscribe_records_the_configured_mode(board, monkeypatch, configured, expected):
    _configure(monkeypatch, configured)
    _cli_subscribe(board, "--platform", "telegram", "--chat-id", "1")
    assert _mode(board) == expected


@pytest.mark.parametrize(("configured", "expected"), CONFIGURED_CASES)
def test_slash_create_subscription_records_the_configured_mode(board, monkeypatch, configured, expected):
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource

    _configure(monkeypatch, configured)
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.adapters = {}
    runner._kanban_notifier_profile = "default"
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm", thread_id="498263")
    assert asyncio.run(runner._kanban_auto_subscribe(MessageEvent(text="/kanban create", source=source), board, None))
    assert _mode(board) == expected


@pytest.mark.parametrize(("configured", "expected"), CONFIGURED_CASES)
def test_dashboard_home_subscribe_records_the_configured_mode(board, monkeypatch, configured, expected):
    from tests.plugins.test_kanban_dashboard_plugin import _load_plugin_router
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    _configure(monkeypatch, configured)
    app = FastAPI()
    router = _load_plugin_router()
    app.include_router(router, prefix="/api/plugins/kanban")
    import sys
    mod = next(m for n, m in sys.modules.items() if getattr(m, "router", None) is router)
    monkeypatch.setattr(mod, "_home_for_platform", lambda *_a, **_k: {"platform": "telegram", "chat_id": "1", "thread_id": ""})
    r = TestClient(app).post(f"/api/plugins/kanban/tasks/{board}/home-subscribe/telegram")
    assert r.status_code == 200, r.text
    assert _mode(board) == expected


@pytest.mark.parametrize("configured", ["wake", "notify", "notify+wake", None])
def test_explicit_cli_delivery_mode_overrides_the_configured_mode(board, monkeypatch, configured):
    _configure(monkeypatch, configured)
    _cli_subscribe(board, "--platform", "telegram", "--chat-id", "1", "--delivery-mode", "notify")
    assert _mode(board) == "notify"


def test_explicit_add_notify_sub_mode_overrides_the_configured_mode(board, monkeypatch):
    _configure(monkeypatch, "wake")
    with kbc.connect() as conn:
        kbn.add_notify_sub(conn, task_id=board, platform="telegram", chat_id="1", delivery_mode="notify+wake")
    assert _mode(board) == "notify+wake"


def test_resubscribing_without_a_mode_leaves_an_existing_row_alone(board, monkeypatch):
    _configure(monkeypatch, "notify+wake")
    with kbc.connect() as conn:
        kbn.add_notify_sub(conn, task_id=board, platform="telegram", chat_id="1", delivery_mode="wake")
        kbn.add_notify_sub(conn, task_id=board, platform="telegram", chat_id="1")
    assert _mode(board) == "wake"


def test_unknown_configured_value_keeps_the_default(board, monkeypatch):
    _configure(monkeypatch, "loud")
    assert kbn.resolve_implicit_delivery_mode("telegram") == "notify+wake"


def test_api_server_never_gets_a_passive_only_mode(monkeypatch):
    _configure(monkeypatch, "notify")
    assert kbn.resolve_implicit_delivery_mode("api_server") == "notify+wake"


def test_tui_keeps_its_poller_default_unless_a_mode_is_configured(monkeypatch):
    _configure(monkeypatch, None)
    assert kbn.resolve_implicit_delivery_mode("tui") == "notify"
    _configure(monkeypatch, "wake")
    assert kbn.resolve_implicit_delivery_mode("tui") == "wake"
