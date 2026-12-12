"""Does a card's pinned model still resolve on its provider?

A pin the provider cannot resolve used to surface only at spawn, as a worker exit 78
``terminal_provider`` and a give-up. :func:`resolve_pin` runs the same switch pipeline a worker
launch uses, so ``set-model`` / ``create`` can refuse such a pin up front and :func:`sweep` can
find the ones that went stale afterwards (the provider dropped the model, a config moved).

A pin resolves under the assigned profile's config, secrets and catalog, as the worker launch does,
on the provider the launch would use (the pin's own, else the profile's). An assignee with no profile
is not checked against the caller's catalog. Resolution is bounded: a listing that cannot be read in time or at all is ``unverified``, which
callers accept with a recorded warning instead of refusing or hanging. The sweep runs on its own
thread, so a slow provider never delays dispatch.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import logging
import shlex
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

from agent.memory_provider import spawn_context_thread

logger = logging.getLogger(__name__)

PIN_CHECK_TIMEOUT_SECONDS = 10.0
_LISTING_GRACE_SECONDS = 3.0  # after a definitive refusal, how long to wait for what the provider does serve
DEFAULT_INTERVAL_SECONDS = 3600
AUTHOR = "pin-check"
_LISTED_MODELS = 12

# A catalog miss on these providers does not mean the model cannot run: Bedrock serves custom
# inference profiles and cross-account models its discovery never lists. Elsewhere a miss is what a
# worker would hit (the codex pin of 2026-12-07 was one), so it refuses.
_SOFT_MISS_PROVIDERS = frozenset({"bedrock"})

Status = Literal["ok", "unresolved", "unverified"]


def _served_text(serves: Optional[tuple[str, ...]]) -> str:
    if serves is None:
        return "its listing could not be read"
    return ", ".join(serves[:_LISTED_MODELS]) or "no listed models"


@dataclass(frozen=True)
class Resolution:
    status: Status
    provider: str = ""
    detail: str = ""
    serves: Optional[tuple[str, ...]] = ()  # None: the provider's listing could not be read
    stored: str = ""  # the pin as the card stores it (a bare alias name becomes ``@name``)
    probe: Any = field(default=None, repr=False, compare=False)  # the switch result to list from, refusals only

    def refusal(self, model: str) -> str:
        served = _served_text(self.serves)
        return (f"provider {self.provider or '(default)'} does not resolve model {model}"
                f" (it serves: {served}). {self.detail}").strip()


@dataclass(frozen=True)
class StalePin:
    task_id: str
    title: str
    model: str
    provider: str
    detail: str
    serves: Optional[tuple[str, ...]] = ()
    assignee: str = ""  # with provider_override: the card state the check was made against
    provider_override: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "title": self.title, "model": self.model,
                "provider": self.provider, "detail": self.detail, "serves": list(self.serves or ())}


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


def _listing(result: Any) -> Optional[tuple[str, ...]]:
    """What the provider does serve, best effort and bounded. The ids the validation itself read win:
    they came with this request's headers and mode. Only without them is the listing asked for again.
    None: it could not be read (an empty tuple is a listing that is empty)."""
    from hermes_cli import models

    if getattr(result, "listed", None) is not None:
        return tuple(result.listed)
    try:
        if result.base_url:
            probed = models.probe_api_models(result.api_key, result.base_url, timeout=3.0)
            ids = probed.get("models") or []
        else:
            ids = models.provider_model_ids(result.target_provider) or []
    except Exception:  # best effort: the refusal stands without the listing
        logger.debug("pin check: listing unavailable", exc_info=True)
        return None
    return tuple(str(m.get("id") if isinstance(m, Mapping) else m) for m in ids)


def _refusal(provider: str, detail: str, result: Any) -> Resolution:
    """The refusal is decided; what the provider serves is fetched afterwards, off its critical path."""
    return Resolution("unresolved", provider, detail, serves=None, probe=result)


def _switch(model: str, provider: str, config: Mapping[str, Any], *, endpoint: tuple[str, str] = ("", "")) -> Resolution:
    """``endpoint`` (url, key): a URL-bearing alias, which the worker launches as bare ``custom`` on that
    URL and key. The destination is the alias's own, so it is the session the switch starts from."""
    from hermes_cli import model_switch
    from hermes_cli.model_alias_runtime import resolve_default_route
    from hermes_cli.providers import resolve_provider_full

    users, customs = config.get("providers"), config.get("custom_providers")
    if provider and provider.lower() != "custom" and resolve_provider_full(provider, users, customs) is None:
        return Resolution("unresolved", provider, "It is not a configured provider.")
    base = resolve_default_route(config)
    # A worker given a bare pin keeps the profile's provider, so check that provider, never one
    # the switch would infer from the model's name.
    launch = provider or (base.provider if resolve_provider_full(base.provider, users, customs) else "")
    # ``alias_config``: aliases come from this profile's snapshot, never the process-global table a
    # live /model switch resolves against.
    current = ("custom", endpoint[0], endpoint[1]) if endpoint[0] else (base.provider, base.base_url, "")
    result = model_switch.switch_model(
        model, current[0], base.model, current[1], current[2], explicit_provider=launch,
        user_providers=users, custom_providers=customs, alias_config=dict(config))
    target = provider or result.target_provider or base.provider
    soft = (result.target_provider or target) in _SOFT_MISS_PROVIDERS
    if result.listing_miss and not soft:
        return _refusal(target, "", result)
    if result.rejected:  # the provider's own catalog or listing refused it, not a failed check
        return _refusal(target, (result.error_message or "").strip(), result)
    note = (result.error_message or result.warning_message or "").strip()
    if result.success and not note:
        return Resolution("ok", target)
    if not result.success and result.target_provider and not soft:
        # Not signed in or no endpoint, so the switch stopped before the catalog. The catalog alone
        # still says whether the provider has ever listed the model (a worker would hit the same wall).
        from hermes_cli.models_validate import validate_requested_model
        verdict = validate_requested_model(result.new_model or model, result.target_provider)
        if verdict.get("listing_miss"):
            return _refusal(target, "", result)
        if not verdict.get("accepted") and not verdict.get("unchecked"):  # a hard catalog refusal
            return _refusal(target, (verdict.get("message") or "").strip(), result)
    return Resolution("unverified", target, note)


