"""Restart recovery must visit every served profile's pending-message spool."""

from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionEntry, SessionSource, SessionStore
from persistence.conversation.sessions import NewSession

import hermes_state
from hermes_constants import get_hermes_home
from gateway import run as gateway_run
from gateway.run_pending_recovery import recover_pending_shutdown_flush
from gateway.shutdown_flush import flush_pending_to_file, spool_dropped_transcript_message


def _persistence_mock():
    return SimpleNamespace(messages=MagicMock())


def test_shutdown_spools_real_runner_session_views(tmp_path, monkeypatch):
    """Runner legacy attributes are SessionFieldView mappings, not plain dicts."""
    runner = object.__new__(gateway_run.GatewayRunner)
    runner._sessions = {}
    runner._primary_profile_name = "default"
    runner._served_profile_homes = {"default": tmp_path}
    key = "agent:main:telegram:dm:real-runner"
    runner._session_state(key)
    runner._pending_messages[key] = "pending"
    runner._session_state(key).conversation.queued_events = ["queued"]
    flushed = []
    monkeypatch.setattr(
        runner, "_flush_owned_pending",
        lambda session_key, value, **kwargs: flushed.append((session_key, value, kwargs)) or 1,
    )

    assert runner._persist_shutdown_pending_messages() == 2
    assert [value for _key, value, _kwargs in flushed] == ["pending", ["queued"]]
    assert dict(runner._pending_messages) == {}
    assert all(not state.conversation.queued_events for state in runner._sessions.values())


def test_startup_recovers_secondary_spool_after_shared_bot_shutdown(tmp_path, monkeypatch):
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    primary.mkdir()
    secondary.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(primary))
    runner = object.__new__(gateway_run.GatewayRunner)
    runner._primary_profile_name = "default"
    runner._served_profile_homes = {"default": primary, "other": secondary}
    dbs = {primary: _persistence_mock(), secondary: _persistence_mock()}
    keys = {primary: "agent:main:telegram:dm:1", secondary: "agent:other:telegram:dm:2"}
    # A → B → A: the shared primary bot has slots for two runtime profiles.
    # The shutdown writer must scope each slot by key, not by transport owner.
    assert runner._flush_owned_pending(keys[primary], "first", reason="adapter_shutdown") == 1
    assert runner._flush_owned_pending(keys[secondary], "second", reason="adapter_shutdown") == 1
    with gateway_run._profile_runtime_scope(primary, prepared_secret_scope={}):
        assert Path(get_hermes_home()) == primary

        def resolve(key, *, not_after=None):
            home = Path(get_hermes_home())
            if key != keys[home]:
                return None
            return f"session-{home.name}", dbs[home]

        runner.session_store = SimpleNamespace(resolve_session_id_for_key=resolve)
        assert recover_pending_shutdown_flush(runner) == 2

    dbs[primary].messages.append.assert_called_once()
    dbs[secondary].messages.append.assert_called_once()
    assert dbs[primary].messages.append.call_args.args[1].content == "first"
    assert dbs[secondary].messages.append.call_args.args[1].content == "second"
    assert not list((primary / "pending_messages").glob("*.json"))
    assert not list((secondary / "pending_messages").glob("*.json"))


