"""Shared helpers for async-delegation tests."""

from __future__ import annotations

import queue
import time

import pytest

from agent.subagents import background as ad
from terminal_backends.process_registry import process_registry


_PENDING_EVENTS = []


def _completion_queue_empty(): return not _PENDING_EVENTS and process_registry.completion_queue.empty()
def _next_event():
    if _PENDING_EVENTS: return _PENDING_EVENTS.pop(0)
    return _next_queue_event()


def _next_queue_event():
    try: return process_registry.completion_queue.get_nowait()
    except queue.Empty: return None


@pytest.fixture(autouse=True)
def _clean_state():
    ad._reset_for_tests()
    _PENDING_EVENTS.clear()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()
    yield
    # Let released workers enqueue before teardown drains to avoid stragglers.
    deadline = time.monotonic() + 2.0
    while ad.active_count() and time.monotonic() < deadline:
        time.sleep(0.02)
    ad._reset_for_tests()
    _PENDING_EVENTS.clear()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _drain_one(timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        event = _next_event()
        if event is not None: return event
        time.sleep(0.02)
    return None


def _drain_for(delegation_id, timeout=5.0):
    """Drain until the event for *delegation_id* appears, retaining other events."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for index, evt in enumerate(_PENDING_EVENTS):
            if evt.get("delegation_id") == delegation_id:
                return _PENDING_EVENTS.pop(index)
        evt = _next_queue_event()
        if evt is None:
            time.sleep(0.02)
        elif evt.get("delegation_id") == delegation_id:
            return evt
        else: _PENDING_EVENTS.append(evt)
    return None


def wait_for_queued(ad, delegation_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        item = next((item for item in ad.list_async_delegations()
                     if item["delegation_id"] == delegation_id), None)
        if item is not None and item["status"] == "queued":
            return
        time.sleep(0.01)
    pytest.fail(f"delegation {delegation_id} did not remain queued")
