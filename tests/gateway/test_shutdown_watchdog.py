"""Shutdown watchdog + loop heartbeat coverage for #66892.

The drain path is asyncio-based; a frozen loop makes every asyncio timeout
structurally unable to fire. These tests pin the out-of-loop backstop
(thread watchdog) and the loop-liveness heartbeat file contract.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import gateway.shutdown_watchdog as shutdown_watchdog_module
import pytest

from gateway.shutdown_watchdog import (
    DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S,
    arm_shutdown_watchdog,
    get_loop_heartbeat_path,
    get_shutdown_watchdog_dump_path,
    loop_heartbeat_forever,
    resolve_shutdown_watchdog_delay,
    sweep_stale_pid_heartbeats,
    write_loop_heartbeat,
)
from hermes_watchdog_dump import write_main_thread_stack


def test_main_thread_stack_is_written_before_faulthandler_thread_limit():
    stop = threading.Event()
    blocked = [threading.Thread(target=stop.wait, name=f"blocked-{i}") for i in range(110)]
    worker_done = threading.Event()
    output = StringIO()

    for thread in blocked:
        thread.start()

    def dump_from_non_main_thread() -> None:
        write_main_thread_stack(output)
        worker_done.set()

    worker = threading.Thread(target=dump_from_non_main_thread, name="dump-worker")
    worker.start()
    try:
        assert worker_done.wait(timeout=5), "dump worker did not finish"
        text = output.getvalue()
        assert "Main thread (written first: faulthandler stops after 100 threads)" in text
        assert "active threads:" in text
        assert "test_main_thread_stack_is_written_before_faulthandler_thread_limit" in text
    finally:
        stop.set()
        worker.join(timeout=5)
        for thread in blocked:
            thread.join(timeout=5)


def test_shutdown_watchdog_dump_file_writes_main_thread_before_faulthandler(tmp_path):
    from gateway import shutdown_watchdog

    dump_path = tmp_path / "watchdog.dump"
    with patch.object(shutdown_watchdog.sys, "stderr", StringIO()) as stderr:
        shutdown_watchdog._write_watchdog_dump(dump_path, delay_s=1.0, snapshot=None)
    text = dump_path.read_text(encoding="utf-8")

    main_at = text.index("Main thread (written first: faulthandler stops after 100 threads)")
    faulthandler_at = min(i for i in (text.find("Current thread"), text.find("Thread 0x")) if i >= 0)
    assert main_at < faulthandler_at
    assert "test_shutdown_watchdog_dump_file_writes_main_thread_before_faulthandler" in text[main_at:faulthandler_at]
    assert "Main thread (written first" in stderr.getvalue()


def test_resolve_shutdown_watchdog_delay_adds_grace():
    assert resolve_shutdown_watchdog_delay(180) == 180 + DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S
    assert resolve_shutdown_watchdog_delay(0) == DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S
    assert resolve_shutdown_watchdog_delay("bad") == DEFAULT_SHUTDOWN_WATCHDOG_GRACE_S
    assert resolve_shutdown_watchdog_delay(10, grace_s=5) == 15.0


def test_sweep_stale_pid_heartbeats_removes_dead_pid_files(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    live = state / "gateway.heartbeat.101"
    dead = state / "gateway.heartbeat.202"
    malformed = state / "gateway.heartbeat.not-a-pid"
    for path in (live, dead, malformed):
        path.write_text("{}", encoding="utf-8")

    import psutil

    def kill(*_args):
        raise AssertionError("os.kill(pid, 0) signals the target on Windows; use psutil.pid_exists")

    monkeypatch.setattr(shutdown_watchdog_module.os, "kill", kill)
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid == 101)
    sweep_stale_pid_heartbeats(tmp_path)

    assert live.exists()
    assert not dead.exists()
    assert not malformed.exists()


def test_arm_shutdown_watchdog_fires_with_dump_and_exit(tmp_path):
    done = threading.Event()
    fired = threading.Event()
    dump = tmp_path / "logs" / "watchdog.log"
    snapshot_calls = []
    exit_codes = []

    def snapshot():
        snapshot_calls.append(1)
        return {"active_agents": 1, "draining": True}

    def fake_exit(code):
        exit_codes.append(code)
        fired.set()

    with patch("gateway.shutdown_watchdog.os._exit", side_effect=fake_exit):
        arm_shutdown_watchdog(
            0.15,
            done_event=done,
            snapshot_fn=snapshot,
            dump_path=dump,
            exit_code=9,
        )
        assert fired.wait(timeout=5.0), "watchdog did not fire"

    assert exit_codes == [9]
    assert snapshot_calls == [1]
    assert dump.is_file()
    text = dump.read_text(encoding="utf-8")
    assert "shutdown_watchdog_fired" in text
    assert "faulthandler dump" in text
    assert get_shutdown_watchdog_dump_path(tmp_path).name == "gateway-shutdown-watchdog.log"




def test_watchdog_exits_when_its_snapshot_blocks_on_a_held_lock(tmp_path, monkeypatch):
    # 2026-11-29: a wedged stop held a lock the snapshot reads; the leash expired with no dump and
    # no exit, and the gateway refused work for 5 minutes.
    monkeypatch.setattr(shutdown_watchdog_module, "WATCHDOG_SNAPSHOT_TIMEOUT_S", 0.2)
    held = threading.Lock()
    held.acquire()
    fired, exit_codes = threading.Event(), []
    dump = tmp_path / "watchdog.log"

    def fake_exit(code):
        exit_codes.append(code)
        fired.set()

    try:
        with patch("gateway.shutdown_watchdog.os._exit", side_effect=fake_exit):
            arm_shutdown_watchdog(0.1, done_event=threading.Event(), snapshot_fn=lambda: held.acquire() and {},
                                  dump_path=dump, exit_code=7)
            assert fired.wait(timeout=5.0), "a blocked snapshot kept the watchdog from exiting"
    finally:
        held.release()
    assert exit_codes[0] == 7
    assert "timed out after" in dump.read_text(encoding="utf-8")


def test_watchdog_exit_ceiling_fires_when_the_exit_path_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr(shutdown_watchdog_module, "WATCHDOG_EXIT_CEILING_S", 0.3)
    # The dump step never returns: the daemon watchdog thread stays parked there for the rest of
    # the test process, so it can never reach a real os._exit after the patch below ends.
    monkeypatch.setattr(shutdown_watchdog_module, "_write_watchdog_dump", lambda *a, **k: threading.Event().wait())
    fired, exit_codes = threading.Event(), []

    def fake_exit(code):
        exit_codes.append(code)
        fired.set()

    with patch("gateway.shutdown_watchdog.os._exit", side_effect=fake_exit):
        arm_shutdown_watchdog(0.1, done_event=threading.Event(), snapshot_fn=dict,
                              dump_path=tmp_path / "watchdog.log", exit_code=5)
        assert fired.wait(timeout=5.0), "nothing forced the exit while the dump step blocked"
    assert exit_codes == [5]

async def _run_heartbeat_until_payload(tmp_path, timeout_s=10.0):
    """Run loop_heartbeat_forever as a task until a heartbeat payload exists.

    Returns (task, payload). Cancels the task and awaits it (suppressing
    CancelledError) before returning so the tick server is closed cleanly.
    """
    task = asyncio.ensure_future(
        loop_heartbeat_forever(interval_s=1.0, home=tmp_path)
    )
    heartbeat_path = get_loop_heartbeat_path(tmp_path)
    deadline = time.monotonic() + timeout_s
    payload = None
    while time.monotonic() < deadline:
        if heartbeat_path.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                payload = json.loads(heartbeat_path.read_text(encoding="utf-8"))
                if payload:
                    break
                payload = None
        await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    if payload is None:
        pytest.fail(
            f"heartbeat payload did not appear at {heartbeat_path} within "
            f"{timeout_s}s"
        )
    return payload


@pytest.fixture()
def short_home():
    """Short HERMES_HOME for tests that bind a real AF_UNIX socket.

    pytest's tmp_path nests deep enough on CI runners / macOS that
    ``state/gateway.loop-tick.<pid>.sock`` exceeds the sockaddr_un limit and
    bind() raises ``OSError: AF_UNIX path too long`` — which the producer
    swallows into ``loop_tick_socket=False``, falsely failing the POSIX arm
    test. Same pattern as tests/hermes_cli/test_update_wedged_gateway.py.
    """
    path = Path(tempfile.mkdtemp(prefix="hsw-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.mark.platforms("windows")
@pytest.mark.asyncio
async def test_loop_tick_witness_arms_over_tcp_on_windows(short_home, caplog):
    """Non-POSIX never touches AF_UNIX; the witness arms over TCP loopback.

    Runs on native Windows (``os.name == "nt"`` for real) rather than faking
    the platform from Linux — see "Don't fake the host OS" in AGENTS.md.
    """
    tmp_path = short_home
    start_unix_server_calls = []

    def _forbid_start_unix_server(*args, **kwargs):
        start_unix_server_calls.append((args, kwargs))
        raise AssertionError("start_unix_server must not be called on non-POSIX")

    with patch.object(
        shutdown_watchdog_module.asyncio,
        "start_unix_server",
        side_effect=_forbid_start_unix_server,
        # ``asyncio.start_unix_server`` does not exist on native Windows, so
        # without create=True patch.object itself raises AttributeError.
        # create=True arms the forbidden-call tripwire anyway and mock
        # deletes the created attribute on exit.
        create=True,
    ), caplog.at_level(logging.DEBUG, logger="gateway.shutdown_watchdog"):
        payload = await _run_heartbeat_until_payload(tmp_path)

    # (a) the AF_UNIX server was never attempted
    assert start_unix_server_calls == []
    # (b) no warning about an unavailable tick socket
    assert not [
        r
        for r in caplog.records
        if r.levelname == "WARNING"
        and "Loop tick socket unavailable" in r.getMessage()
    ]
    # (c) the witness is armed over TCP and the port is published
    assert payload["loop_tick_socket"] is True
    assert 0 < int(payload["loop_tick_tcp_port"]) <= 65535
    # (d) the POSIX socket node was never created
    assert not list(tmp_path.glob("**/gateway.loop-tick.*.sock"))


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_loop_tick_witness_arms_on_posix(short_home):
    payload = await _run_heartbeat_until_payload(short_home)
    assert payload["loop_tick_socket"] is True


def test_watchdog_exits_at_once_when_no_exit_ceiling_can_start(monkeypatch):
    # Thread exhaustion: without a ceiling, the snapshot and dump steps could block for good.
    exits = []

    class NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    with patch("gateway.shutdown_watchdog.os._exit", side_effect=exits.append):
        monkeypatch.setattr(shutdown_watchdog_module.threading, "Thread", NoThread)
        shutdown_watchdog_module._arm_exit_ceiling(6)
        assert shutdown_watchdog_module._bounded_snapshot(dict)["snapshot_error"].startswith("snapshot thread did not start")
    assert exits == [6]