@pytest.mark.parametrize("primary_name", ["other", "default"])
def test_single_profile_pending_queues_round_trip_at_launch_home(tmp_path, monkeypatch, primary_name):
    """The actual single-profile key generator uses agent:main even for a named launch."""
    launch = tmp_path / primary_name
    launch.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    store = SessionStore(sessions_dir=launch / "sessions", config=GatewayConfig(multiplex_profiles=False))
    key = store._generate_session_key(SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"))
    assert key == "agent:main:telegram:dm:1"
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = store.config
    runner.session_store = store
    runner._primary_profile_name = primary_name
    runner._served_profile_homes = {primary_name: launch}
    # The primary adapter, runner's pending slot, and the conversation's overflow tail
    # all use the same owner-scoped shutdown writer.
    assert runner._flush_owned_pending(key, "adapter", reason="adapter_shutdown") == 1
    assert runner._flush_owned_pending(key, "runner", reason="shutdown") == 1
    assert runner._flush_owned_pending(key, ["overflow"], reason="shutdown", overflow=True) == 1
    payloads = [json.loads(path.read_text(encoding="utf-8"))
                for path in (launch / "pending_messages").glob("*.json")]
    assert sorted(payload["data"]["text"] for payload in payloads) == ["adapter", "overflow", "runner"]
    db = _persistence_mock()
    runner.session_store = SimpleNamespace(resolve_session_id_for_key=lambda key, **kw: ("session", db))
    assert recover_pending_shutdown_flush(runner) == 3
    assert sorted(call.args[1].content for call in db.messages.append.call_args_list) == [
        "adapter", "overflow", "runner"]
    assert not list((launch / "pending_messages").glob("*.json"))


@pytest.mark.parametrize("primary_name", ["default", "other"])
def test_old_launch_spool_replays_served_secondary_but_keeps_unserved(tmp_path, monkeypatch, primary_name):
    """Pre-upgrade shutdown wrote shared-bot secondary slots to the launch spool."""
    launch = tmp_path / primary_name
    secondary_name = "other" if primary_name == "default" else "satellite"
    secondary = tmp_path / secondary_name
    launch.mkdir()
    secondary.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._primary_profile_name = primary_name
    runner._served_profile_homes = {primary_name: launch, secondary_name: secondary}
    served_key = f"agent:{secondary_name}:telegram:dm:2"
    unserved_key = "agent:unserved:telegram:dm:3"
    # The previous shutdown used the launch scope for both the runner queue and
    # the shared primary adapter, regardless of the queued key's runtime owner.
    with gateway_run._profile_runtime_scope(launch, prepared_secret_scope={}):
        assert flush_pending_to_file({served_key: "old secondary", unserved_key: "unknown"}) == 2
    db = _persistence_mock()
    resolved = []

    def resolve(key, *, not_after=None):
        resolved.append((key, Path(get_hermes_home())))
        return ("secondary-session", db) if key == served_key else None

    runner.session_store = SimpleNamespace(resolve_session_id_for_key=resolve)
    assert recover_pending_shutdown_flush(runner) == 1
    assert recover_pending_shutdown_flush(runner) == 0
    db.messages.append.assert_called_once()
    assert db.messages.append.call_args.args[1].content == "old secondary"
    assert (served_key, secondary) in resolved
    remaining = [json.loads(path.read_text(encoding="utf-8"))
                 for path in (launch / "pending_messages").glob("*.json")]
    assert [payload["session_key"] for payload in remaining] == [unserved_key]
    assert not list((secondary / "pending_messages").glob("*.json"))


@pytest.mark.parametrize("primary_name", ["default", "other"])
def test_multiplex_pending_owner_matrix(tmp_path, monkeypatch, primary_name):
    launch = tmp_path / primary_name
    launch.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    peer_name = "other" if primary_name == "default" else "default"
    peer = tmp_path / peer_name
    peer.mkdir()
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._primary_profile_name = primary_name
    runner._served_profile_homes = {primary_name: launch, peer_name: peer}
    dbs = {launch: _persistence_mock(), peer: _persistence_mock()}
    keys = {}
    store = SessionStore(sessions_dir=launch / "sessions", config=runner.config)
    for name, home in ((primary_name, launch), (peer_name, peer)):
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm", profile=name)
        key = store._generate_session_key(source)
        keys[home] = key
        assert runner._flush_owned_pending(key, name, reason="adapter_shutdown") == 1

    def resolve(key, *, not_after=None):
        home = Path(get_hermes_home())
        return ("session-" + home.name, dbs[home]) if key == keys[home] else None
    runner.session_store = SimpleNamespace(resolve_session_id_for_key=resolve)
    assert recover_pending_shutdown_flush(runner) == 2
    for home, db in dbs.items():
        assert db.messages.append.call_args.args[1].content == home.name


def test_unreadable_launch_store_does_not_stop_secondary_profile_recovery(tmp_path, monkeypatch):
    """Stops one profile's failed spool replay from stranding the pending messages of every profile after it."""
    launch = tmp_path / "hermes"
    work = launch / "profiles" / "work"
    work.mkdir(parents=True)
    (work / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(launch))
    # Resolve each state.db through the active HERMES_HOME, as production does.
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", hermes_state._IMPORT_DEFAULT_DB_PATH)
    store = SessionStore(sessions_dir=launch / "sessions", config=GatewayConfig(multiplex_profiles=True))
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = store.config
    runner.session_store = store
    runner._primary_profile_name = "default"
    runner._served_profile_homes = {"default": launch, "work": work}

    work_key, work_sid = "agent:work:telegram:dm:42", "20260926_000000_work0000"
    now = datetime.now()
    store._entries[work_key] = SessionEntry(
        session_key=work_key, session_id=work_sid, created_at=now, updated_at=now,
        origin=SessionSource(platform=Platform.TELEGRAM, chat_id="42", chat_type="dm", user_id="42"),
        platform=Platform.TELEGRAM, chat_type="dm",
    )
    work_db = store._persistence_for_key(work_key)
    work_db.sessions.create(NewSession(session_id=work_sid, source="telegram", session_key=work_key))
    assert runner._flush_owned_pending(work_key, "work follow-up", reason="adapter_shutdown") == 1

    # The launch profile is visited first: its transcript backlog needs a state.db that cannot be
    # opened (a directory sits at its path), which fails that whole profile's pass.
    assert spool_dropped_transcript_message("20260926_000000_default0", {"role": "user", "content": "stuck"})
    (launch / "state.db").mkdir()

    assert recover_pending_shutdown_flush(runner) == 1

    assert [message.content for message in work_db.messages.read_conversation(work_sid)] == ["work follow-up"]
    assert not list((work / "pending_messages").glob("*.json"))
    # The failed profile keeps its spool for a later boot.
    assert len(list((launch / "pending_messages").glob("*.json"))) == 1
