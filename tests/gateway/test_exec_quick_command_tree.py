"""Exec quick-command cancellation and timeout leave neither shell nor child running."""
import asyncio
from asyncio import base_subprocess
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
    entered, release, communicating = asyncio.Event(), asyncio.Event(), asyncio.Event()
    transports, processes = [], []
    original_connect = base_subprocess.BaseSubprocessTransport._connect_pipes
    original_communicate = asyncio.subprocess.Process.communicate

    async def connect(transport, waiter):
        # The OS process exists, but create_subprocess_shell cannot return until this finishes.
        transports.append(transport)
        entered.set()
        if during_spawn:
            await release.wait()
        await original_connect(transport, waiter)

    async def communicate(proc, *args, **kwargs):
        communicating.set()
        return await original_communicate(proc, *args, **kwargs)

    monkeypatch.setattr(base_subprocess.BaseSubprocessTransport, '_connect_pipes', connect)
    monkeypatch.setattr(asyncio.subprocess.Process, 'communicate', communicate)
    task = asyncio.create_task(
        GatewayRunner.__new__(GatewayRunner)._hm_run_exec_quick_command('probe', _TREE, cwd=str(tmp_path)))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        child = await async_wait_until(lambda: _pid(tmp_path / 'child.pid'), timeout=10, what='the child pid')
        shell = _pid(tmp_path / 'shell.pid')
        assert shell is not None and child is not None
        assert shell == transports[0].get_pid()
        processes.extend((psutil.Process(shell), psutil.Process(child)))
        assert all(_alive(p) for p in processes)
        assert os.getpgid(shell) == os.getpgid(child) == shell
        if during_spawn:
            assert not communicating.is_set()
        else:
            await asyncio.wait_for(communicating.wait(), timeout=10)
        yield task, processes, release
    finally:
        release.set()
        # Also own failures before readiness/PID capture, not just the happy-path assertion.
        for transport in transports:
            try:
                shell = psutil.Process(transport.get_pid())
                processes.extend(shell.children(recursive=True))
                processes.append(shell)
                if _alive(shell) and os.getpgid(shell.pid) == shell.pid:
                    os.killpg(shell.pid, signal.SIGKILL)  # windows-footgun: ok — tests are POSIX-only
            except ProcessLookupError:
                pass
            except psutil.NoSuchProcess:
                pass
        for filename in ('child.pid', 'shell.pid'):
            pid = _pid(tmp_path / filename)
            if pid and all(p.pid != pid for p in processes):
                with contextlib.suppress(psutil.NoSuchProcess):
                    processes.append(psutil.Process(pid))
        for process in processes:
            if _alive(process):
                with contextlib.suppress(psutil.NoSuchProcess):
                    process.kill()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        for transport in transports:
            transport.close()
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='fixture-owned processes to stop')


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_timed_out_exec_command_kills_its_background_child(tmp_path, monkeypatch):
    monkeypatch.setattr(run_inbound_hooks, '_EXEC_QUICK_COMMAND_TIMEOUT', 2)
    async with _running_tree(tmp_path, monkeypatch) as (task, processes, _):
        reply = await asyncio.wait_for(asyncio.shield(task), timeout=10)
        assert reply == run_inbound_hooks.t('gateway.quick_command.timed_out')
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='the shell and its child to stop')


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_cancelled_exec_command_kills_shell_and_child(tmp_path, monkeypatch):
    async with _running_tree(tmp_path, monkeypatch) as (task, processes, _):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='the shell and its child to stop')


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_cancelled_during_spawn_kills_shell_and_child(tmp_path, monkeypatch):
    async with _running_tree(tmp_path, monkeypatch, during_spawn=True) as (task, processes, release):
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        await async_wait_until(lambda: all(not _alive(p) for p in processes), timeout=10,
                               what='the shell and its child to stop')


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("spawn_error", [None, NotADirectoryError], ids=["native", "not-a-directory"])
async def test_spawn_error_preserves_error_reply_or_cancellation(tmp_path, monkeypatch, cancelled, spawn_error):
    entered, release = asyncio.Event(), asyncio.Event()
    original_create = asyncio.create_subprocess_shell
    failures = []

    async def create(*args, **kwargs):
        entered.set()
        await release.wait()
        try:
            if spawn_error is not None:
                # Windows CreateProcess reports a missing cwd as NotADirectoryError (WinError 267).
                raise spawn_error(267, 'The directory name is invalid', kwargs['cwd'])
            return await original_create(*args, **kwargs)
        except OSError as error:
            failures.append(error)
            raise

    monkeypatch.setattr(asyncio, 'create_subprocess_shell', create)
    task = asyncio.create_task(GatewayRunner.__new__(GatewayRunner)._hm_run_exec_quick_command(
        'probe', 'echo unreachable', cwd=str(tmp_path / 'missing')))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        if cancelled:
            task.cancel()
        release.set()
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=10)
        else:
            reply = await asyncio.wait_for(task, timeout=10)
            assert reply == run_inbound_hooks.t('gateway.quick_command.error', error=failures[0])
        assert len(failures) == 1 and isinstance(failures[0], OSError)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)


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
