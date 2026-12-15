"""Exercise the reviewer constructors and real fallback binding, without provider traffic."""
import json
from contextlib import closing

import pytest

from agent.background_review import build_cache_parity_fork
from agent.error_classifier import FailoverReason
from agent.review_engine import _load_review_credentials_cfg
from run_agent import AIAgent
from agent.shared_primary_cooldown import arm_cooldown, route_from_agent
from tools.delegate_tool import _build_child_agent, _route_overrides, _routes_for
from tools.delegate_tool_child_run import _lease_child_credential
from tools.delegate_tool_routes import route_for_config

URL = "http://127.0.0.1:9/v1"
SPARE = dict(provider="custom:claude-proxy", model="claude-opus-5-5", reasoning_effort="medium")


def _offline_home(tmp_path, monkeypatch, config, pool=None):
    def offline(*args, **kwargs):
        raise AssertionError("no network during review routing")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("socket.socket.connect", offline)
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda **kw: [])
    monkeypatch.setattr("agent.model_metadata._probe_local_context_length", lambda *a, **kw: 128000)
    # Both named providers share one gateway URL, so only the provider name keeps their keys apart.
    providers = {
        "openai-proxy": dict(api=URL, api_key="primary-fixture", api_mode="codex_responses"),
        "claude-proxy": dict(api=URL, api_key="spare-fixture", api_mode="anthropic_messages"),
    }
    (tmp_path / "config.yaml").write_text(json.dumps({"providers": providers, **config}))
    if pool:
        entry = {"id": "p1", "label": "p1", "auth_type": "api_key", "priority": 0, "source": "manual",
                 "access_token": "primary-pool-fixture", "base_url": URL}
        (tmp_path / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {pool: [entry]}}))


def _parent(**kw):
    return AIAgent(**{"provider": "custom", "model": "parent", "base_url": "https://parent.invalid/v1",
                      "api_key": "parent-fixture", "quiet_mode": True, "skip_memory": True,
                      "skip_context_files": True, **kw})


@pytest.mark.parametrize("task", ["review", "background_review"])
@pytest.mark.parametrize("enabled", [True, False])
def test_review_owns_failover(tmp_path, monkeypatch, task, enabled):
    def offline(*args, **kwargs):
        raise AssertionError("no network during review routing")

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("socket.socket.connect", offline)
    monkeypatch.setattr("model_tools.get_tool_definitions", lambda **kw: [])
    monkeypatch.setattr("agent.model_metadata._probe_local_context_length", lambda *a, **kw: 128000)
    spare = dict(provider="custom:claude-proxy", model="claude-opus-5-5", reasoning_effort="medium")
    cfg = dict(provider="custom:openai-proxy", model="gpt-6.3-astra", reasoning_effort="high",
               fallback_chain=[spare] if enabled else [])
    providers = {
        "openai-proxy": dict(api="http://127.0.0.1:9/v1", api_key="primary-fixture", api_mode="codex_responses"),
        "claude-proxy": dict(api="http://127.0.0.1:9", api_key="spare-fixture", api_mode="anthropic_messages"),
    }
    (tmp_path / "config.yaml").write_text(json.dumps({"providers": providers, "auxiliary": {task: cfg}}))
    with closing(AIAgent(provider="custom", model="parent", base_url="https://parent.invalid/v1",
                         api_key="parent-fixture", fallback_model=dict(spare, model="unrelated"),
                         quiet_mode=True, skip_memory=True, skip_context_files=True)) as parent:
        if task == "review":
            review = _load_review_credentials_cfg()
            assert review is not None
            route = route_for_config(review, parent)
            child = _build_child_agent(0, "review", None, [], route.creds["model"], 2, 1, parent,
                                       **_route_overrides(route))
        else:
            child, _, _ = build_cache_parity_fork(parent, cfg, max_iterations=2)
        with closing(child):
            assert child.model == cfg["model"]
            assert child.api_mode == "codex_responses"
            assert child.api_key == "primary-fixture"
            assert child.reasoning_config["effort"] == "high"
            assert child._try_activate_fallback(FailoverReason.overloaded) is enabled
            if enabled:
                assert child.model == spare["model"]
                assert child.api_mode == "anthropic_messages"
                assert child.api_key == "spare-fixture"
                assert child.reasoning_config["effort"] == "medium"
            else:
                assert child.model == cfg["model"]
            assert parent.model == "parent"


