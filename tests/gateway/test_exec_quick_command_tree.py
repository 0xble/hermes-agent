"""Exec quick-command cancellation and timeout leave neither shell nor child running."""
import asyncio
import contextlib
from contextlib import asynccontextmanager
import os
from pathlib import Path
import signal

import psutil
import pytest

from gateway import run_inbound_hooks
from gateway.run import GatewayRunner
from tests.waiting import async_wait_until, wait_until

_TREE = 'echo $$ > shell.pid; sleep 120 & echo $! > child.pid; wait'


def _alive(process):
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _pid(path: Path):
    text = path.read_text(encoding='utf-8-sig').strip() if path.exists() else ''
    return int(text) if text else None


@asynccontextmanager
async def _running_tree(tmp_path, monkeypatch, *, during_spawn=False):
    spawned, processes = [], []
    communicating = asyncio.Event()
    spawn = run_inbound_hooks._spawn_exec_shell
    communicate = run_inbound_hooks._communicate_off_loop

    def create(command, cwd):
        proc = spawn(command, cwd)
        spawned.append(proc)
        # The shell now starts synchronously. Observe both processes before
        # returning the handle, so a cancel here races the first await.
        child = wait_until(lambda: _pid(tmp_path / 'child.pid'), timeout=10, what='the child pid')
        shell = _pid(tmp_path / 'shell.pid')
        assert shell == proc.pid
        assert os.getpgid(shell) == os.getpgid(child) == shell
        pair = (psutil.Process(shell), psutil.Process(child))
        assert all(_alive(p) for p in pair)
        processes.extend(pair)
        if during_spawn:
            assert not communicating.is_set()
            asyncio.current_task().cancel()
        return proc

    def observe(proc):
        future = communicate(proc)
        communicating.set()
        return future

    monkeypatch.setattr(run_inbound_hooks, '_spawn_exec_shell', create)
    monkeypatch.setattr(run_inbound_hooks, '_communicate_off_loop', observe)
    task = asyncio.create_task(
        GatewayRunner.__new__(GatewayRunner)._hm_run_exec_quick_command('probe', _TREE, cwd=str(tmp_path)))
    try:
        await asyncio.wait_for(communicating.wait(), timeout=10)
        assert len(processes) == 2
        yield task, processes
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        # Cover failures during PID capture as well. Only reap groups we spawned.
        for proc in spawned:
            if proc.poll() is None or any(_alive(p) for p in processes):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)  # windows-footgun: ok — POSIX-only tests
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='fixture-owned processes to stop')


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_timed_out_exec_command_kills_its_background_child(tmp_path, monkeypatch):
    monkeypatch.setattr(run_inbound_hooks, '_EXEC_QUICK_COMMAND_TIMEOUT', 2)
    async with _running_tree(tmp_path, monkeypatch) as (task, processes):
        reply = await asyncio.wait_for(asyncio.shield(task), timeout=10)
        assert reply == run_inbound_hooks.t('gateway.quick_command.timed_out')
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='the shell and its child to stop')


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_cancelled_exec_command_kills_shell_and_child(tmp_path, monkeypatch):
    async with _running_tree(tmp_path, monkeypatch) as (task, processes):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='the shell and its child to stop')


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_cancelled_during_spawn_kills_shell_and_child(tmp_path, monkeypatch):
    async with _running_tree(tmp_path, monkeypatch, during_spawn=True) as (task, processes):
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='the shell and its child to stop')


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("spawn_error", [None, NotADirectoryError], ids=["native", "not-a-directory"])
async def test_spawn_error_preserves_error_reply_or_cancellation(tmp_path, monkeypatch, cancelled, spawn_error):
    spawn = run_inbound_hooks._spawn_exec_shell
    failures = []

    def create(command, cwd):
        try:
            if spawn_error is not None:
                # Windows CreateProcess reports a missing cwd as NotADirectoryError (WinError 267).
                raise spawn_error(267, 'The directory name is invalid', cwd)
            return spawn(command, cwd)
        except OSError as error:
            failures.append(error)
            if cancelled:
                asyncio.current_task().cancel()
            raise

    monkeypatch.setattr(run_inbound_hooks, '_spawn_exec_shell', create)
    task = asyncio.create_task(GatewayRunner.__new__(GatewayRunner)._hm_run_exec_quick_command(
        'probe', 'echo unreachable', cwd=str(tmp_path / 'missing')))
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
    else:
        reply = await asyncio.wait_for(task, timeout=10)
        assert reply == run_inbound_hooks.t('gateway.quick_command.error', error=failures[0])
    assert len(failures) == 1 and isinstance(failures[0], OSError)


def _group_alive(pgid):
    """Any live (non-zombie) process left in the command's process group."""
    for proc in psutil.process_iter(['status']):
        with contextlib.suppress(OSError, psutil.Error):
            if os.getpgid(proc.pid) == pgid and proc.info['status'] != psutil.STATUS_ZOMBIE:
                return True
    return False


async def _start_and_hold_the_loop(tmp_path):
    """Start the command, yield only until its shell is forked, then hold the loop until the shell
    has started its child: whatever the spawn still awaits (asyncio connects the pipes after the
    fork) cannot finish before the test cancels."""
    before = {child.pid for child in psutil.Process().children()}
    task = asyncio.create_task(
        GatewayRunner.__new__(GatewayRunner)._hm_run_exec_quick_command('probe', _TREE, cwd=str(tmp_path)))
    while not {child.pid for child in psutil.Process().children()} - before:
        await asyncio.sleep(0)
    wait_until(lambda: _pid(tmp_path / 'child.pid'), what='the child pid')  # blocks the loop on purpose
    return task, _pid(tmp_path / 'shell.pid')


@contextlib.contextmanager
def _reaping_the_group_on_failure(tmp_path):
    try:
        yield
    finally:  # a red run leaves nothing behind
        if (pgid := _pid(tmp_path / 'shell.pid')) is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGKILL)  # windows-footgun: ok — posix-only tests


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_exec_command_cancelled_twice_as_its_shell_starts_still_stops_the_group(tmp_path):
    """A second cancel (a shutdown repeating its cancel) used to interrupt the cleanup the first
    one started, leaving the shell and its child running."""
    with _reaping_the_group_on_failure(tmp_path):
        task, pgid = await _start_and_hold_the_loop(tmp_path)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await async_wait_until(lambda: not _group_alive(pgid), timeout=10,
                               what="every process in the command's group to stop")


@pytest.mark.platforms("posix")
def test_exec_command_running_when_its_event_loop_shuts_down_stops_the_group(tmp_path):
    """``asyncio.run`` / ``asyncio.Runner`` closing (the gateway exiting) cancels every task, the
    spawn's own included; asyncio then killed the shell alone and its child kept running."""
    with _reaping_the_group_on_failure(tmp_path):
        runner = asyncio.Runner()
        held = {}

        async def start_then_stop_the_loop():
            held['task'], held['pgid'] = await _start_and_hold_the_loop(tmp_path)
            asyncio.get_running_loop().stop()  # ends the loop with the command mid-flight
            await asyncio.Event().wait()

        with pytest.raises(RuntimeError, match='Event loop stopped'):
            runner.run(start_then_stop_the_loop())
        runner.close()
        wait_until(lambda: not _group_alive(held['pgid']), timeout=10,
                   what="every process in the command's group to stop")
