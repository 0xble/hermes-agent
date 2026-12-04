"""Custom proxy labels keep credential failures isolated on a shared endpoint."""

from unittest.mock import MagicMock

import pytest

from agent import auxiliary_client as aux
from agent.backend_identity import FailureScope


BASE_URL = "http://127.0.0.1:8317/v1"


class _ApiError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def _error(status_code: int, message: str) -> Exception:
    return _ApiError(status_code, message)


def _route(client):
    return aux._LadderRoute(
        client=client,
        task="goal_judge",
        tag="",
        async_mode=False,
        base_info=BASE_URL,
        resolved_provider="custom:openai-proxy",
        resolved_model="gpt-6.1-sol",
        resolved_base_url=BASE_URL,
        resolved_api_key=None,
        resolved_api_mode="codex_responses",
        final_model="gpt-6.1-sol",
        main_runtime=None,
        route_info=None,
        timeout=30.0,
    )


@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (402, "Error code: 402 - insufficient credits"),
    ],
    ids=["payment"],
)
def test_custom_proxy_payment_failure_reaches_sibling_label(monkeypatch, status_code, message):
    """A payment response from openai-proxy must not hide claude-proxy."""
    primary = MagicMock(base_url=BASE_URL, api_key="openai-key")
    fallback = MagicMock(base_url=BASE_URL, api_key="claude-key")
    entry = {
        "provider": "custom:claude-proxy",
        "model": "claude-opus-5-5",
        "base_url": BASE_URL,
    }
    mark = MagicMock()
    monkeypatch.setattr(aux, "_mark_provider_unhealthy", mark)
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: {"fallback_chain": [entry]})
    monkeypatch.setattr(aux, "_custom_health_base_url", lambda _provider, explicit=None: explicit or BASE_URL)
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda _entry: (fallback, "claude-opus-5-5"))

    ladder = aux._ladder_provider_fallback(
        aux._failure(_route(primary), _error(status_code, message)),
        _route(primary),
    )

    seen = []

    def perform(step):
        seen.append(step)
        assert step.kind == "fallback"
        assert step.args[0] is fallback
        return "claude served"

    assert aux._drive_ladder(ladder, perform) == "claude served"
    mark.assert_called_once()
    assert mark.call_args.args[0] == "custom:openai-proxy"
    assert mark.call_args.kwargs["model"] is None
    assert mark.call_args.kwargs["reason"] in {"payment error", "auth unavailable"}
    assert seen


def test_custom_auth_unavailable_is_model_scoped_across_fallback_chain(monkeypatch):
    """A proxy auth-unavailable response only quarantines its failed model."""
    primary = MagicMock(base_url=BASE_URL, api_key="openai-key")
    same_label = MagicMock(base_url=BASE_URL, api_key="openai-key")
    sibling = MagicMock(base_url=BASE_URL, api_key="claude-key")
    entries = [
        {"provider": "custom:openai-proxy", "model": "model-y", "base_url": BASE_URL},
        {"provider": "custom:claude-proxy", "model": "claude-opus-5-5", "base_url": BASE_URL},
    ]
    clients = iter([(same_label, "model-y"), (sibling, "claude-opus-5-5")])
    mark = MagicMock()
    monkeypatch.setattr(aux, "_mark_provider_unhealthy", mark)
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: {"fallback_chain": entries})
    monkeypatch.setattr(aux, "_custom_health_base_url", lambda _provider, explicit=None: explicit or BASE_URL)
    monkeypatch.setattr(aux, "_resolve_fallback_entry", lambda _entry: next(clients))

    ladder = aux._ladder_provider_fallback(
        aux._failure(_route(primary), _error(503, "auth_unavailable: no auth available for model model-x")),
        _route(primary),
    )
    seen = []

    def perform(step):
        seen.append((step.args[0], step.args[1]))
        return None if step.args[0] is same_label else "claude served"

    assert aux._drive_ladder(ladder, perform) == "claude served"
    assert seen == [(same_label, "model-y"), (sibling, "claude-opus-5-5")]
    mark.assert_called_once()
    assert mark.call_args.args[0] == "custom:openai-proxy"
    assert mark.call_args.kwargs["model"] == "gpt-6.1-sol"
    assert mark.call_args.kwargs["reason"] == "auth unavailable"


def test_custom_timeout_keeps_sibling_model_eligible(monkeypatch):
    """A timeout on one custom model does not quarantine a sibling model."""
    primary = MagicMock(base_url=BASE_URL, api_key="openai-key")
    sibling = MagicMock(base_url=BASE_URL, api_key="openai-key")
    entry = {"provider": "custom:openai-proxy", "model": "model-y", "base_url": BASE_URL}
    resolve = MagicMock(return_value=(sibling, "model-y"))
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: {"fallback_chain": [entry]})
    monkeypatch.setattr(aux, "_custom_health_base_url", lambda _provider, explicit=None: explicit or BASE_URL)
    monkeypatch.setattr(aux, "_resolve_fallback_entry", resolve)

    ladder = aux._ladder_provider_fallback(
        aux._failure(_route(primary), TimeoutError("timed out")),
        _route(primary),
    )
    assert aux._drive_ladder(ladder, lambda step: "same provider sibling served") == "same provider sibling served"
    resolve.assert_called_once()


