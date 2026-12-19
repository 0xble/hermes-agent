"""Local kernel memory policy and cheap process-tree sampling; no tool registration."""
from __future__ import annotations

import ctypes
import logging
import sys
import time
from functools import lru_cache

import psutil

logger = logging.getLogger(__name__)
DEFAULT_KERNEL_MEMORY_LIMIT_MB = 8192
_MEMORY_SAMPLE_SECONDS = 1.0
_MIB = 1024 ** 2


def kernel_memory_limit_bytes() -> int:
    """Return the configured ceiling, warning when a supplied value is ignored."""
    from tools.code_execution_tool import _load_config
    config = _load_config()
    raw = config.get("kernel_memory_limit_mb", DEFAULT_KERNEL_MEMORY_LIMIT_MB)
    try:
        if isinstance(raw, bool):
            raise ValueError("boolean is not a memory ceiling")
        if isinstance(raw, float):
            if not raw.is_integer():
                raise ValueError("non-integer float is not a memory ceiling")
            mb = int(raw)
        elif isinstance(raw, (int, str)):
            mb = int(raw)
        else:
            raise ValueError("unsupported memory ceiling type")
        if not 0 < mb <= sys.maxsize // _MIB:
            raise ValueError("invalid kernel memory ceiling")
    except (TypeError, ValueError, OverflowError):
        mb = DEFAULT_KERNEL_MEMORY_LIMIT_MB
        if "kernel_memory_limit_mb" in config:
            logger.warning("ignoring invalid kernel_memory_limit_mb=%r; using %d MiB",
                           raw, DEFAULT_KERNEL_MEMORY_LIMIT_MB)
    return mb * _MIB


class _RUsageInfoV0(ctypes.Structure):
    # Stable Darwin sys/resource.h ABI (RUSAGE_INFO_V0). Unlike RSS, phys_footprint
    # charges compressed memory too, so compression cannot hide a runaway cell.
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("counters", ctypes.c_uint64 * 10)]


@lru_cache(maxsize=1)
def _darwin_rusage():
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    fn = lib.proc_pid_rusage
    fn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
    fn.restype = ctypes.c_int
    return fn


def darwin_physical_footprint(pid: int) -> int:
    usage = _RUsageInfoV0()
    if _darwin_rusage()(pid, 0, ctypes.byref(usage)) != 0:
        raise OSError(ctypes.get_errno(), "kernel footprint unavailable")
    return int(usage.counters[7])  # ri_phys_footprint


@lru_cache(maxsize=1)
def _darwin_listchildpids():
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    fn = lib.proc_listchildpids
    fn.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    fn.restype = ctypes.c_int
    return fn


def darwin_child_pids(pid: int) -> list[int]:
    """Direct children of *pid* from the kernel's own per-parent lookup."""
    capacity = 64
    query = _darwin_listchildpids()
    while True:
        buffer = (ctypes.c_int * capacity)()
        # proc_listpids can translate a failed syscall into zero with errno set.
        ctypes.set_errno(0)
        count = query(pid, buffer, ctypes.sizeof(buffer))
        error = ctypes.get_errno()
        if count < 0 or (not count and error):
            raise OSError(error, "child pids unavailable")
        if count < capacity:
            return [child for child in buffer[:count] if child > 0]
        capacity *= 2


def _descendants(process: psutil.Process) -> list[psutil.Process]:
    """The kernel's process tree. On macOS psutil's ``children(recursive=True)`` asks every
    process on the host for its parent, one sysctl each with the GIL held: with ~5,000 host
    processes that took 3 s per sample, once a second per running cell, and starved every other
    gateway thread (pre_tool_call hooks timed out and blocked all tool calls). libproc answers
    per parent, so the cost follows the tree, and ctypes releases the GIL during the call."""
    if sys.platform != "darwin":
        return process.children(recursive=True)
    found: list[psutil.Process] = []
    pending, seen = [process.pid], {process.pid}
    while pending:
        for child in darwin_child_pids(pending.pop()):
            if child in seen:
                continue
            seen.add(child)
            try:
                found.append(psutil.Process(child))
            except psutil.NoSuchProcess:
                continue
            pending.append(child)
    return found


def process_memory_bytes(process: psutil.Process) -> int:
    rss = process.memory_info().rss
    if sys.platform == "darwin":
        try:
            return max(rss, darwin_physical_footprint(process.pid))
        except (OSError, AttributeError):
            logger.debug("kernel physical footprint unavailable; using RSS")
    return rss


def _sample_members(process: psutil.Process):
    # Charge the root even if the OS refuses the descendant lookup.
    yield process
    yield from _descendants(process)


class KernelMemoryWatch:
    """One sample/second during a cell, plus a final sample for fast allocations."""

    def __init__(self, pid: int, limit_bytes: int):
        self.limit_bytes = limit_bytes
        self.next_sample = 0.0
        self.process = None
        self.warned = False
        try:
            self.process = psutil.Process(pid)
        except psutil.NoSuchProcess:
            pass

    def exceeded(self, *, final: bool = False) -> int:
        now = time.monotonic()
        if not final and now < self.next_sample:
            return 0
        self.next_sample = now + _MEMORY_SAMPLE_SECONDS
        process = self.process
        if process is None or not process.is_running():
            return 0
        total = 0
        try:
            # psutil Process objects carry creation times: is_running rejects reused
            # PIDs. Never sample unrelated processes or remote PIDs on the host.
            for member in _sample_members(process):
                try:
                    if member.is_running():
                        total += process_memory_bytes(member)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    # Descendants can exit or become unreadable between enumeration and sampling.
                    continue
        except (OSError, psutil.Error):
            if not self.warned:
                logger.warning("kernel process-tree memory sample unavailable (details omitted)")
                self.warned = True
        return total if total > self.limit_bytes else 0


# Applied IN the Linux child, before watchdog threads/user code, not preexec_fn
# (which can deadlock a threaded parent). macOS rlimits do not enforce this reliably.
# Linux DATA limits private writable mappings (4.7+); the host watchdog bounds the tree.
# Do not cap virtual address space: Chromium/JVM reserve far more than their real memory.
RUNNER_MEMORY_SOURCE = '''\
import os
_memory_rlimit_bytes = 0
if sys.platform.startswith("linux"):
    import resource
    _memory_limit = int(sys.argv[1])
    _kind = resource.RLIMIT_DATA
    try:
        _soft, _hard = resource.getrlimit(_kind)
        _hard = _memory_limit if _hard == resource.RLIM_INFINITY else min(_hard, _memory_limit)
        _soft = _hard if _soft == resource.RLIM_INFINITY else min(_soft, _hard)
        resource.setrlimit(_kind, (_soft, _hard))
        _memory_rlimit_bytes = _soft
    except (OSError, ValueError, OverflowError):
        print("kernel memory rlimit unavailable; host watchdog remains active", file=sys.stderr)
'''
