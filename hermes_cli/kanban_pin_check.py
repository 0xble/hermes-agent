"""Does a card's pinned model still resolve on its provider?

A pin the provider cannot resolve used to surface only at spawn, as a worker exit 78
``terminal_provider`` and a give-up. :func:`resolve_pin` runs the same switch pipeline a worker
launch uses, so ``set-model`` / ``create`` can refuse such a pin up front and :func:`sweep` can
find the ones that went stale afterwards (the provider dropped the model, a config moved).

Resolution is bounded: a listing that cannot be read in time or at all is ``unverified``, which
callers accept with a recorded warning instead of refusing or hanging.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shlex
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Optional

from agent.memory_provider import spawn_context_thread

logger = logging.getLogger(__name__)

PIN_CHECK_TIMEOUT_SECONDS = 10.0
DEFAULT_INTERVAL_SECONDS = 3600
SWEEP_BUDGET_SECONDS = 60.0
AUTHOR = "pin-check"
_LISTED_MODELS = 12

Status = Literal["ok", "unresolved", "unverified"]


@dataclass(frozen=True)
class Resolution:
    status: Status
    provider: str = ""
    detail: str = ""
    serves: tuple[str, ...] = ()

    def refusal(self, model: str) -> str:
        served = ", ".join(self.serves[:_LISTED_MODELS]) or "no listed models"
        return (f"provider {self.provider or '(default)'} does not resolve model {model}"
                f" (it serves: {served}). {self.detail}".strip())


@dataclass(frozen=True)
class StalePin:
    task_id: str
    title: str
    model: str
    provider: str
    detail: str
    serves: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "title": self.title, "model": self.model,
                "provider": self.provider, "detail": self.detail, "serves": list(self.serves)}


@dataclass
class SweepReport:
    checked: int = 0
    unverified: int = 0
    stale: list[StalePin] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"checked": self.checked, "unverified": self.unverified,
                "stale": [p.as_dict() for p in self.stale]}


def settings(config: Mapping[str, Any] | None) -> dict[str, Any]:
    kanban = (config or {}).get("kanban")
    raw = kanban.get("pin_check") if isinstance(kanban, Mapping) else None
    raw = raw if isinstance(raw, Mapping) else {}
    try:
        interval = max(60, int(raw.get("interval_seconds", DEFAULT_INTERVAL_SECONDS)))
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL_SECONDS
    return {"enabled": raw.get("enabled", True) is not False, "interval_seconds": interval,
            "notify_command": str(raw.get("notify_command") or "").strip()}


def _listing(result: Any) -> tuple[str, ...]:
    """What the provider does serve, best effort and bounded: its ``/models`` or its catalog."""
    from hermes_cli import models

    try:
        if result.base_url:
            probed = models.probe_api_models(result.api_key, result.base_url, timeout=3.0)
            ids = probed.get("models") or []
        else:
            ids = models.provider_model_ids(result.target_provider) or []
    except Exception:  # best effort: the refusal stands without the listing
        logger.debug("pin check: listing unavailable", exc_info=True)
        return ()
    return tuple(str(m.get("id") if isinstance(m, Mapping) else m) for m in ids)


def _switch(model: str, provider: str, config: Mapping[str, Any]) -> Resolution:
    from hermes_cli import model_switch
    from hermes_cli.model_alias_runtime import resolve_default_route
    from hermes_cli.providers import resolve_provider_full

    users, customs = config.get("providers"), config.get("custom_providers")
    if provider and not provider.startswith("custom") and resolve_provider_full(provider, users, customs) is None:
        return Resolution("unresolved", provider, "It is not a configured provider.")
    base = resolve_default_route(config)
    result = model_switch.switch_model(
        model, base.provider, base.model, base.base_url, explicit_provider=provider,
        user_providers=users, custom_providers=customs)
    target = provider or result.target_provider or base.provider
    if result.listing_miss:
        return Resolution("unresolved", target, "", _listing(result))
    note = (result.error_message or result.warning_message or "").strip()
    if result.success and not note:
        return Resolution("ok", target)
    if not result.success and result.target_provider:
        # Not signed in or no endpoint, so the switch stopped before the catalog. The catalog alone
        # still says whether the provider has ever listed the model (a worker would hit the same wall).
        from hermes_cli.models_validate import validate_requested_model
        verdict = validate_requested_model(result.new_model or model, result.target_provider)
        if verdict.get("listing_miss"):
            return Resolution("unresolved", target, "", _listing(result))
    return Resolution("unverified", target, note)


def resolve_pin(model: str, provider: Optional[str] = None, *,
                config: Mapping[str, Any] | None = None) -> Resolution:
    """Resolve ``model`` on ``provider`` (default: the profile's) the way a worker launch does."""
    if model.startswith("@"):  # an alias: card_model_alias already vetted it, spawn expands it
        return Resolution("ok", provider or "")
    if config is None:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
    out: list[Resolution] = []

    def run() -> None:
        try:
            out.append(_switch(model, (provider or "").strip(), config))
        except Exception as exc:  # a check that cannot run is unverified, never a refusal
            logger.warning("kanban pin check: %s on %s failed", model, provider or "(default)", exc_info=True)
            out.append(Resolution("unverified", provider or "", f"Could not check: {exc}"))

    worker = spawn_context_thread(run, name="kanban-pin-check")
    worker.start()
    worker.join(PIN_CHECK_TIMEOUT_SECONDS)
    if out:
        return out[0]
    return Resolution("unverified", provider or "",
                      f"The check timed out after {PIN_CHECK_TIMEOUT_SECONDS:g}s.")


# ── sweep ───────────────────────────────────────────────────────────────────────────────────────

def _comment_body(pin: StalePin) -> str:
    served = ", ".join(pin.serves[:_LISTED_MODELS]) or "no listed models"
    return (f"Stale model pin: {pin.model} no longer resolves on provider {pin.provider}. "
            f"It serves: {served}. {pin.detail}".strip() + "\n\n"
            f"The worker will exit terminal_provider at spawn. Clear or change it: "
            f"hermes kanban set-model {pin.task_id} none")


def _notify(command: str, pin: StalePin) -> bool:
    key = hashlib.sha1(f"{pin.model}|{pin.provider}".encode()).hexdigest()[:8]
    body = (f"🧷 Stale model pin\n{pin.task_id} pins {pin.model} on {pin.provider}, which no longer "
            f"resolves. The card has a comment with what the provider serves.\n---\n{pin.title[:200]}\n")
    try:
        argv = shlex.split(command) + ["--key", f"kanban-stale-pin-{pin.task_id}-{key}"]
        return subprocess.run(argv, input=body.encode(), capture_output=True, timeout=15,
                              check=False).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.warning("kanban pin check: notice for %s failed", pin.task_id, exc_info=True)
        return False


def _already_reported(conn: sqlite3.Connection, pin: StalePin) -> bool:
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'pin_stale' ORDER BY id DESC LIMIT 1",
        (pin.task_id,)).fetchone()
    try:
        prior = json.loads(row["payload"] or "{}") if row else {}
    except ValueError:
        prior = {}
    return prior.get("model") == pin.model and prior.get("provider") == pin.provider