def test_precooled_review_child_keeps_the_spare_credentials_through_its_startup_lease(tmp_path, monkeypatch):
    """Construction adopts the spare while the primary is cooling; the primary pool must not follow it."""
    cfg = dict(provider="custom:openai-proxy", model="gpt-6.3-astra", fallback_chain=[SPARE])
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"review": cfg}}, pool="openai-proxy")
    with closing(_parent()) as parent:
        parent.reasoning_override = parent.reasoning_config = {"enabled": False}
        route = route_for_config(_load_review_credentials_cfg(), parent)

        def build():
            return _build_child_agent(0, "review", None, [], route.creds["model"], 2, 1, parent, **_route_overrides(route))

        with closing(build()) as warm:
            assert warm._credential_pool is not None
            assert arm_cooldown(route_from_agent(warm), reason=FailoverReason.overloaded)
        with closing(build()) as child:
            assert child._fallback_activated and child.model == SPARE["model"]
            _lease_child_credential(child)
            assert child.api_key == "spare-fixture"
            assert child.api_mode == "anthropic_messages"
            assert child._pre_fallback_reasoning_override == parent.reasoning_override


def test_routed_background_fork_shares_named_primary_cooldown(tmp_path, monkeypatch):
    cfg = dict(provider="custom:openai-proxy", model="gpt-6.3-astra", fallback_chain=[SPARE])
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"review": cfg, "background_review": cfg}})
    with closing(_parent()) as parent:
        review = _load_review_credentials_cfg()
        assert review is not None
        route = route_for_config(review, parent)
        with closing(_build_child_agent(0, "review", None, [], route.creds["model"], 2, 1, parent,
                                        **_route_overrides(route))) as warm:
            assert warm.model == cfg["model"]
            assert arm_cooldown(route_from_agent(warm), reason=FailoverReason.overloaded)
        child, _, routed = build_cache_parity_fork(parent, cfg, max_iterations=2)
        with closing(child):
            assert routed and child.model == SPARE["model"]
            assert child.api_key == "spare-fixture"


@pytest.mark.parametrize("failure", ["overload", "content_filter", "after_tool", "explicit_budget", "filter_usage",
                                     "filter_explicit", "filter_stream", "length_usage", "length_explicit",
                                     "invalid_usage", "invalid_explicit", "cached_filter"])
