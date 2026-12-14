"""The background dispatch note tells a parent with a waiting user to arm a check-in.

A completion wake fires only when the work ends, so "stop with a one-line status" cannot be the
whole instruction: on 2026-12-08 a user told "when it finishes" waited 100 minutes.
"""

from __future__ import annotations

import time

import pytest

from agent.promise_stop import PROMISE_STOP_NUDGE
from tools.delegate_tool_dispatch import _Batch, _dispatched_payload


@pytest.mark.parametrize("count", [1, 2])
def test_background_payload_tells_parent_to_arm_a_check_in_for_a_waiting_user(count):
    tasks = [{"goal": f"g{i}"} for i in range(count)]
    batch = _Batch(
        task_list=tasks, children=[(i, t, object()) for i, t in enumerate(tasks)], parent_agent=object(),
        creds={"model": "m"}, context=None, top_role="leaf", max_children=2, live_deleg_id="call-id",
        live_writers=[], live_paths=[], origin_wake_sid="", origin_ui_session_id="", origin_owner_transport=None,
        origin_owner_session_record=None, origin_session_history_delivery=False, overall_start=time.monotonic(),
    )
    note = _dispatched_payload(batch, [(batch, "call-id")])["note"]
    assert "completion notice cannot detect a stall" in note
    assert "silent one-shot check" in note and "this chat and thread" in note
    assert "follow the response timing rules" in note
    for guidance in (note, PROMISE_STOP_NUDGE):
        assert "If no timing rule applies" in guidance
        assert "15 minutes" in guidance and "double the interval" in guidance
    assert "Do not tell the user a check-in time" in note and "give a check-in time" not in note