def sweep(conn: sqlite3.Connection, *, post: bool = True,
          config: Mapping[str, Any] | None = None) -> SweepReport:
    """Check every open pinned card; with ``post``, report each newly stale pin once (card comment +
    1 notice). Without it the sweep only reads."""
    from hermes_cli import kanban_db as kb

    if config is None:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
    command = settings(config)["notify_command"]
    rows = conn.execute(
        "SELECT id, title, model_override, provider_override FROM tasks "
        "WHERE model_override IS NOT NULL AND status NOT IN ('done', 'archived') ORDER BY created_at").fetchall()
    report, seen = SweepReport(), {}
    started = time.monotonic()
    for row in rows:
        report.checked += 1
        key = (row["model_override"], row["provider_override"] or "")
        if key not in seen:
            if time.monotonic() - started > SWEEP_BUDGET_SECONDS:
                seen[key] = Resolution("unverified", key[1], "The sweep ran out of time.")
            else:
                seen[key] = resolve_pin(key[0], key[1] or None, config=config)
        res = seen[key]
        if res.status == "unverified":
            report.unverified += 1
        if res.status != "unresolved":
            continue
        pin = StalePin(row["id"], row["title"] or "", key[0], res.provider or key[1], res.detail, res.serves)
        report.stale.append(pin)
        if not post or _already_reported(conn, pin):
            continue
        kb.add_comment(conn, pin.task_id, AUTHOR, _comment_body(pin))
        with kb.write_txn(conn):
            kb._append_event(conn, pin.task_id, "pin_stale",
                             {"model": pin.model, "provider": pin.provider, "serves": list(pin.serves[:_LISTED_MODELS])})
        if command:
            _notify(command, pin)
    return report


_last_sweep: dict[str, float] = {}


def maybe_sweep(conn: sqlite3.Connection) -> Optional[SweepReport]:
    """Dispatch hook: :func:`sweep` at most once per ``kanban.pin_check.interval_seconds`` per board."""
    from hermes_cli.config import load_config_readonly

    config = load_config_readonly() or {}
    cfg = settings(config)
    if not cfg["enabled"]:
        return None
    db = next((r["file"] for r in conn.execute("PRAGMA database_list") if r["name"] == "main"), "")
    now = time.monotonic()
    if now - _last_sweep.get(db, -1e12) < cfg["interval_seconds"]:
        return None
    _last_sweep[db] = now
    try:
        return sweep(conn, config=config)
    except (sqlite3.Error, OSError, ValueError):
        logger.warning("kanban pin check sweep failed", exc_info=True)
        return None