def test_spare_request_respects_review_budget_and_digests_only_history(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    class Overloaded(RuntimeError):
        status_code = 503

    cfg = {"fallback_chain": [SPARE]}
    if failure in ("explicit_budget", "filter_explicit", "length_explicit", "invalid_explicit"):
        cfg["max_input_tokens"] = 50000
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"background_review": cfg}})
    history = [{"role": role, "content": f"turn-{i}:" + " original" * 500}
               for i in range(32) for role in ("user", "assistant")]
    calls = []
    with closing(_parent()) as parent:
        child, _, routed = build_cache_parity_fork(parent, cfg, max_iterations=4)
        assert not routed
        monkeypatch.setattr("agent.model_metadata.get_model_context_length",
                            lambda model, **kw: 32000 if model == SPARE["model"] else 256000)

        def request(kwargs, **unused):
            calls.append((child.model, json.dumps(kwargs["messages"])))
            if child.model == parent.model:
                if failure in ("after_tool", "explicit_budget") and len(calls) == 1:
                    from tests.agent.test_background_review_input_budget import _tool_response
                    return _tool_response(30000)
                if failure in ("length_usage", "length_explicit") and len(calls) == 1:
                    # An output-cap truncation with headroom: recovery continues, then the continuation fails.
                    message = SimpleNamespace(role="assistant", content="partial", tool_calls=None)
                    usage = SimpleNamespace(prompt_tokens=30000, completion_tokens=1, total_tokens=30001)
                    return SimpleNamespace(id="cut", model=child.model, usage=usage,
                                           choices=[SimpleNamespace(message=message, finish_reason="length")])
                if failure in ("invalid_usage", "invalid_explicit"):
                    # A billed response the transport rejects (no choices) triggers the eager fallback.
                    usage = SimpleNamespace(prompt_tokens=30000, completion_tokens=1, total_tokens=30001)
                    return SimpleNamespace(id="bad", model=child.model, usage=usage, choices=[])
                if failure in ("content_filter", "filter_usage", "filter_explicit", "filter_stream", "cached_filter"):
                    # filter_stream: a stream the filter cut mid-answer arrives as a length-truncated stub.
                    stream = failure == "filter_stream"
                    message = SimpleNamespace(role="assistant", content="partial" if stream else "", tool_calls=None)
                    usage = SimpleNamespace(prompt_tokens=30000, completion_tokens=1, total_tokens=30001)
                    if failure == "cached_filter":
                        usage.prompt_tokens_details = SimpleNamespace(cached_tokens=29000)
                    filtered = SimpleNamespace(id="filtered", model=child.model,
                                               usage=None if failure == "content_filter" else usage,
                                               choices=[SimpleNamespace(message=message,
                                                                        finish_reason="length" if stream else "content_filter")])
                    filtered._content_filter_terminated = stream
                    return filtered
                raise Overloaded("503 Service Unavailable: overloaded")
            assert child.context_compressor.context_length == 32000
            return SimpleNamespace(id="r", model=child.model, stop_reason="end_turn", type="message",
                                   content=[SimpleNamespace(type="text", text="Reviewed.")], usage=None)

        with closing(child):
            monkeypatch.setattr(child, "_interruptible_api_call", request)
            monkeypatch.setattr(child, "_interruptible_streaming_api_call", request)
            monkeypatch.setattr("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **kw: None)
            def execute(message, messages, *args, **kw):
                messages.append(dict(role="tool", tool_call_id=message.tool_calls[0].id, content="ok"))

            monkeypatch.setattr(child, "_execute_tool_calls", execute)
            result = child.run_conversation(user_message="Check this history", conversation_history=history)
        billed = ("after_tool", "explicit_budget", "filter_usage", "filter_explicit", "filter_stream",
                  "length_usage", "length_explicit", "invalid_usage", "invalid_explicit")
        blocked = ("after_tool", "filter_usage", "filter_stream", "length_usage", "invalid_usage")
        if failure == "cached_filter":
            assert child.session_cache_read_tokens == 29000
            assert not result["completed"] and all(m == parent.model for m, _ in calls)
            return
        if failure in billed:
            assert child.session_input_tokens >= 30000 and child._fallback_activated
            from agent.background_review import _record_review_usage_to_parent, _snapshot_review_usage

            class Ledger:
                rows = []

                def record_auxiliary_usage(self, session_id, **row):
                    self.rows.append(row)

            parent._session_db = Ledger()
            _record_review_usage_to_parent(parent, _snapshot_review_usage(child))
            by_model = {row["model"]: row for row in Ledger.rows}
            # The primary served the tool round; the spare is billed only for requests it actually served.
            assert by_model[parent.model]["input_tokens"] >= 30000 and by_model[parent.model]["api_call_count"] == 1
            if failure in blocked:
                assert set(by_model) == {parent.model}
            else:
                assert set(by_model) == {parent.model, SPARE["model"]}
                assert by_model[SPARE["model"]]["input_tokens"] == 0 and by_model[SPARE["model"]]["api_call_count"] == 1
            if failure in blocked:
                assert all(m == parent.model for m, _ in calls)
                assert not result["completed"]
                return
        assert calls[0][0] == parent.model and history[0]["content"] in calls[0][1]
        assert calls[-1][0] == SPARE["model"], ([(m, len(s)) for m, s in calls], result.get("error"))
        replay = calls[-1][1]
        assert "Earlier conversation digest" in replay and history[0]["content"] not in replay
        assert history[-1]["content"] in replay and "Check this history" in replay
        # A length continuation joins the truncated fragment onto the spare's answer.
        assert result["final_response"].endswith("Reviewed.")
        assert failure.startswith("length") or result["final_response"] == "Reviewed."
        assert child._review_input_token_budget == cfg.get("max_input_tokens", 24000)


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("cached", [False, True])
def test_truncated_tool_call_retry_on_the_spare_respects_review_budget(tmp_path, monkeypatch, explicit, cached):
    """A billed truncated tool call re-sends inside the retry loop; the aggregate budget gates that re-send."""
    from types import SimpleNamespace

    class Overloaded(RuntimeError):
        status_code = 503

    cfg = {"fallback_chain": [SPARE], **({"max_input_tokens": 50000} if explicit else {})}
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"background_review": cfg}})
    calls = []
    with closing(_parent()) as parent:
        child, _, _ = build_cache_parity_fork(parent, cfg, max_iterations=4)
        monkeypatch.setattr("agent.model_metadata.get_model_context_length",
                            lambda model, **kw: 32000 if model == SPARE["model"] else 256000)

        def request(kwargs, **unused):
            calls.append(child.model)
            if child.model == parent.model:
                raise Overloaded("503 Service Unavailable: overloaded")
            if calls.count(SPARE["model"]) == 1:
                cut = SimpleNamespace(type="tool_use", id="t1", name="read_file", input={"path": "a"})
                return SimpleNamespace(id="cut", model=child.model, stop_reason="max_tokens", type="message",
                                       content=[cut], usage=SimpleNamespace(input_tokens=1000 if cached else 25000,
                                           cache_creation_input_tokens=24000 if cached else 0, output_tokens=1))
            return SimpleNamespace(id="r", model=child.model, stop_reason="end_turn", type="message",
                                   content=[SimpleNamespace(type="text", text="Reviewed.")], usage=None)

        with closing(child):
            monkeypatch.setattr(child, "_interruptible_api_call", request)
            monkeypatch.setattr(child, "_interruptible_streaming_api_call", request)
            monkeypatch.setattr("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **kw: None)
            result = child.run_conversation(user_message="Check", conversation_history=[])
        assert child.session_prompt_tokens == 25000
        assert calls.count(SPARE["model"]) == (2 if explicit else 1), calls
        assert result["completed"] is explicit


@pytest.mark.parametrize("explicit", [False, True])
def test_iteration_summary_on_the_spare_respects_review_budget(tmp_path, monkeypatch, explicit):
    """The last allowed tool round on a spare is followed by the iteration-limit summary; the
    aggregate budget gates each summary attempt, and every admitted attempt is billed once."""
    from types import SimpleNamespace

    class Overloaded(RuntimeError):
        status_code = 503

    cfg = {"fallback_chain": [SPARE], **({"max_input_tokens": 50000} if explicit else {})}
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"background_review": cfg}})
    calls = []
    with closing(_parent()) as parent:
        child, _, _ = build_cache_parity_fork(parent, cfg, max_iterations=1)
        monkeypatch.setattr("agent.model_metadata.get_model_context_length",
                            lambda model, **kw: 32000 if model == SPARE["model"] else 256000)

        def request(kwargs, **unused):
            calls.append(child.model)
            if child.model == parent.model:
                raise Overloaded("503 Service Unavailable: overloaded")
            # Index by spare requests: Io's runtime may retry the overloaded primary before failing over.
            spare = calls.count(SPARE["model"])
            usage = SimpleNamespace(input_tokens=25000 if spare == 1 else 1000, output_tokens=1)
            if spare == 1:
                tool = SimpleNamespace(type="tool_use", id="t1", name="read_file", input={"path": "a"})
                return SimpleNamespace(id="tool", model=child.model, stop_reason="tool_use", type="message",
                                       content=[tool], usage=usage)
            # The first summary attempt comes back empty, which would otherwise retry.
            text = "" if spare == 2 else "Summary."
            return SimpleNamespace(id="s", model=child.model, stop_reason="end_turn", type="message",
                                   content=[SimpleNamespace(type="text", text=text)], usage=usage)

        with closing(child):
            monkeypatch.setattr(child, "_interruptible_api_call", request)
            monkeypatch.setattr(child, "_interruptible_streaming_api_call", request)
            monkeypatch.setattr("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **kw: None)

            def execute(message, messages, *args, **kw):
                messages.append(dict(role="tool", tool_call_id=message.tool_calls[0].id, content="ok"))

            monkeypatch.setattr(child, "_execute_tool_calls", execute)
            result = child.run_conversation(user_message="Check", conversation_history=[])

        assert calls.count(SPARE["model"]) == (3 if explicit else 1), calls
        assert child.session_input_tokens == (27000 if explicit else 25000)
        assert (result["final_response"] == "Summary.") is explicit

        from agent.background_review import _record_review_usage_to_parent, _snapshot_review_usage

        class Ledger:
            rows = []

            def record_auxiliary_usage(self, session_id, **row):
                self.rows.append(row)

        parent._session_db = Ledger()
        _record_review_usage_to_parent(parent, _snapshot_review_usage(child))
        spare = {row["model"]: row for row in Ledger.rows}[SPARE["model"]]
        assert spare["api_call_count"] == (3 if explicit else 1)
        assert spare["input_tokens"] == (27000 if explicit else 25000)


@pytest.mark.parametrize("before_construction", [True, False])
@pytest.mark.parametrize("with_tools", [False, True])
def test_cold_spare_compacts_oversized_digest_before_first_request(tmp_path, monkeypatch, before_construction, with_tools):
    from types import SimpleNamespace
    from agent.background_review import _digest_history
    from agent.model_metadata import estimate_request_tokens_rough

    cfg = {"fallback_chain": [SPARE]}
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"background_review": cfg}})
    monkeypatch.setattr("agent.model_metadata.get_model_context_length",
                        lambda model, **kw: 32000 if model == SPARE["model"] else 256000)
    history = [{"role": role, "content": f"turn-{i}:" + " original" * (380 if with_tools else 2200)}
               for i in range(16) for role in ("user", "assistant")]
    if with_tools:
        tools = [{"type": "function", "function": {"name": "read_file", "description": " read" * 8800,
                                                  "parameters": {"type": "object", "properties": {}}}}]
        monkeypatch.setattr("model_tools.get_tool_definitions", lambda **kw: tools)
        digest = _digest_history(history)
        assert estimate_request_tokens_rough(digest) < 24000
        assert estimate_request_tokens_rough(digest, tools=tools) > 32000
    requests = []
    with closing(_parent()) as parent:
        if before_construction:
            assert arm_cooldown(route_from_agent(parent), reason=FailoverReason.overloaded)
        child, _, routed = build_cache_parity_fork(parent, cfg, max_iterations=4)
        with closing(child):
            if not before_construction:
                assert arm_cooldown(route_from_agent(parent), reason=FailoverReason.overloaded)

            def request(kwargs, **unused):
                requests.append((child.model, json.dumps(kwargs["messages"]), kwargs))
                return SimpleNamespace(id="r", model=child.model, stop_reason="end_turn", type="message",
                                       content=[SimpleNamespace(type="text", text="Reviewed.")], usage=None)

            monkeypatch.setattr(child, "_interruptible_api_call", request)
            monkeypatch.setattr(child, "_interruptible_streaming_api_call", request)
            result = child.run_conversation(user_message="Inspect", conversation_history=(
                _digest_history(history) if routed else history))
            assert child.context_compressor.context_length == 32000
            payload = requests[0][2]
            if with_tools:
                assert payload["tools"]
                size = estimate_request_tokens_rough(payload["messages"], tools=payload["tools"],
                                                     system_prompt=str(payload.get("system", "")))
                assert size <= 24000
            assert "Earlier conversation digest" in requests[0][1] and history[-1]["content"] in requests[0][1]
            assert requests[0][0] == SPARE["model"] and len(requests[0][1]) < 100000
            assert "Inspect" in requests[0][1] and result["final_response"] == "Reviewed."


