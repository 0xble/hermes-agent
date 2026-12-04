"""A completion the model never saw must be offered again."""

from gateway.run_notifications_ownership import unseen_completion_ids


def test_preempted_internal_completion_is_unseen():
    ids = unseen_completion_ids(
        {"interrupted": True, "interrupt_source": "gateway_user_turn_preemption", "api_calls": 2,
         "final_response": "partial"},
        internal=True, completion_ids=["deleg_904a3834"],
    )
    assert ids == ["deleg_904a3834"]


def test_empty_turn_with_no_api_call_is_unseen():
    ids = unseen_completion_ids(
        {"api_calls": 0, "final_response": ""},
        internal=True, completion_ids=["deleg_904a3834", ""],
    )
    assert ids == ["deleg_904a3834"]


def test_a_model_reply_including_silence_is_seen():
    assert unseen_completion_ids(
        {"api_calls": 1, "final_response": "NO_REPLY"},
        internal=True, completion_ids=["deleg_904a3834"],
    ) == []


def test_a_user_turn_is_not_a_completion():
    assert unseen_completion_ids(
        {"api_calls": 0, "final_response": ""},
        internal=False, completion_ids=["deleg_904a3834"],
    ) == []