def test_known_provider_payment_failure_skips_sibling_chain_entry(monkeypatch):
    """Known-provider payment behavior remains credential-wide."""
    primary = MagicMock(base_url="https://openrouter.ai/api/v1", api_key="or-key")
    sibling = MagicMock(base_url="https://openrouter.ai/api/v1", api_key="or-key")
    entry = {"provider": "openrouter", "model": "model-y", "base_url": "https://openrouter.ai/api/v1"}
    resolve = MagicMock(return_value=(sibling, "model-y"))
    monkeypatch.setattr(aux, "_get_auxiliary_task_config", lambda _task: {"fallback_chain": [entry]})
    monkeypatch.setattr(aux, "_resolve_fallback_entry", resolve)

    ladder = aux._ladder_provider_fallback(
        aux._failure(_route(primary), _error(402, "insufficient credits")),
        _route(primary)._replace(resolved_provider="openrouter"),
    )
    assert aux._drive_ladder(ladder, lambda _step: "unexpected") is None
    resolve.assert_not_called()


def test_bare_custom_label_keeps_legacy_local_health_identity():
    assert aux._normalize_chain_label("custom:") == "local/custom"
    assert aux._health_provider_for_route("custom:", MagicMock(base_url=BASE_URL)) == "local/custom"


def test_custom_payment_failure_skips_same_label_other_models_but_not_sibling_label():
    skip = aux._failed_backend_skip(
        "custom:openai-proxy",
        None,
        failed_base_url=BASE_URL,
        failure_scope=FailureScope.CREDENTIAL,
    )

    assert skip("custom:openai-proxy", "another-model", BASE_URL)
    assert not skip("custom:claude-proxy", "claude-opus-5-5", BASE_URL)


class TestMarkedUnhealthyPrimaryIsSkippedByEveryTask:
    """A mark written by one task (labelled ``custom:openai-proxy``) must stop async vision, whose resolver
    reports the bare ``openai-proxy``, from re-trying that route, and must keep the mark's fallback policy."""

    MODEL = "gpt-6.2-sol"

    def _clients(self):
        from unittest.mock import AsyncMock

        primary = MagicMock()
        primary.base_url = BASE_URL
        primary.chat.completions.create = AsyncMock(side_effect=_error(
            503, "auth_unavailable: no auth available"))
        fallback = MagicMock()
        fallback.chat.completions.create = AsyncMock(return_value=MagicMock(
            choices=[MagicMock(message=MagicMock(content="fallback saw it"), finish_reason="stop")], usage=None))
        return primary, fallback

    def _vision(self, primary, fallback, *, chain=(), main_agent=None, task_chain=None):
        import asyncio
        from unittest.mock import patch

        # The real vision resolver runs: it strips ``custom:`` and returns the bare provider name.
        with patch.object(aux, "_get_cached_client", return_value=(primary, self.MODEL)), \
             patch.object(aux, "_resolve_task_provider_model",
                          return_value=("custom:openai-proxy", self.MODEL, None, None, None)), \
             patch.object(aux, "_get_auxiliary_task_config",
                          return_value={"fallback_chain": task_chain or []}), \
             patch.object(aux, "_try_configured_fallback_chain",
                          side_effect=list(chain) + [(None, None, "")] * 4), \
             patch.object(aux, "_try_main_agent_model_fallback",
                          side_effect=main_agent or AssertionError("main-agent hop is not allowed here")), \
             patch.object(aux, "_next_fallback_after_quarantine", return_value=(None, None, "")), \
             patch.object(aux, "_to_async_client", return_value=(fallback, "muse")), \
             patch.object(aux, "_transient_retry_count", return_value=2):
            return asyncio.run(aux.async_call_llm(task="vision", messages=[{"role": "user", "content": "describe"}]))

    def teardown_method(self):
        aux._reset_aux_unhealthy_cache()

    def test_vision_async_skips_route_marked_under_prefixed_label(self):
        primary, fallback = self._clients()
        aux._mark_provider_unhealthy("custom:openai-proxy", ttl=600, base_url=BASE_URL, model=self.MODEL,
                                     reason="auth unavailable")

        result = self._vision(primary, fallback, chain=[(fallback, "muse", "fallback_chain[1](custom:openai-proxy)")])

        assert result.choices[0].message.content == "fallback saw it"
        primary.chat.completions.create.assert_not_called()

    def test_skip_keeps_the_marks_auth_policy(self):
        """An auth-error mark on an explicit provider may only use the task's own chain, never the main model."""
        primary, fallback = self._clients()
        aux._mark_provider_unhealthy("custom:openai-proxy", ttl=600, base_url=BASE_URL, reason="auth error")

        with pytest.raises(aux._RouteQuarantined) as raised:
            self._vision(primary, fallback, task_chain=[{"provider": "custom:claude-proxy"}])

        assert raised.value.reason == "auth error"
        primary.chat.completions.create.assert_not_called()

    def test_first_request_after_expiry_owns_the_probe_and_reaches_the_primary(self):
        primary, fallback = self._clients()
        aux._mark_provider_unhealthy("custom:openai-proxy", ttl=0, base_url=BASE_URL, model=self.MODEL,
                                     reason="auth unavailable")

        self._vision(primary, fallback, chain=[(fallback, "muse", "fallback_chain[1](custom:openai-proxy)")])

        assert primary.chat.completions.create.await_count >= 1

    def test_probe_owned_by_another_request_keeps_this_one_on_the_fallback(self):
        from agent.auxiliary_health import probe_owner_scope

        primary, fallback = self._clients()
        aux._mark_provider_unhealthy("custom:openai-proxy", ttl=0, base_url=BASE_URL, model=self.MODEL,
                                     reason="auth unavailable")
        with probe_owner_scope():  # another photo's request, still probing
            assert aux._claim_recovery_probe("custom:openai-proxy", BASE_URL, self.MODEL) is True

        result = self._vision(primary, fallback, chain=[(fallback, "muse", "fallback_chain[1](custom:openai-proxy)")])

        assert result.choices[0].message.content == "fallback saw it"
        primary.chat.completions.create.assert_not_called()

    def test_mark_set_by_a_sibling_during_backoff_stops_the_retry(self, monkeypatch):
        primary, fallback = self._clients()
        monkeypatch.setattr(aux, "_TRANSIENT_RETRY_BACKOFF_BASE", 0.0)

        async def sibling_marks_then_blip(**_kwargs):
            aux._mark_provider_unhealthy("custom:openai-proxy", ttl=600, base_url=BASE_URL, model=self.MODEL,
                                         reason="auth unavailable")
            raise _error(502, "Bad gateway")

        primary.chat.completions.create.side_effect = sibling_marks_then_blip

        result = self._vision(primary, fallback, chain=[(fallback, "muse", "fallback_chain[1](custom:openai-proxy)")])

        assert result.choices[0].message.content == "fallback saw it"
        assert primary.chat.completions.create.await_count == 1