def test_skip_spare_too_small_for_review_instructions(tmp_path, monkeypatch):
    from types import SimpleNamespace

    large = dict(SPARE, model="claude-sonnet-5-5")
    cfg = {"fallback_chain": [SPARE, large]}
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"background_review": cfg}})
    monkeypatch.setattr("agent.model_metadata.get_model_context_length",
                        lambda model, **kw: 32000 if model == SPARE["model"] else 256000)
    calls = []
    with closing(_parent()) as parent:
        assert arm_cooldown(route_from_agent(parent), reason=FailoverReason.overloaded)
        child, _, _ = build_cache_parity_fork(parent, cfg, max_iterations=4)
        with closing(child):
            assert child.model == SPARE["model"]

            def request(kwargs, **unused):
                calls.append(child.model)
                return SimpleNamespace(id="r", model=child.model, stop_reason="end_turn", type="message",
                                       content=[SimpleNamespace(type="text", text="Reviewed.")], usage=None)

            monkeypatch.setattr(child, "_interruptible_api_call", request)
            monkeypatch.setattr(child, "_interruptible_streaming_api_call", request)
            result = child.run_conversation(user_message="Inspect" * 20000,
                                            conversation_history=[{"role": "user", "content": "original"}])
            assert calls == [large["model"]] and result["final_response"] == "Reviewed."
            assert child._review_input_token_budget == 192000