def _profile_home(assignee: Optional[str]) -> Optional[str]:
    """The assignee's profile home, as the dispatch builds the worker's; None when it has none."""
    if not assignee:
        return None
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env

    try:
        return resolve_profile_env(normalize_profile_name(assignee))
    except (FileNotFoundError, ValueError):
        return None


@contextlib.contextmanager
def _profile_scope(home: Optional[str]):
    if not home:
        yield
        return
    from agent.runtime_scope import bind_profile_scope

    with bind_profile_scope(home, hydrate_secrets=False):
        yield


def _alias_resolution(stored: str, config: Mapping[str, Any]) -> Resolution:
    """A card pinned to ``@alias`` runs the alias's live route, or blocks when the config dropped it."""
    from hermes_cli.model_alias_runtime import alias_names, resolve_model_alias, unknown_alias_message
    from hermes_cli.model_switch import _load_direct_aliases, direct_alias_api_key

    names = alias_names(config)
    key = stored[1:].lower()
    if key not in names:
        return Resolution("unresolved", "", unknown_alias_message(stored, names), stored=stored)
    route = resolve_model_alias(key, config, required=True)
    # The alias NAME is checked, on the provider label it declares, so the switch follows this alias's
    # own endpoint: two aliases may serve one model id at different hosts, and a lookup by id would
    # pick the first. (``route.provider`` is the normalized form, ``custom`` for a URL-bearing alias.)
    declared = _load_direct_aliases(config).get(key)
    if declared is not None and declared.base_url:
        # Whatever label it carries, the worker runs the alias's model as ``custom`` on its own URL.
        res = _switch(declared.model, "custom", config,
                      endpoint=(declared.base_url, direct_alias_api_key(declared)))
    else:
        res = _switch(key, route.provider, config)
    if res.status == "unresolved":
        res = dataclasses.replace(
            res, detail=f"Alias {stored} points at {route.model} on {route.provider or 'the default provider'}. "
                        f"{res.detail}".strip())
    return res


# A stalled provider costs at most this many parked check threads; the rest are refused at admission.
_MAX_PENDING_CHECKS = 4
_pending_checks = threading.BoundedSemaphore(_MAX_PENDING_CHECKS)