def test_stream_request_to_a_marked_route_streams_the_fallback_answer():
    from types import SimpleNamespace
    from unittest.mock import patch

    primary = MagicMock(base_url=BASE_URL)
    fallback = MagicMock(base_url=BASE_URL)
    fallback.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="fallback streamed", tool_calls=None),
                                 finish_reason="stop", index=0)],
        model="muse", usage=None)
    aux._mark_provider_unhealthy("custom:openai-proxy", ttl=600, base_url=BASE_URL, model="gpt-6.2-sol",
                                 reason="auth unavailable")
    try:
        with patch.object(aux, "_get_cached_client", return_value=(primary, "gpt-6.2-sol")), \
             patch.object(aux, "_resolve_task_provider_model",
                          return_value=("custom:openai-proxy", "gpt-6.2-sol", None, None, None)), \
             patch.object(aux, "_get_auxiliary_task_config", return_value={"fallback_chain": []}), \
             patch.object(aux, "_try_configured_fallback_chain",
                          side_effect=[(fallback, "muse", "fallback_chain[1](custom:openai-proxy)")]
                          + [(None, None, "")] * 4), \
             patch.object(aux, "_next_fallback_after_quarantine", return_value=(None, None, "")):
            chunks = list(aux.call_llm(task="moa_aggregator", messages=[{"role": "user", "content": "hi"}],
                                       stream=True))
    finally:
        aux._reset_aux_unhealthy_cache()

    assert chunks[0].choices[0].delta.content == "fallback streamed"
    primary.chat.completions.create.assert_not_called()


def test_bare_and_prefixed_names_of_one_named_endpoint_share_health(monkeypatch):
    import hermes_yaml as yaml
    from hermes_constants import get_hermes_home

    (get_hermes_home() / "config.yaml").write_text(yaml.safe_dump({
        "providers": {"openai-proxy": {"base_url": BASE_URL, "api_key": "x", "transport": "codex_responses"}}}))
    try:
        aux._mark_provider_unhealthy("openai-proxy", ttl=600, base_url=BASE_URL, model="gpt-6.2-sol",
                                     reason="auth unavailable")
        assert aux._is_provider_unhealthy("custom:openai-proxy", BASE_URL, "gpt-6.2-sol")
        aux._reset_aux_unhealthy_cache()
        aux._mark_provider_unhealthy("custom:openai-proxy", ttl=600, base_url=BASE_URL, model="gpt-6.2-sol",
                                     reason="auth unavailable")
        assert aux._is_provider_unhealthy("openai-proxy", BASE_URL, "gpt-6.2-sol")
        assert not aux._is_provider_unhealthy("openrouter", None, "gpt-6.2-sol")
    finally:
        aux._reset_aux_unhealthy_cache()