def test_dense_tool_turn_retains_request_in_shortened_digest():
    from agent.background_review import _digest_history, _fit_spare_history

    history = [{"role": "user", "content": "older " * 60}, {"role": "user", "content": "inspect latest"}]
    for i in range(14):
        history.extend([{"role": "assistant", "tool_calls": [{"function": {"name": "read_file"}, "id": str(i)}]},
                        {"role": "tool", "tool_call_id": str(i), "content": "data " * 2000}])
    replay = _fit_spare_history(_digest_history(history), 8000)
    assert "inspect latest" in replay[0]["content"]


def test_precooled_same_model_fork_replays_a_digest_on_its_spare(tmp_path, monkeypatch):
    cfg = {"fallback_chain": [SPARE]}
    _offline_home(tmp_path, monkeypatch, {"auxiliary": {"background_review": cfg}})
    with closing(_parent()) as parent:
        assert arm_cooldown(route_from_agent(parent), reason=FailoverReason.overloaded)
        parent._cached_system_prompt = "parent-model prompt"
        child, rt, routed = build_cache_parity_fork(parent, cfg, max_iterations=2)
        with closing(child):
            assert child.model == SPARE["model"]
            assert routed and not rt["routed"]
            assert rt["model"] == parent.model
            assert child._cached_system_prompt != "parent-model prompt"


