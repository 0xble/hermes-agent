"""Native Telegram topic retirement. State lives beside goals/loops in state_meta.

The turn-completion hook only wakes this executor. It is never a delivery receipt.
The executor sends its own short, thread-strict closing line and persists the
transport acknowledgement before it can dispatch a destructive request.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import asdict

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.telegram_topic_sessions import TopicRequestError
from gateway.wake import WakeNotAccepted, WakeSuperseded

logger = logging.getLogger(__name__)
PREFIX = "telegram_retire:"
NOTICE = "This topic is retiring and no longer accepts new work."
# Telegram flood waits and timeouts clear on their own. Retry those automatically instead of
# failing the retirement (2026-10-29: a FLOOD_WAIT during a handoff relay left a topic "failed").
_TRANSIENT_MARKERS = (
    "rate_limited", "flood_wait", '"retryable":true', "timed out", "timeouterror", "emaxconnsession"
)
_TRANSIENT_RETRY_LIMIT = 6
# Automatic recovery must stay inside the original closing attempt's window. A failure
# recorded before the resend existed cannot turn into a delete after a deploy.
_AUTO_RETRY_FRESHNESS_SECONDS = 24 * 60 * 60
# Telegram can keep answering for a topic it just deleted. Read the exact topic back with backoff
# before calling a delete unconfirmed (2026-11-26: 375507 and 426261 were deleted, then reported failed).
_DELETE_VERIFY_DELAYS = (2, 5, 10, 20, 30)


class DeleteReadbackUnavailable(TopicRequestError):
    """Exact readback is unavailable; do not proceed with deletion or recovery."""


class DeleteUnconfirmed(RuntimeError):
    """The delete was dispatched but the exact-topic readback has not shown it gone yet."""


async def _confirm_deleted(bot, source, runner):
    for delay in (0, *_DELETE_VERIFY_DELAYS):
        if delay:
            await asyncio.sleep(delay)
        try:
            if await _probe_deleted(bot, source, runner=runner, read_only=True):
                return True
        except Exception as exc:
            if _transient_delay(exc) is None:
                raise
    return False
# A failed retirement is still a standing user request. Housekeeping re-runs it with the saved
# decisions on a doubling backoff (2026-10-30: 28 topics sat "failed" after faults that had cleared
# or been fixed, because only a new user request ever retried one). Exhausted retries stay failed.
_AUTO_RETRY_LIMIT = 5
_AUTO_RETRY_BASE_SECONDS = 600
_AUTO_RETRY_MAX_SECONDS = 6 * 3600
# Four independent readbacks overlap without flooding Telegram or housekeeping.
_RESUME_CONCURRENCY = 4


def _transient_delay(exc) -> float | None:
    """Seconds to wait before retrying a transient failure, or None when it is not transient."""
    if isinstance(exc, WakeNotAccepted):
        # Admission did not run the turn; leave the saved preparation waiting for capacity.
        return 30.0 if not exc.permanent and not isinstance(exc, WakeSuperseded) else None
    text = str(exc).lower().replace("\\", "").replace(" ", "")
    if not (isinstance(exc, asyncio.TimeoutError) or any(marker in text for marker in _TRANSIENT_MARKERS)):
        return None
    match = re.search(r'retry_after_seconds":(\d+)', text)
    return float(min(max(int(match.group(1)) + 5 if match else 30, 10), 600))


def _schedule_retry(runner, source, delay: float) -> None:
    async def retry():
        await asyncio.sleep(delay)
        async with runner._async_profile_scope_for_source(source):
            await advance(runner, source)

    tasks = getattr(runner, "_telegram_retire_retries", None)
    if tasks is None:
        tasks = runner._telegram_retire_retries = set()
    task = asyncio.get_running_loop().create_task(retry())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def _retry_preparation_refusal(runner, source, state, exc, delay):
    """Only the current waiting generation can spend a preparation retry."""
    def transition(current):
        if (not current or current["generation"] != state["generation"] or current["phase"] != "waiting"
                or _missing_merge_receipt(current) or current["session_id"] != state["session_id"]
                or current.get("preparation_retry_at", 0) > time.time()):
            return None
        attempts = int(current.get("transient_retries") or 0)
        if attempts < _TRANSIENT_RETRY_LIMIT:
            current.update(transient_retries=attempts + 1, preparation_retry_at=time.time() + delay)
        else:
            current.update(phase="failed", error=str(exc), failed_at=time.time(), preparation_retry_exhausted=True)
        return current

    updated = await _update_state(runner, source, transition)
    if not updated:
        return
    if updated["phase"] == "waiting":
        _schedule_retry(runner, source, delay)
        return
    logger.warning("Topic retirement preparation for %s exhausted its retries: %s", updated["session_key"], exc)
    await _post_failure_notice(runner, source, updated, " Ask here to retry or cancel it.")





async def record_preparation_refusal(runner, event, limit_message):
    from gateway.telegram_retire_prepare import forget_refused_preparation
    metadata = event.metadata
    source = event.source
    generation = metadata["retirement_generation"]
    try:
        state = await _current(runner, source, generation)
        if (state and state["phase"] == "waiting" and state["session_id"] == metadata.get("gateway_session_id")):
            await _retry_preparation_refusal(runner, source, state, limit_message, 30.0)
    except RetirementSuperseded:
        pass  # A newer decision owns the topic.
    finally:
        forget_refused_preparation(runner, event)


def state_key(source):
    return f"{PREFIX}{source.profile or 'default'}:{source.chat_id}:{source.thread_id}"


def _drop_legacy_control_handoffs(state):
    """Old approvals and receipts for controls have no meaning on resume."""
    kinds = {"goal", "loop"}
    for kind in kinds:
        state.get("owners", {}).pop(kind, None)
    for key, handoff in list(state.get("handoffs", {}).items()):
        if key in kinds or handoff.get("item", {}).get("kind") in kinds:
            del state["handoffs"][key]
    for field in ("prepared_controls", "cancelled_controls"):
        state.pop(field, None)
    if preparation := state.get("preparation"):
        preparation["items"] = [item for item in preparation.get("items", []) if item.get("kind") not in kinds]
    return state


async def load(runner, source):
    if source.platform != Platform.TELEGRAM or not source.thread_id:
        return None
    db = getattr(runner, "_session_db", None)
    if db is None:
        return None
    raw = await db.get_meta(state_key(source))
    return _drop_legacy_control_handoffs(json.loads(raw)) if isinstance(raw, str) and raw else None


class RetirementSuperseded(Exception):
    """A control request fenced an older executor generation."""


async def _update_state(runner, source, update, *, effect=None):
    """Check the routed writer epoch and transition the topic in one SQLite transaction."""
    from gateway.session_authorities import active_authority
    from hermes_state_runtime import RuntimeStoreError, _epoch

    db, key = runner._session_db, state_key(source)
    authority = active_authority(runner)
    epoch = authority.epoch if authority is not None else None
    if authority is None and getattr(runner, "session_authorities", None) is not None:
        raise RetirementSuperseded

    def write(conn):
        if epoch is not None:
            try:
                _epoch(conn, epoch)
            except RuntimeStoreError as exc:
                raise RetirementSuperseded from exc
        elif conn.execute("SELECT 1 FROM runtime_epoch WHERE singleton = 1").fetchone():
            raise RetirementSuperseded
        row = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
        state = update(json.loads(row[0]) if row else None)
        if state is not None:
            if effect is not None:
                effect(conn, state)
            # SQLite holds the writer lock from the epoch/generation check to this upsert.
            conn.execute("INSERT INTO state_meta (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, json.dumps(state)))
        return state

    return await db._execute_write(write)


def keep_concurrent_writes(state, current):
    """Fold writes another path committed to this generation into a stale snapshot: user
    activity and Kanban card ownership are facts a later whole-row save must not undo."""
    if current.get("user_active_at") and not state.get("user_active_at"):
        state["user_active_at"] = current["user_active_at"]
    handoffs = state.setdefault("handoffs", {})
    for item_id, saved in current.get("handoffs", {}).items():
        if not saved.get("kanban_card"):
            continue
        if item_id not in handoffs:
            handoffs[item_id] = saved
        else:
            handoffs[item_id].setdefault("kanban_card", saved["kanban_card"])


def _accepts_preparation(state, generation):
    return (state and state["generation"] == generation and state["phase"] in {"pending", "waiting"}
            and not _missing_merge_receipt(state))


async def save(runner, source, state, *, force=False, expected_generation="", retry_of=""):
    def transition(current):
        if expected_generation and not _accepts_preparation(current, expected_generation):
            raise TopicRequestError("Retirement preparation was superseded. No topic was changed.")
        if not force and current and current["generation"] != state["generation"]:
            raise RetirementSuperseded
        if retry_of and (not current or current["generation"] != retry_of or current["phase"] != "failed"
                         or current.get("user_active_at") or not _retryable(current)):
            raise RetirementSuperseded
        # Activity may have read the failed row just before the absence probe committed.
        if current and current["generation"] == state["generation"] and _missing_merge_receipt(current):
            if state.get("user_active_at"):
                current["user_active_at"] = state["user_active_at"]
            return current
        if current and current["generation"] == state["generation"]:
            keep_concurrent_writes(state, current)
        return state

    return await _update_state(runner, source, transition)


def _carry_closing_attempt(state, previous):
    if previous.get("closing_attempt"):
        state["closing_attempt"] = previous["closing_attempt"]


def _obligation_owners(owners):
    if not isinstance(owners, dict):
        return owners  # validate_decision reports malformed requests.
    return {key: value for key, value in owners.items() if key not in {"goal", "loop"}}


async def request(runner, source, *, target=None, now=False, cancel=False, owners=None, reason="", generation="", context="",
                  retry_of="", auto_retries=0):
    if source.platform != Platform.TELEGRAM or not source.thread_id or str(source.thread_id) in {"0", "1"}:
        raise TopicRequestError("Retirement requires a non-General Telegram topic.")
    if runner._session_db is None:
        raise TopicRequestError("Session storage is unavailable. The topic was not changed.")
    existing = await load(runner, source)
    from gateway.telegram_retire_prepare import save_decision, validate_decision
    owners = _obligation_owners(owners)
    validate_decision(existing, owners, generation)
    target = target.strip() if target is not None else None
    reason, context = reason.strip(), context.strip()
    if existing and existing["phase"] == "delete_unresolved":
        # Only an explicit request retries recovery after a failed dispatch.
        # Serialize the existence check against an executor already in flight.
        locks = getattr(runner, "_telegram_retire_locks", None)
        if locks is None:
            locks = runner._telegram_retire_locks = {}
        lock = locks.setdefault(state_key(source), asyncio.Lock())
        if lock.locked():
            raise TopicRequestError("Topic deletion is still being reconciled. Retry the command after it settles.")
        async with lock:
            current = await load(runner, source)
            if not current or current["generation"] != existing["generation"] or current["phase"] != "delete_unresolved":
                raise TopicRequestError("Retirement changed during recovery. Retry the command.")
            bot = getattr(runner._delivery_adapter_for(source), "_bot", None)
            if bot is None:
                raise TopicRequestError("Telegram bot is disconnected. The previous deletion is unresolved.")
            if await _probe_deleted(bot, source, runner=runner):
                await _unbind(runner, source, existing)
                return {"action": "cancel_retire" if cancel else "retire", "status": "done",
                        "thread_id": str(source.thread_id)}
            # Exact-topic existence makes cancellation safe. A retry instead
            # starts a new generation, re-inventories work and closes again.
            existing["phase"] = "failed"
            await save(runner, source, existing)
    if cancel:
        if existing and existing["phase"] in {"deleting", "delete_unresolved"}:
            raise TopicRequestError("Topic deletion has already been dispatched and cannot be cancelled.")
        if existing and existing["phase"] != "done":
            existing["phase"] = "cancelled"
            existing["generation"] = uuid.uuid4().hex
            await save(runner, source, existing, force=True, expected_generation=generation)
        return {"action": "cancel_retire", "status": "cancelled", "thread_id": str(source.thread_id)}
    if existing and existing["phase"] in {"deleting", "delete_unresolved", "done"}:
        return {"action": "retire", "status": existing["phase"], "thread_id": str(source.thread_id)}
    session_key = runner._session_key_for_source(source)
    session_id = await asyncio.to_thread(runner.session_store.peek_session_id, session_key)
    if not session_id:
        raise TopicRequestError("This topic has no bound session to retire.")
    # A changed decision fences preparation and closing callbacks without losing
    # receipt/transfer proofs for obligations already moved by an earlier turn.
    continuing = existing and existing["phase"] not in {"cancelled", "failed"}
    previous = existing or {}
    selected_owners = {**(previous.get("owners", {}) if continuing else {}), **(owners or {})}
    selected_target = target if target is not None else (previous.get("target", "") if continuing else "")
    selected_reason = reason or (previous.get("reason", "") if continuing else "")
    selected_context = context or (previous.get("context", "") if continuing else "")
    if (continuing and selected_target == previous.get("target", "")
            and selected_owners == previous.get("owners", {}) and selected_reason == previous.get("reason", "")
            and selected_context == previous.get("context", "")):
        state = previous
    else:
        if existing and existing["phase"] == "failed":
            from gateway.telegram_retire_work import recover_context_receipt
            # Do not lose the only existing receipt identity when a user retry
            # replaces the generation and its historical error text.
            await recover_context_receipt(runner, source, existing)
        state = {
            "generation": uuid.uuid4().hex, "phase": "pending", "session_id": session_id,
            "session_key": session_key, "target": selected_target, "owners": selected_owners,
            "reason": selected_reason, "context": selected_context, "mode": "now" if now else "after_turn",
            "requested_at": time.time(), "source": {**asdict(source), "platform": "telegram"},
            "handoffs": (existing or {}).get("handoffs", {}) if existing and existing["phase"] != "cancelled" else {},
        }
        # Receipt idempotency and executor cancellation are different identities.
        # A control generation must fence stale saves without duplicating work.
        if state["handoffs"]:
            state["handoff_generation"] = previous.get("handoff_generation", previous["generation"])
        if auto_retries:
            state["auto_retries"] = auto_retries
            _carry_closing_attempt(state, previous)
    await save_decision(runner, source, state, previous, generation, retry_of)
    if now:
        adapter = runner._delivery_adapter_for(source)
        agent = (getattr(runner, "_running_agents", {}) or {}).get(session_key)
        if agent is not None and callable(getattr(agent, "interrupt", None)):
            agent.interrupt("Topic retirement requested now")
        if adapter is not None:
            # Keep queued obligations: now interrupts the turn, it does not discard work.
            await adapter.cancel_session_processing(session_key, discard_pending=False)
    return {"action": "retire", "status": "queued", "thread_id": str(source.thread_id),
            "generation": state["generation"], "effective_when": "after_current_turn"}


async def intercept(runner, event):
    """Called before both adapter queuing and runner dispatch. None means continue."""
    state = await load(runner, event.source)
    preparation = (getattr(event, "metadata", None) or {}).get("retirement_generation")
    if event.internal and preparation and not _accepts_preparation(state, preparation):
        return ""
    if state and not event.internal and _missing_merge_receipt(state):
        # A held row's topic is confirmed gone, whatever its phase: refuse late input
        # without posting into it or admitting a turn. Cancellation stays on the tool.
        return ""
    if state and state["phase"] == "failed" and not event.internal and not state.get("user_active_at"):
        # Working in the topic again after a failure means it stays: no automatic retry.
        state["user_active_at"] = time.time()
        try:
            committed = await save(runner, event.source, state)
        except RetirementSuperseded:
            committed = await load(runner, event.source)  # an automatic retry won: judge this input against it
        if committed and _missing_merge_receipt(committed):
            return ""  # the absence hold committed after this snapshot was read
        state = committed
    # A stalled retirement admits the user so the agent's telegram_topic tool can retry or cancel it.
    if not state or state["phase"] in {"cancelled", "done", "failed", "delete_unresolved"}:
        return None
    if event.internal:
        # Already-owned completion work may settle while retirement waits. The
        # admission fence is for new user work, not a way to discard results.
        return None
    return NOTICE


async def preparation_is_current(runner, event) -> bool:
    """The execution-boundary recheck for a preparation wake admitted earlier."""
    preparation = (getattr(event, "metadata", None) or {}).get("retirement_generation")
    if not (getattr(event, "internal", False) and preparation):
        return True
    return _accepts_preparation(await load(runner, event.source), preparation)


def confirmed(result, source=None):
    """No outbox acceptance, held retry, partial send or missing transport ID authorizes delete."""
    raw = getattr(result, "raw_response", None)
    if isinstance(raw, dict):
        if raw.get("thread_fallback") or raw.get("undelivered_chunks"):
            return False
        if len(raw.get("message_ids") or []) > 1 and raw.get("requested_thread_id") is None:
            return False
        if source is not None and raw.get("requested_thread_id") is not None and str(raw["requested_thread_id"]) != str(source.thread_id):
            return False
    if getattr(result, "continuation_message_ids", None):
        ids = {str(value) for value in raw.get("message_ids", [])} if isinstance(raw, dict) else set()
        if not {str(result.message_id), *map(str, result.continuation_message_ids)} <= ids:
            return False
    return bool(result is not None and result.success and result.message_id
                and not result.error and not result.deferred and not result.held
                and not (isinstance(result.raw_response, dict)
                         and result.raw_response.get("partial_overflow")))


async def _current(runner, source, generation):
    state = await load(runner, source)
    return state if state and state["generation"] == generation and state["phase"] not in {"cancelled", "done"} else None


def _has_telegram_cli():
    from hermes_platform.resolver import locate_command
    return bool(locate_command("telegram").command)


async def _probe_deleted(bot, source, *, runner=None, read_only=False):
    from gateway.telegram_retire_work import cli
    if runner is not None and _has_telegram_cli():
        topics = await cli(runner, source, "telegram", "--agent", "topic", "list",
                           await _cli_peer(bot, source), "--id", str(source.thread_id))
        if not isinstance(topics, list):
            raise RuntimeError("Exact-topic lookup returned an incomplete response")
        return not topics
    if read_only:
        return False
    # The Bot API has no exact, quiet topic lookup. Never post to test for absence.
    raise DeleteReadbackUnavailable("Telegram CLI is required to reconcile topic deletion.")


async def _cli_peer(bot, source):
    if source.chat_type != "dm":
        return str(source.chat_id)
    # The Bot API's DM chat_id is the user. MTProto addresses the bot dialog.
    me = await bot.get_me()
    return "@" + me.username if me.username else str(me.id)


def _clear_source_controls(conn, state):
    from hermes_cli.goals import GoalManager
    from hermes_cli.loops import LoopManager

    sid = state["session_id"]
    terminal = {"cleared", "done", "completed", "stopped", "cancelled"}
    for kind, manager in (("goal", GoalManager), ("loop", LoopManager)):
        key = f"{kind}:{sid}"
        raw = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
        if not raw or json.loads(raw[0]).get("status") in terminal:
            continue
        control = manager(sid, cursor=conn)
        if isinstance(control, GoalManager):
            control.clear(reason="Telegram topic retired", authority="telegram_topic_retire")
        else:
            control.clear()
        after = conn.execute("SELECT value FROM state_meta WHERE key = ?", (key,)).fetchone()
        if after and json.loads(after[0]).get("status") not in terminal:
            raise RuntimeError(f"Source {kind} did not clear during retirement finalization")


async def _unbind(runner, source, state):
    profile = source.profile or "default"
    if await asyncio.to_thread(runner.session_store.peek_session_id, state["session_key"]) not in {None, state["session_id"]}:
        raise RetirementSuperseded

    def current_for_cleanup(current):
        if (not current or current["generation"] != state["generation"]
                or current["session_id"] != state["session_id"] or current["phase"] != state["phase"]):
            raise RetirementSuperseded
        return _drop_legacy_control_handoffs(current)

    await _update_state(runner, source, current_for_cleanup, effect=_clear_source_controls)
    from gateway.telegram_retire_prepare import redirect_owner
    await redirect_owner(runner, source, state)
    await runner._session_db.delete_telegram_topic_binding(
        chat_id=str(source.chat_id), thread_id=str(source.thread_id), profile_name=profile)
    if not await asyncio.to_thread(runner.session_store.unbind_session, state["session_key"], state["session_id"]):
        raise RuntimeError("Topic routing changed before unbinding, session was preserved")
    if not await runner._session_db.unbind_gateway_session_peer(state["session_key"], state["session_id"]):
        raise RuntimeError("Persisted topic routing changed before unbinding, session was preserved")
    state["phase"] = "done"
    await save(runner, source, state)


def _missing_merge_receipt(state):
    return (state.get("disposition") or {}).get("status") == "merge_receipt_missing"


async def _record_merge_receipt_missing(runner, source, generation, target):
    """Surface a gone topic whose merge cannot be proven, instead of leaving it silently pending.
    It records what was observed and changes nothing else: no phase change, send or unbind."""
    def mark(current):
        if (not current or current["generation"] != generation or current["phase"] in {"done", "cancelled"}
                or _missing_merge_receipt(current)):
            return None
        current["disposition"] = {
            "status": "merge_receipt_missing", "generation": generation, "chat_id": str(source.chat_id),
            "thread_id": str(source.thread_id), "observed_at": time.time(), "phase_at_finalization": current["phase"],
            "message": f"The topic is gone, but its merge into {target} has no saved destination and context "
                       "receipt. It was not marked done. Verify the destination and the context transfer."}
        return current

    try:
        marked = await _update_state(runner, source, mark)
    except RetirementSuperseded:
        return
    if marked:
        logger.warning("Topic retirement for %s needs attention: merge_receipt_missing", state_key(source))


async def _finalize_absent(runner, source, state, bot):
    """Return whether passive recovery owns this pass, including when work blocks it."""
    from gateway.telegram_retire_work import inventory, settle_handoffs
    key, generation = state["session_key"], state["generation"]
    if await asyncio.to_thread(runner.session_store.peek_session_id, key) not in {None, state["session_id"]}:
        return False
    if bot is None:
        return False
    try:
        absent = await _probe_deleted(bot, source, runner=runner, read_only=True)
    except Exception as exc:
        if _transient_delay(exc) is not None:
            raise
        logger.debug("Read-only topic absence probe was inconclusive for %s", key, exc_info=True)
        return False
    if not absent:
        return False
    # No new source-topic turn or closing send is possible. A requested merge
    # must already have a saved destination and context handoff to reconcile.
    if state.get("target") and (not state.get("merge_destination") or not any(
            record.get("item", {}).get("kind") == "context" for record in state["handoffs"].values())):
        await _record_merge_receipt_missing(runner, source, generation, state["target"])
        return True
    await settle_handoffs(runner, source, state)
    items = await inventory(runner, source, state)
    current = await _current(runner, source, generation)
    if (not current or current["phase"] not in {"failed", "pending", "waiting"} or runner._is_session_running(key)
            or await asyncio.to_thread(runner.session_store.peek_session_id, key) not in {None, state["session_id"]}):
        return True
    if items:
        return True
    # This records observed absence, not a claim that a closing send succeeded.
    # Historical errors and any real closing receipt remain unchanged.
    current["disposition"] = {"status": "absent_at_finalization", "generation": generation,
                              "chat_id": str(source.chat_id), "thread_id": str(source.thread_id),
                              "observed_at": time.time(), "phase_at_finalization": current["phase"]}
    await _unbind(runner, source, current)
    return True


async def _recover_retirement(runner, source, state, bot):
    """Do not prepare or close an absent topic while its existing work settles."""
    if state["phase"] == "failed":
        try:
            await _finalize_absent(runner, source, state, bot)
        except Exception as exc:
            if _transient_delay(exc) is not None:
                raise
            logger.debug("Absent-topic retirement recovery remains blocked for %s", state["session_key"], exc_info=True)
        try:
            await _auto_retry(runner, source, state["generation"])
        except Exception:
            logger.warning("Automatic retirement retry could not start for %s", state["session_key"], exc_info=True)
        return True
    if state["phase"] not in {"pending", "waiting"} or state.get("closing_attempt") or state.get("closing_receipt"):
        return False
    try:
        return await _finalize_absent(runner, source, state, bot)
    except Exception as exc:
        if _transient_delay(exc) is not None:
            raise
        # Confirmed absence with unsettled work cannot authorize a closing send.
        logger.debug("Absent-topic retirement recovery remains blocked for %s", state["session_key"], exc_info=True)
        return True


async def _close_for_deletion(runner, source, state, adapter):
    """Persist exact-topic closing authority before the caller may delete the topic."""
    generation = state["generation"]
    if state.get("closing_attempt"):
        # Only an interrupted send (cancellation or restart: no result came back) reaches
        # here, and this lock proves no send is in flight. The next advance() resends at once
        # and deletes only after a fresh confirmed receipt, so the worst case is one repeated
        # note. A returned-but-unconfirmed send, or
        # an interruption too old to be this executor's own, stays a person's call.
        if (state.get("closing_delivery_unconfirmed") or time.time() - float(state["closing_attempt"])
                > _AUTO_RETRY_FRESHNESS_SECONDS):
            raise RuntimeError("Closing delivery is unresolved. Cancel retirement before retrying.")
        logger.info("Resending the interrupted closing note for %s", state["session_key"])
    # An interrupted resend does not extend the original approval window.
    state.setdefault("closing_attempt", time.time())
    await save(runner, source, state)
    from gateway.telegram_retire_prepare import closing_note
    state = await _current(runner, source, generation)
    if not state:
        return None
    try:
        # Thread-strict: a gone topic refuses rather than falling back to the chat root, so
        # a retry can never repeat the note outside the topic.
        result = await adapter.send(
            str(source.chat_id), closing_note(state),
            metadata={"thread_id": str(source.thread_id), "telegram_topic_retire_closing": True},
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        # A send that raised may have reached the chat (a lost response). Not interrupted.
        await _mark_closing_unconfirmed(runner, source, generation)
        raise
    state = await _current(runner, source, generation)
    if not state:
        return None
    if not confirmed(result, source):
        # A result came back, so this was not an interruption. The note may already be
        # visible (thread fallback, partial chunks, held/deferred, no message ID): never
        # resend it automatically and never let it authorize deletion.
        await _mark_closing_unconfirmed(runner, source, generation)
        raise RuntimeError("Closing reply was not fully acknowledged in this topic. The topic was kept.")
    state["closing_receipt"] = {
        "generation": generation, "message_id": str(result.message_id),
        "chat_id": str(source.chat_id), "thread_id": str(source.thread_id), "delivered_at": time.time(),
    }
    state["phase"] = "deleting"
    await save(runner, source, state)
    return state


async def advance(runner, source):
    """Resume persisted retirement only after the active turn relinquishes its lane."""
    from gateway.telegram_retire_work import HandoffPending
    state = await load(runner, source)
    if not state or state["phase"] in {"cancelled", "done"}:
        return
    key = state["session_key"]
    adapter = runner._delivery_adapter_for(source)
    if adapter is None or runner._is_session_running(key):
        return
    tasks = getattr(adapter, "_session_tasks", {})
    task = tasks.get(key)
    if task is not None and task is not asyncio.current_task() and not task.done():
        return
    locks = getattr(runner, "_telegram_retire_locks", None)
    if locks is None:
        locks = runner._telegram_retire_locks = {}
    lock = locks.setdefault(state_key(source), asyncio.Lock())
    if lock.locked():
        return
    async with lock:
        state = await _current(runner, source, state["generation"])
        if not state or _missing_merge_receipt(state):
            return
        generation = state["generation"]
        if state["phase"] == "waiting" and time.time() < state.get("preparation_retry_at", 0):
            return
        bot = getattr(adapter, "_bot", None)
        try:
            if await _recover_retirement(runner, source, state, bot):
                return
            if bot is None:
                raise RuntimeError("Telegram bot is disconnected")
            if state["phase"] in {"deleting", "delete_unresolved"}:
                # A restart/timeout cannot authorize a second delete. Reconcile
                # first using the saved successful closing acknowledgement.
                receipt = state.get("closing_receipt") or {}
                if (receipt.get("generation") != generation or not receipt.get("message_id")
                        or receipt.get("chat_id") != str(source.chat_id)
                        or receipt.get("thread_id") != str(source.thread_id)):
                    raise RuntimeError("Missing exact-topic confirmed closing receipt")
                if await _probe_deleted(bot, source, runner=runner, read_only=True):
                    state = await _current(runner, source, generation)
                    if state:
                        await _unbind(runner, source, state)
                elif state["phase"] == "deleting":
                    raise DeleteUnconfirmed("The previous delete was not confirmed")
                return
            if not _has_telegram_cli():
                raise DeleteReadbackUnavailable("Telegram CLI is required for deletion readback; the topic was kept.")
            from gateway.telegram_retire_work import prepare
            # Inventory happens here, after the turn, not when retirement was requested.
            if await asyncio.to_thread(runner.session_store.peek_session_id, key) != state["session_id"]:
                raise RuntimeError("The bound session changed during retirement. Cancel and retry from its current session.")
            if not await prepare(runner, source, state):
                return
            state = await _current(runner, source, generation)
            if not state:
                return
            state = await _close_for_deletion(runner, source, state, adapter)
            if not state:
                return
            # Cancellation changes the generation before this check. No await
            # separates the final fence from initiating the destructive request.
            if not await _current(runner, source, generation):
                return
            try:
                if await bot.delete_forum_topic(chat_id=int(source.chat_id), message_thread_id=int(source.thread_id)) is not True:
                    raise RuntimeError("Telegram did not acknowledge topic deletion")
            except Exception:
                # A lost response can mean the topic is already gone. Reconcile
                # the exact thread before invoking the user-CLI fallback once.
                if await _probe_deleted(bot, source, runner=runner):
                    await _unbind(runner, source, state)
                    return
                from gateway.telegram_retire_work import cli
                peer = await _cli_peer(bot, source)
                await cli(runner, source, "telegram", "--agent", "--yes", "topic", "delete",
                          str(peer), str(source.thread_id))
            if not await _confirm_deleted(bot, source, runner):
                raise DeleteUnconfirmed("Telegram still accepts messages in the topic after deletion")
            await _unbind(runner, source, state)
        except asyncio.CancelledError:
            raise
        except RetirementSuperseded:
            return
        except DeleteUnconfirmed as exc:
            # The delete was dispatched and the readback is only lagging. Never post into a topic that
            # may be gone (it falls back to the chat root) or fail it: housekeeping keeps reading it back.
            current = await _current(runner, source, generation)
            if current:
                current["phase"] = "delete_unresolved"
                current["error"] = str(exc)
                await save(runner, source, current)
            logger.warning("Topic deletion for %s is not yet confirmed; reconciling read-only: %s", key, exc)
        except HandoffPending:
            # The receipt is durable. Housekeeping rechecks it without
            # repeating the handoff or treating a busy destination as failure.
            current = await _current(runner, source, generation)
            if current:
                current["phase"] = "pending"
                await save(runner, source, current)
        except Exception as exc:  # health: allow BLE001 -- terminal boundary of the retire executor, _record_failure logs the traceback
            if state and state["phase"] == "delete_unresolved":
                # A deleted topic cannot receive another user retry. Quietly
                # reconcile read-only evidence without replaying sends/deletes.
                logger.debug("Topic retirement reconciliation deferred for %s: %s", key, exc)
                return
            current = await _current(runner, source, generation)
            delay = _transient_delay(exc)
            if current and current["phase"] == "waiting" and isinstance(exc, WakeNotAccepted) and delay is not None:
                try:
                    await _retry_preparation_refusal(runner, source, current, exc, delay)
                except RetirementSuperseded:
                    pass
                return
            if (current and delay is not None and current["phase"] not in {"deleting", "delete_unresolved"}
                    and not current.get("closing_attempt")
                    and int(current.get("transient_retries") or 0) < _TRANSIENT_RETRY_LIMIT):
                # Nothing destructive has been attempted yet, so the same phase can simply run again.
                current["transient_retries"] = int(current.get("transient_retries") or 0) + 1
                await save(runner, source, current)
                logger.info("Topic retirement for %s hit a transient error; retry %d in %.0fs: %s",
                            key, current["transient_retries"], delay, exc)
                _schedule_retry(runner, source, delay)
                return
            await _record_failure(runner, source, generation, exc)


async def _record_failure(runner, source, generation, exc):
    def transition(current):
        if not current or current["generation"] != generation or _missing_merge_receipt(current) or current["phase"] not in {
                "pending", "waiting", "deleting"}:
            return None  # A decision or another executor already settled this attempt.
        current.update(phase="delete_unresolved" if current["phase"] == "deleting" else "failed",
                       error=str(exc), failed_at=time.time())
        if isinstance(exc, DeleteReadbackUnavailable):
            current["delete_readback_unavailable"] = True
        return current

    try:
        current = await _update_state(runner, source, transition)
    except RetirementSuperseded:
        return
    if not current:
        return
    logger.warning("Topic retirement failed for %s: %s", current["session_key"], exc, exc_info=True)
    retries = int(current.get("auto_retries") or 0)
    retryable = current["phase"] == "failed" and _retryable(current) and await asyncio.to_thread(
        runner.session_store.peek_session_id, current["session_key"]) == current["session_id"]
    if retryable and 0 < retries < _AUTO_RETRY_LIMIT:
        return  # An automatic retry failing again stays quiet until the retries run out.
    if retryable and retries < _AUTO_RETRY_LIMIT:
        recovery = " I'll retry it automatically unless you keep working here. Ask here to cancel it."
    elif retryable:
        recovery = f" {retries} automatic retries also failed. Ask here to retry or cancel it."
    else:
        recovery = " Ask here to retry or cancel it."
    await _post_failure_notice(runner, source, current, recovery)


async def _post_failure_notice(runner, source, state, recovery):
    adapter = runner._delivery_adapter_for(source)
    if adapter is None:
        return

    def claim(current):
        if (not current or current["generation"] != state["generation"] or current["phase"] != state["phase"]
                or _missing_merge_receipt(current) or current.get("failure_notice_claimed")):
            return None
        # Claim before sending: a crash or lost reply cannot justify another post.
        current["failure_notice_claimed"] = True
        return current

    try:
        claimed = await _update_state(runner, source, claim)
    except RetirementSuperseded:
        return
    if claimed:
        await adapter.send(str(source.chat_id), f"Topic retirement failed: {claimed['error']}{recovery}",
                           metadata={"thread_id": str(source.thread_id), "telegram_topic_retire_closing": True})





def _retryable(state):
    """Fresh failures retry automatically. A confirmed closing note never does (the topic may be
    deleting), nor does a closing send that returned unconfirmed (it may already be visible), nor a
    closing attempt that failed outside the freshness window."""
    failed_at = float(state.get("failed_at") or 0.0)
    # Before closing_delivery_unconfirmed existed, a returned-but-unconfirmed send failed with this text.
    legacy_unconfirmed = str(state.get("error") or "").startswith("Closing reply was not fully acknowledged")
    if (not failed_at or state.get("disposition") or state.get("preparation_retry_exhausted")
            or state.get("delete_readback_unavailable")
            or state.get("closing_receipt") or state.get("closing_delivery_unconfirmed")
            or legacy_unconfirmed):
        return False
    # Only a closing attempt can lead to a delete on resume: an old one is not today's approval (374814).
    if state.get("closing_attempt"):
        oldest = min(float(state["closing_attempt"]), failed_at)
        if time.time() - oldest > _AUTO_RETRY_FRESHNESS_SECONDS:
            return False
    return True


async def _mark_closing_unconfirmed(runner, source, generation):
    current = await _current(runner, source, generation)
    if current:
        current["closing_delivery_unconfirmed"] = True
        await save(runner, source, current)


async def _auto_retry(runner, source, generation):
    """Re-request a failed retirement with its saved target, owners, reason and context, as a user
    retry would, so receipts and handoffs already made are reconciled rather than repeated."""
    state = await load(runner, source)
    if not state or state["generation"] != generation or state["phase"] != "failed" or not _retryable(state):
        return
    attempts = int(state.get("auto_retries") or 0)
    if attempts >= _AUTO_RETRY_LIMIT or float(state.get("user_active_at") or 0) >= float(state["failed_at"]):
        return
    # The request named this conversation. After /new or /resume the topic holds another one,
    # and only a new request may retire that.
    if await asyncio.to_thread(runner.session_store.peek_session_id, state["session_key"]) != state["session_id"]:
        return
    delay = min(_AUTO_RETRY_BASE_SECONDS * 2 ** attempts, _AUTO_RETRY_MAX_SECONDS)
    if time.time() - float(state["failed_at"]) < delay:
        return
    try:
        await request(runner, source, target=state.get("target") or "", owners=state.get("owners") or {},
                      reason=state.get("reason") or "", context=state.get("context") or "",
                      retry_of=generation, auto_retries=attempts + 1)
    except RetirementSuperseded:
        return  # A cancel, a user retry or the user's own message won.
    except Exception:
        # A retry refused before it could start still spends an attempt and waits out the backoff.
        # Re-read first: the user's activity or a recovered receipt may have landed meanwhile.
        current = await load(runner, source)
        if current and current["generation"] == generation and current["phase"] == "failed":
            current.update(auto_retries=attempts + 1, failed_at=time.time())
            try:
                await save(runner, source, current)
            except RetirementSuperseded:
                pass
        raise
    logger.info("Topic retirement for %s retried automatically (%d of %d)",
                state_key(source), attempts + 1, _AUTO_RETRY_LIMIT)


async def resume_all(runner):
    if getattr(runner, "_session_db", None) is None:
        return
    # Four independent readbacks overlap without flooding Telegram or housekeeping.
    semaphore = asyncio.Semaphore(_RESUME_CONCURRENCY)

    async def resume_one(raw):
        try:
            state = json.loads(raw)
            if state["phase"] in {"cancelled", "done"}:
                return
            source = SessionSource(**{**state["source"], "platform": Platform.TELEGRAM})
            async with semaphore:
                async with runner._async_profile_scope_for_source(source):
                    await advance(runner, source)
        except Exception:
            logger.warning("Unable to resume one topic retirement", exc_info=True)

    await asyncio.gather(*(resume_one(raw) for _, raw in await runner._session_db.list_meta_prefix(PREFIX)))