def resolve_pin(model: str, provider: Optional[str] = None, *, assignee: Optional[str] = None,
                canonicalize: bool = False) -> Resolution:
    """Resolve ``model`` on ``provider`` the way the worker launch for ``assignee`` does, under that
    profile's home, config and secrets (no assignee: the caller's own). ``canonicalize`` is for a pin
    being set: a bare alias name is stored as ``@name``, read from that profile's config.

    Reading the profile's config and naming the pin is local and happens before the bounded provider
    check, so a slow or busy provider never changes what the card would store."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.model_alias_runtime import ModelAliasError, card_model_alias

    model, provider = model.strip(), (provider or "").strip()
    home = None
    if assignee:
        home = _profile_home(assignee)
        if home is None:  # no profile here to judge it by: never use the caller's catalog or aliases
            return Resolution("unverified", provider, f"Assignee profile {assignee} was not found.", stored=model)
    stored = model
    try:
        with _profile_scope(home):
            config = load_config_readonly() or {}
            if canonicalize and not provider:
                stored = card_model_alias(model, config) or model
    except ModelAliasError as exc:
        return Resolution("unresolved", "", str(exc), stored=model)
    except Exception as exc:  # a check that cannot run is unverified, never a refusal
        logger.warning("kanban pin check: %s on %s failed", model, provider or "(default)", exc_info=True)
        return Resolution("unverified", provider, f"Could not check: {exc}", stored=model)
    if not _pending_checks.acquire(blocking=False):
        return Resolution("unverified", provider, "Too many provider checks are already pending.", stored=stored)
    out: list[Resolution] = []
    decided, listed = threading.Event(), threading.Event()

    def run() -> None:
        try:
            with _profile_scope(home):
                if stored.startswith("@") and not provider:
                    res = _alias_resolution(stored, config)
                else:
                    res = _switch(stored, provider, config)
                res = dataclasses.replace(res, stored=stored)
                out.append(res)
                decided.set()
                if res.probe is not None:
                    out.append(dataclasses.replace(res, serves=_listing(res.probe), probe=None))
        except ModelAliasError as exc:
            out.append(Resolution("unresolved", "", str(exc), stored=stored))
        except Exception as exc:  # a check that cannot run is unverified, never a refusal
            logger.warning("kanban pin check: %s on %s failed", model, provider or "(default)", exc_info=True)
            out.append(Resolution("unverified", provider, f"Could not check: {exc}", stored=stored))
        finally:
            decided.set()
            listed.set()
            _pending_checks.release()

    try:
        spawn_context_thread(run, name="kanban-pin-check").start()
    except RuntimeError:
        _pending_checks.release()
        return Resolution("unverified", provider, "Could not start the provider check.", stored=stored)
    if not decided.wait(PIN_CHECK_TIMEOUT_SECONDS) or not out:
        return Resolution("unverified", provider, f"The check timed out after {PIN_CHECK_TIMEOUT_SECONDS:g}s.",
                          stored=stored)
    if out[0].probe is not None:
        listed.wait(_LISTING_GRACE_SECONDS)
    return dataclasses.replace(out[-1], probe=None)


# ── sweep ───────────────────────────────────────────────────────────────────────────────────────

def _comment_body(pin: StalePin) -> str:
    served = _served_text(pin.serves)
    return (f"Stale model pin: {pin.model} no longer resolves on provider {pin.provider}. "
            f"It serves: {served}. {pin.detail}".strip() + "\n\n"
            f"A worker launched with this pin will likely fail with terminal_provider. Clear or change it: "
            f"hermes kanban set-model {pin.task_id} none")


def _notify(command: str, pin: StalePin) -> bool:
    key = hashlib.sha1(f"{pin.model}|{pin.provider}".encode()).hexdigest()[:8]
    body = (f"🧷 Stale model pin\n{pin.task_id} pins {pin.model[:60]} on {pin.provider[:40]}, which no "
            f"longer resolves. The card has a comment with what the provider serves.\n")
    try:
        argv = shlex.split(command) + ["--key", f"kanban-stale-pin-{pin.task_id}-{key}"]
        return subprocess.run(argv, input=body.encode(), capture_output=True, timeout=15,
                              check=False).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.warning("kanban pin check: notice for %s failed", pin.task_id, exc_info=True)
        return False


def _recorded(conn: sqlite3.Connection, pin: StalePin, kind: str) -> bool:
    """Whether the latest ``kind`` event on the card names this very pin."""
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (pin.task_id, kind)).fetchone()
    try:
        prior = json.loads(row["payload"] or "{}") if row else {}
    except ValueError:
        prior = {}
    return prior.get("model") == pin.model and prior.get("provider") == pin.provider


_NOTIFY_LEASE_SECONDS = 300  # a claimed notice not delivered by then is taken as abandoned


def _claim_live(conn: sqlite3.Connection, pin: StalePin) -> bool:
    row = conn.execute(
        "SELECT payload, created_at FROM task_events WHERE task_id = ? AND kind = 'pin_notify_claim' "
        "ORDER BY id DESC LIMIT 1", (pin.task_id,)).fetchone()
    if row is None or time.time() - row["created_at"] > _NOTIFY_LEASE_SECONDS:
        return False
    try:
        held = json.loads(row["payload"] or "{}")
    except ValueError:
        return False
    return held.get("model") == pin.model and held.get("provider") == pin.provider


def _report(conn: sqlite3.Connection, pin: StalePin, command: str) -> None:
    """The card comment once per pin (comment and its marker commit together), then one owner notice.
    The notice is claimed under the write lock before the sender runs, so concurrent sweeps cannot
    both send it. A notice that failed, or had no sender yet, is retried by the next sweep."""
    from hermes_cli import kanban_db as kb

    marker = {"model": pin.model, "provider": pin.provider}
    claim = None
    with kb.write_txn(conn):
        # Decided under the write lock: a concurrent sweep, or a hand fix made while the provider
        # was being checked, must neither double-report nor report a pin the card no longer holds.
        row = conn.execute(
            "SELECT model_override, provider_override, assignee, status FROM tasks WHERE id = ?",
            (pin.task_id,)).fetchone()
        if (row is None or row["model_override"] != pin.model or row["status"] in ("done", "archived")
                or (row["provider_override"] or "") != pin.provider_override
                or (row["assignee"] or "") != pin.assignee):
            return
        if not _recorded(conn, pin, "pin_stale"):
            kb.add_comment(conn, pin.task_id, AUTHOR, _comment_body(pin))
            kb._append_event(conn, pin.task_id, "pin_stale",
                             {**marker, "serves": list((pin.serves or ())[:_LISTED_MODELS])})
        if command and not _recorded(conn, pin, "pin_notified") and not _claim_live(conn, pin):
            claim = conn.execute(
                "INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?, 'pin_notify_claim', ?, ?)",
                (pin.task_id, json.dumps(marker), int(time.time()))).lastrowid
    if claim is None:
        return
    delivered = _notify(command, pin)
    with kb.write_txn(conn):
        if delivered:
            kb._append_event(conn, pin.task_id, "pin_notified", marker)
        else:  # release the claim so the next sweep retries
            conn.execute("DELETE FROM task_events WHERE id = ?", (claim,))


def sweep(conn: sqlite3.Connection, *, post: bool = True,
          config: Mapping[str, Any] | None = None) -> SweepReport:
    """Check every open pinned card under its assignee's profile; with ``post``, report each stale
    pin once (card comment + 1 owner notice). Without it the sweep only reads."""
    if config is None:
        from hermes_cli.config import load_config_readonly
        config = load_config_readonly() or {}
    command = settings(config)["notify_command"]
    rows = conn.execute(
        "SELECT id, title, assignee, model_override, provider_override FROM tasks "
        "WHERE model_override IS NOT NULL AND status NOT IN ('done', 'archived') ORDER BY created_at").fetchall()
    report, seen = SweepReport(), {}
    for row in rows:
        report.checked += 1
        key = (row["model_override"], row["provider_override"] or "", row["assignee"] or "")
        if key not in seen:
            seen[key] = resolve_pin(key[0], key[1] or None, assignee=key[2] or None)
        res = seen[key]
        if res.status == "unverified":
            report.unverified += 1
        if res.status != "unresolved":
            continue
        pin = StalePin(row["id"], row["title"] or "", key[0], res.provider or key[1], res.detail, res.serves,
                       assignee=key[2], provider_override=key[1])
        report.stale.append(pin)
        if post:
            _report(conn, pin, command)
    return report


_last_sweep: dict[str, float] = {}
_interval: dict[str, int] = {}
_running: set[str] = set()
_lock = threading.Lock()


def _sweep_on_own_connection(db: str) -> None:
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.config import load_config_readonly

    try:
        config = load_config_readonly() or {}
        cfg = settings(config)
        with _lock:
            _interval[db] = cfg["interval_seconds"]
        if not cfg["enabled"]:
            return
        with kbc.connect_closing(Path(db)) as conn:
            sweep(conn, config=config)
    except Exception:  # health: allow BLE001 -- a sweep is advisory and must never break dispatch
        logger.warning("kanban pin check sweep failed", exc_info=True)
    finally:
        with _lock:
            _running.discard(db)


def maybe_sweep(conn: sqlite3.Connection) -> None:
    """Dispatch hook: start :func:`sweep` on its own thread and connection, at most once per
    ``kanban.pin_check.interval_seconds`` per board and never overlapping itself. The caller does not
    wait: the config read, provider checks and the owner notice all run off the dispatch path. The
    cadence uses the interval the last sweep read from config (the default before the first)."""
    db = next((r["file"] for r in conn.execute("PRAGMA database_list") if r["name"] == "main"), "")
    if not db:
        return
    now = time.monotonic()
    with _lock:
        if db in _running or now - _last_sweep.get(db, -1e12) < _interval.get(db, DEFAULT_INTERVAL_SECONDS):
            return
        _last_sweep[db] = now
        _running.add(db)
    try:
        spawn_context_thread(_sweep_on_own_connection, name="kanban-pin-sweep", args=(db,)).start()
    except RuntimeError:  # health: allow BLE001 -- advisory: a sweep that cannot start must not break dispatch
        logger.warning("kanban pin check sweep could not start", exc_info=True)
        with _lock:
            _running.discard(db)
