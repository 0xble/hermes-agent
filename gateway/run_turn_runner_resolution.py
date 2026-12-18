"""Topical helpers extracted from gateway/run_turn_runner.py."""
from __future__ import annotations
from contextlib import suppress
from gateway.config import Platform


def _raise_invalid_alias(exc: Exception) -> None:
    """Keep stored-alias failures out of the caller's ordinary refresh recovery."""
    from hermes_cli.model_alias_runtime import ModelAliasError

    if isinstance(exc, ModelAliasError):
        raise exc


def _cause_chain(exc: BaseException):
    """``exc`` and every ``__cause__``/``__context__`` link below it, each once."""
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        yield link
        link = link.__cause__ or link.__context__


def _resolution_failure_identity(exc: Exception, policy, runner) -> dict[str, str]:
    """Best-effort ``{"provider", "model"}`` for a pre-agent resolution failure so ``error_surface``
    can classify OAuth vs API-key recovery instead of defaulting to "Update API key"."""
    from hermes_cli.auth import AuthError

    auth_links = [link for link in _cause_chain(exc) if isinstance(link, AuthError)]
    if any(link.code in ("no_provider_configured", "invalid_provider") for link in auth_links):
        return {}
    auth_provider = next(
        (p for link in auth_links if (p := str(link.provider or "").strip().lower()) not in ("", "auto")), "")
    policy_provider = ""
    policy_model = ""
    if policy is not None:
        with suppress(Exception):
            from gateway.session_authorities import active_authority
            frozen, model = policy.effective(active_authority(runner))
            model_cfg = frozen.get("model") if isinstance(frozen, dict) else None
            if isinstance(model_cfg, dict):
                policy_provider = str(model_cfg.get("provider") or "").strip().lower()
                policy_model = str(model or model_cfg.get("default") or "").strip()
            elif model:
                policy_model = str(model).strip()
    provider = auth_provider or ("" if policy_provider == "auto" else policy_provider)
    return {k: v for k, v in (("provider", provider), ("model", policy_model)) if v}


def _resolution_failure_reply(exc: Exception, platform: Platform) -> tuple[str, str, bool]:
    """Return chat text, failure reason and retryability for pre-turn resolution failures."""
    from gateway.run_turn_runner import (t)
    from gateway.run_turn_runner import (
        Platform
    )
    from agent.error_classifier import FailoverReason
    from hermes_cli.auth import AuthError, is_rate_limited_auth_error
    from hermes_cli.auth_constants import CLI_LOGIN_REFUSAL_CODES
    from hermes_cli.runtime_provider_custom import LocalRuntimeUnavailableError
    from persistence.core.errors import AuthorityRefusal
    auth_permanent = FailoverReason.auth_permanent.value
    if isinstance(exc, LocalRuntimeUnavailableError):
        # The chosen model is configured; its local server is down. Not a credential verdict, so
        # the client must not offer "Update API key" or sign-in: the sentence names the fix.
        return f"⚠️ {exc}", exc.error_code, exc.retryable
    if any(isinstance(link, AuthError) and link.code == "invalid_provider" for link in _cause_chain(exc)):
        # The chat names a provider that is no longer registered (a renamed or removed custom
        # provider kept in a session pin): pick another model, no key or sign-in can fix it (#151085).
        # Checked down the chain: the gateway's channel resolver wraps it in a RuntimeError.
        return f"⚠️ {exc}", "invalid_provider", False
    no_provider = next((link for link in _cause_chain(exc)
                        if isinstance(link, AuthError) and link.code == "no_provider_configured"), None)
    if no_provider is not None:
        # Nothing is selected, so the generic "use /login" reply misleads a named profile whose login
        # is shared but whose provider choice is its own: the resolver's sentence names the fix (#88609).
        return f"⚠️ {no_provider}", auth_permanent, False
    own_login = next((link for link in _cause_chain(exc)
                      if isinstance(link, AuthError) and link.code in CLI_LOGIN_REFUSAL_CODES), None)
    if own_login is not None:
        # The provider's CLI isn't installed where the gateway runs (or a pinned path points nowhere), or every
        # pooled login is signed out: "/login" fixes neither, and the resolver's sentence names the install or
        # sign-in step.
        return f"⚠️ {own_login}", auth_permanent, False
    if isinstance(exc, AuthorityRefusal) and exc.reason == 'launch_credentials_unavailable':
        # The session's launch key is gone (a restart revoked a CLI --api-key, a route key changed):
        # the shared refusal copy names /new, never a resend.
        from agent.turn_failure_copy import launch_credentials_copy
        return launch_credentials_copy(exc), 'launch_credentials_unavailable', False
    if isinstance(exc, AuthorityRefusal):
        return (f"⚠️ This session's launch credentials are no longer available ({exc.reason}), so this "
                "message wasn't processed. Start a new session from the CLI to bind them again.", auth_permanent, False)
    if any(is_rate_limited_auth_error(link) for link in _cause_chain(exc)):
        from gateway.run import _gateway_provider_error_reply
        return _gateway_provider_error_reply(str(exc)), FailoverReason.rate_limit.value, True
    transient_auth = next(
        (link for link in _cause_chain(exc)
         if isinstance(link, AuthError) and not link.relogin_required
         and (link.code == "temporarily_unavailable" or link.retryable is True)),
        None,
    )
    if transient_auth is not None:
        raw_code = transient_auth.code or ""
        code = "overloaded" if raw_code in ("", "temporarily_unavailable", "upstream_blocked") else raw_code
        if platform == Platform.LOCAL:
            return f"⚠️ {exc}", code, True
        from gateway.run import _gateway_provider_error_reply
        return _gateway_provider_error_reply(str(exc)), code, True
    if platform == Platform.LOCAL:
        return f"⚠️ {exc}", auth_permanent, False
    links = list(_cause_chain(exc))
    host = any(isinstance(link, OSError) for link in links)
    auth = any(isinstance(link, AuthError) for link in links)
    if host and not auth:
        return t("gateway.errors.generic_failed"), "host_error", False
    return t("gateway.errors.no_credentials"), auth_permanent, False