@pytest.mark.parametrize("review", [{"fallback_chain": []}, {"fallback_chain": [SPARE], "reasoning_effort": "low"}])
def test_policy_only_review_keeps_the_delegation_primary(tmp_path, monkeypatch, review):
    delegation = {"provider": "custom:openai-proxy", "model": "gpt-6.3-astra"}
    _offline_home(tmp_path, monkeypatch, {"delegation": delegation, "auxiliary": {"review": review}})
    with closing(_parent()) as parent:
        from tools import delegate_tool_config
        routes, err = _routes_for([{"goal": "review"}], delegate_tool_config._load_config(),
                                  _load_review_credentials_cfg(), parent)
        assert err is None and not routes[0].error
        assert routes[0].creds["model"] == "gpt-6.3-astra"
        assert routes[0].creds["api_key"] == "primary-fixture"
        assert routes[0].routing_cfg["fallback_providers"] == review["fallback_chain"]
        assert routes[0].reasoning_effort == review.get("reasoning_effort")
        assert not hasattr(routes[0], "request")  # Io has no durable delegation request


def test_review_policy_cannot_inject_routes_into_another_profile(tmp_path):
    from tools.delegate_tool_routes import TaskRoute, with_route_policy

    route = TaskRoute({}, {"fallback_providers": [{"model": "local"}]}, "high", profile_home=tmp_path)
    assert with_route_policy(route, {"fallback_providers": [SPARE], "reasoning_effort": "low"}) == route
    disabled = with_route_policy(route, {"fallback_providers": []})
    assert disabled.routing_cfg["fallback_providers"] == []


def test_review_cli_none_disables_inherited_reasoning(tmp_path, monkeypatch):
    from hermes_cli.config import set_config_value
    from tools import delegate_tool_config

    delegation = dict(provider="custom:openai-proxy", model="gpt-6.3-astra", reasoning_effort="high")
    _offline_home(tmp_path, monkeypatch, {"delegation": delegation})
    set_config_value("auxiliary.review.reasoning_effort", "none")
    with closing(_parent(reasoning_config={"enabled": True, "effort": "high"})) as parent:
        routes, err = _routes_for([{"goal": "review"}], delegate_tool_config._load_config(),
                                  _load_review_credentials_cfg(), parent)
        assert err is None and not routes[0].error
        with closing(_build_child_agent(0, "review", None, [], routes[0].creds["model"], 2, 1, parent,
                                        **_route_overrides(routes[0]))) as child:
            assert child.reasoning_config == {"enabled": False}


def test_unconfigured_review_takes_the_plain_delegation_route(tmp_path, monkeypatch):
    _offline_home(tmp_path, monkeypatch, {})
    assert _load_review_credentials_cfg() is None


_MOA = {"default_preset": "review", "presets": {"review": {
    "reference_models": [{"provider": "custom:openai-proxy", "model": "advisor"}],
    "aggregator": {"provider": "custom:openai-proxy", "model": "aggregator"}}}}


def _moa_review_fork(tmp_path, monkeypatch, cfg, aggregator, max_iterations=4):
    """A cache-parity review fork whose primary is an in-process MoA preset; advisors bill 30k
    input per fan-out and ``aggregator(kwargs)`` answers (or raises) the acting request."""
    from types import SimpleNamespace

    _offline_home(tmp_path, monkeypatch, {"moa": _MOA, "auxiliary": {"background_review": cfg}})
    tasks = []

    def call_llm(**kw):
        tasks.append(kw["task"])
        if kw["task"] == "moa_reference":
            message = SimpleNamespace(role="assistant", content="advice", tool_calls=None)
            # Both usage shapes: the advisor slot normalizes with its own provider's api_mode.
            usage = SimpleNamespace(prompt_tokens=30000, input_tokens=30000, completion_tokens=1, output_tokens=1,
                                    total_tokens=30001)
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], model="advisor",
                                   usage=usage)
        return aggregator(kw)

    monkeypatch.setattr("agent.moa_loop.call_llm", call_llm)
    parent = _parent(provider="moa", model="review", base_url="moa://local", api_key="moa-virtual-provider")
    child, _, _ = build_cache_parity_fork(parent, cfg, max_iterations=max_iterations)
    calls = []

    def request(kwargs, **unused):
        calls.append(child.model)
        if child.provider == "moa":
            return child.client.chat.completions.create(**kwargs)
        return SimpleNamespace(id="r", model=child.model, stop_reason="end_turn", type="message",
                               content=[SimpleNamespace(type="text", text="Reviewed.")], usage=None)

    monkeypatch.setattr(child, "_interruptible_api_call", request)
    monkeypatch.setattr(child, "_interruptible_streaming_api_call", request)
    monkeypatch.setattr("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **kw: None)
    return parent, child, calls, tasks


@pytest.mark.parametrize("aggregator_failure", ["raises", "usage_less_refusal"])
@pytest.mark.parametrize("explicit", [False, True])
def test_moa_review_primary_never_fails_over(tmp_path, monkeypatch, aggregator_failure, explicit):
    """Advisors bill during preparation, outside any usage-bearing response, so a MoA review
    primary keeps no spare: a failed aggregator ends the review on the MoA route."""
    from types import SimpleNamespace

    class Overloaded(RuntimeError):
        status_code = 503

    def aggregator(kw):
        if aggregator_failure == "raises":
            raise Overloaded("503 Service Unavailable: overloaded")
        message = SimpleNamespace(role="assistant", content="", tool_calls=None)
        return SimpleNamespace(id="f", model="aggregator", usage=None,
                               choices=[SimpleNamespace(message=message, finish_reason="content_filter")])

    cfg = {"fallback_chain": [SPARE], **({"max_input_tokens": 50000} if explicit else {})}
    parent, child, calls, tasks = _moa_review_fork(tmp_path, monkeypatch, cfg, aggregator)
    with closing(parent), closing(child):
        assert child._fallback_chain == []
        child.run_conversation(user_message="Check", conversation_history=[])
        assert tasks.count("moa_reference") >= 1
        assert SPARE["model"] not in calls and not child._fallback_activated, calls


def test_moa_entries_are_dropped_from_a_review_chain(tmp_path, monkeypatch):
    _offline_home(tmp_path, monkeypatch, {"moa": _MOA})
    parent = _parent(provider="custom:openai-proxy", model="gpt-6.3-astra")
    cfg = {"fallback_chain": [{"provider": "moa", "model": "review"}, SPARE]}
    child, _, _ = build_cache_parity_fork(parent, cfg, max_iterations=2)
    with closing(parent), closing(child):
        assert [e["provider"] for e in child._fallback_chain] == [SPARE["provider"]]


@pytest.mark.parametrize("task", ["review", "background_review"])
@pytest.mark.parametrize("single", [False, True])
def test_review_drops_alias_only_spare_with_warning(tmp_path, monkeypatch, caplog, task, single):
    # This runtime does not expand model aliases in fallback chains: an alias-only entry (here a MoA
    # alias) is dropped by the chain normalizer with a warning, before cooldown adoption can pick it.
    alias = {"model": "council"}
    cfg = dict(provider="custom:openai-proxy", model="gpt-6.3-astra",
               fallback_chain=alias if single else [alias, SPARE])
    _offline_home(tmp_path, monkeypatch, {"moa": _MOA, "auxiliary": {task: cfg},
                  "model_aliases": {"council": {"provider": "moa", "model": "review"}}})
    with closing(_parent()) as parent:
        def build():
            if task == "background_review":
                return build_cache_parity_fork(parent, cfg, max_iterations=2)[0]
            review = _load_review_credentials_cfg()
            assert review is not None
            route = route_for_config(review, parent)
            return _build_child_agent(0, "review", None, [], route.creds["model"], 2, 1, parent,
                                      **_route_overrides(route))

        caplog.set_level("WARNING", logger="hermes_cli.fallback_config")
        with closing(build()) as warm:
            assert arm_cooldown(route_from_agent(warm), reason=FailoverReason.overloaded)
        with closing(build()) as child:
            assert child.model == (cfg["model"] if single else SPARE["model"])
            assert [e["provider"] for e in child._fallback_chain] == ([] if single else [SPARE["provider"]])
    # /review takes only a list as its chain; a lone mapping there is not a chain at all.
    dropped = "model aliases are not expanded in fallback chains" in caplog.text
    assert dropped == (not (single and task == "review"))


@pytest.mark.parametrize("explicit", [True, False])
def test_slash_review_moa_primary_has_no_spare(tmp_path, monkeypatch, explicit):
    from tools import delegate_tool_config

    moa = dict(provider="moa", model="review")
    cfg = {"fallback_chain": [SPARE], **(moa if explicit else {})}
    _offline_home(tmp_path, monkeypatch, {"moa": _MOA, "auxiliary": {"review": cfg}})
    with closing(_parent(**moa, base_url="moa://local", api_key="moa-virtual-provider")) as parent:
        routes, err = _routes_for([{"goal": "review"}], delegate_tool_config._load_config(),
                                  _load_review_credentials_cfg(), parent)
        assert not err and not routes[0].error
        route = routes[0]
        with closing(_build_child_agent(0, "review", None, [], route.creds["model"], 2, 1, parent,
                                        **_route_overrides(route))) as child:
            assert child.provider == "moa"
            assert not child._try_activate_fallback(FailoverReason.overloaded)
            assert not child._fallback_chain


def test_exhausted_moa_review_summary_sends_no_advisor_requests(tmp_path, monkeypatch):
    """The iteration-limit summary is gated before MoA preparation, which already fans out."""
    from types import SimpleNamespace

    def aggregator(kw):
        call = SimpleNamespace(id="c1", type="function", function=SimpleNamespace(name="read_file", arguments="{}"))
        message = SimpleNamespace(role="assistant", content=None, tool_calls=[call])
        return SimpleNamespace(id="t", model="aggregator", choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                               usage=SimpleNamespace(prompt_tokens=1000, input_tokens=1000, completion_tokens=1,
                                                     output_tokens=1, total_tokens=1001))

    cfg = {"fallback_chain": [], "max_input_tokens": 20000}
    parent, child, _calls, tasks = _moa_review_fork(tmp_path, monkeypatch, cfg, aggregator, max_iterations=1)

    def execute(message, messages, *args, **kw):
        messages.append(dict(role="tool", tool_call_id=message.tool_calls[0].id, content="ok"))

    with closing(parent), closing(child):
        monkeypatch.setattr(child, "_execute_tool_calls", execute)
        child.run_conversation(user_message="Check", conversation_history=[])
        # The tool round exhausted the budget; the summary must not fan out or aggregate.
        assert child.session_input_tokens == 31000
        assert tasks == ["moa_reference", "moa_aggregator"], tasks


@pytest.mark.parametrize("usage", [None, 500])
def test_iteration_summary_bills_only_spent_responses(usage):
    """Summaries share check_api_response's rule: an invalid response is spent only when it
    reports usage, and then it is billed exactly once."""
    from types import SimpleNamespace
    from agent.chat_completion_helpers import _summary_text

    agent = _parent(api_mode="codex_responses")
    agent._route_usage = {}
    failed = SimpleNamespace(id="x", status="failed", output=[], output_text="", error=None, model=agent.model,
                             usage=SimpleNamespace(input_tokens=usage, output_tokens=1, total_tokens=usage + 1)
                             if usage else None)
    with closing(agent):
        with pytest.raises(RuntimeError):  # normalization rejects it; handle_max_iterations reports the failure
            _summary_text(agent, failed, 0.0)
        assert agent.session_api_calls == (1 if usage else 0)
        assert agent.session_input_tokens == (usage or 0)
        assert sum(r["api_calls"] for r in agent._route_usage.values()) == (1 if usage else 0)
