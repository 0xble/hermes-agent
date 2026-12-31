"""Discover topic-owned work before retirement and move supported durable owners.

Unknown inventories and transfers fail closed. A relay is not a transfer of a
scheduler callback or process owner, and must never be treated as one.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import asdict, replace
from hermes_platform.resolver import locate_command

from gateway.telegram_retire import save, topic_store
from gateway.telegram_retire_context import authored_definition, handoff_reference


def address(source, session_id):
    return f"hermes:{source.profile or 'default'}/{session_id}"


# A handoff note goes through the session-relay plugin's mailbox, which the gateway drains
# and answers with one receipt per note. A note is often `pending` until the target's next
# turn, so reconcile for a bounded time instead of failing a retirement that is about to
# confirm. Each pass is bounded; housekeeping resumes receipts still in flight.
RELAY_CONFIRM_WAIT = 60
RECEIPT_POLL_SECONDS = 1


class HandoffPending(RuntimeError):
    """The same mailbox note needs reconciliation on a later retirement pass."""


def mailbox_root(runner, source):
    from pathlib import Path
    return Path(runner._resolve_profile_home_for_source(source)) / "session-relay"


def note_id(key, text):
    """A note's id is its key and text, so a retry of the same handoff is the same note."""
    return hashlib.sha256(json.dumps([key, text]).encode("utf-8")).hexdigest()[:32]


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _publish(root, request):
    """Queue the note once: never over a queued, claimed or settled copy of the same id."""
    import os
    import uuid
    from datetime import UTC, datetime
    rid = request["id"]
    inbox = root / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    if ((inbox / f"{rid}.json").exists() or (root / "claimed" / f"{rid}.json").exists()
            or (root / "receipts" / f"{rid}.json").exists()):
        return
    record = {**request, "created_at": datetime.now(UTC).isoformat(timespec="milliseconds")}
    tmp = inbox / f".{rid}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    try:
        os.link(tmp, inbox / f"{rid}.json")  # exclusive: a concurrent copy wins, this one is dropped
    except FileExistsError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


def consumer_problem(home):
    """A live drainer for another profile cannot deliver a note in this mailbox."""
    import threading
    from pathlib import Path
    from gateway.run import _profile_runtime_scope
    from hermes_cli.plugins import get_plugin_manager
    with _profile_runtime_scope(home):
        manager = get_plugin_manager()
        plugins = manager.list_plugins()
    plugin = next((p for p in plugins if p["name"] == "session-relay"), None)
    if plugin is None:
        return "the session-relay plugin is not installed"
    if not plugin["enabled"] or plugin["error"]:
        return f"the session-relay plugin is not loaded: {plugin['error'] or 'disabled'}"
    if not plugin["tools"]:
        return "the session-relay plugin registered no tools"
    if not manager.has_gateway_message_injector:
        return "the profile has no live gateway message injector"
    name = f"plugin:session-relay:drain:{(Path(home) / 'session-relay').resolve()}"
    if not any(t.name == name and t.is_alive() for t in threading.enumerate()):
        return "the session-relay mailbox drainer is not running for this profile"
    return None


async def require_consumer(runner, source):
    problem = await asyncio.to_thread(consumer_problem, runner._resolve_profile_home_for_source(source))
    if problem:
        raise RuntimeError(f"Handoff notes cannot be delivered: {problem}")


async def publish_note(runner, source, request):
    if not runner._plugin_injection_authorized(source, plugin_id="session-relay",
                                               target="Telegram DM topic"):
        raise RuntimeError("session-relay plugin is unavailable or gateway injection is disabled")
    await require_consumer(runner, source)
    await asyncio.to_thread(_publish, mailbox_root(runner, source), request)


def _clear_expired(root, rid):
    """Drop the plugin's `expired` refusal for `rid`, so the same note can be queued again."""
    path = root / "receipts" / f"{rid}.json"
    receipt = _read_json(path)
    if receipt and receipt.get("status") == "refused" and receipt.get("reason") == "expired":
        path.unlink(missing_ok=True)


async def read_receipt(runner, source, rid, wait):
    """The note's receipt once the gateway writes one, or None if none came within `wait`."""
    path = mailbox_root(runner, source) / "receipts" / f"{rid}.json"
    deadline = asyncio.get_running_loop().time() + wait
    while True:
        receipt = await asyncio.to_thread(_read_json, path)
        if receipt is not None or asyncio.get_running_loop().time() >= deadline:
            return receipt
        await asyncio.sleep(RECEIPT_POLL_SECONDS)


async def cli(runner, source, *args, timeout=30):
    from terminal_backends.local import served_profile_child_env
    home = runner._resolve_profile_home_for_source(source)
    env = served_profile_child_env(target_home=home, inherit_credentials=True)
    session_id = await asyncio.to_thread(
        runner.session_store.peek_session_id, runner._session_key_for_source(source))
    env.update(HERMES_SESSION_ID=session_id or "", HERMES_SESSION_PROFILE=source.profile or "default",
               HERMES_SESSION_KEY=runner._session_key_for_source(source))
    executable = locate_command(args[0]).command
    if not executable:
        raise RuntimeError(f"{args[0]} is unavailable")
    proc = await asyncio.create_subprocess_exec(*executable, *args[1:], env=env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        raise
    if proc.returncode:
        raise RuntimeError(f"{args[0]} failed: {stderr.decode(errors='replace')[:300]}")
    result = json.loads(stdout)
    if isinstance(result, dict):
        if result.get("error"):
            raise RuntimeError(f"{args[0]}: {result['error']}")
        return result.get("data", result)
    return result


async def inventory(runner, source, state) -> list[dict]:
    from cron.jobs import _is_recoverable_error_job, is_terminal_job, list_jobs
    from agent.subagents.background import retirement_inventory
    from terminal_backends.process_registry import process_registry

    sid, key = state["session_id"], state["session_key"]
    items = []
    session_reference = _session_reference(source, sid)
    for job in await asyncio.to_thread(list_jobs, include_disabled=True, include_latest=False):
        if is_terminal_job(job) and job.get("state") != "missed" and not _is_recoverable_error_job(job):
            continue  # A missed hold or self-healing recurring job still needs an owner.
        origin = job.get("origin") or {}
        direct = f"telegram:{source.chat_id}:{source.thread_id}"
        points_here = (str(origin.get("platform")) == "telegram"
                       and str(origin.get("chat_id")) == str(source.chat_id)
                       and str(origin.get("thread_id")) == str(source.thread_id))
        attached = str(job.get("attach_to_session") or "") == sid
        delivery = any(direct in (job.get(field) if isinstance(job.get(field), list) else [job.get(field)])
                       for field in ("deliver", "failure_deliver"))
        embedded = _contains_address(authored_definition(job), session_reference)
        if points_here or attached or delivery or embedded:
            items.append({"id": "cron:" + job["id"], "kind": "cron", "title": job.get("name") or job["id"],
                          "record": job})
    for process in await asyncio.to_thread(process_registry.list_sessions, session_key=key):
        if process["status"] == "running":
            items.append({"id": "process:" + process["session_id"], "kind": "process", "title": process["command"],
                          "record": process})
    for delegation in await asyncio.to_thread(retirement_inventory, key, sid):
        items.append({"id": "delegation:" + delegation["delegation_id"], "kind": "delegation",
                      "title": delegation.get("goal") or "Background delegation", "record": delegation})
    return items


async def destination(runner, source, selector):
    """Use the existing exact-title/live-binding lookup, not recency or word overlap."""
    store = await asyncio.to_thread(topic_store, runner)
    matches = await store.aio.routing.live_topic_title_candidates(
        chat_id=str(source.chat_id), topic_name=selector, profile_name=source.profile or "default")
    # The destination is recorded in the retirement state (JSON): the binding row plus the matched title.
    candidates = [{**asdict(match.binding), "title": match.title} for match in matches]
    candidates = [candidate for candidate in candidates if str(candidate["thread_id"]) != str(source.thread_id)]
    if len(candidates) != 1:
        raise ValueError(f"Owner '{selector}' is not 1 unambiguous live topic in this chat.")
    candidate = candidates[0]
    # The existing live matcher validates archive/profile/session state. Reject
    # another retirement too, so simultaneous retirements cannot hand off in a loop.
    from gateway.telegram_retire import load
    owner_source = replace(source, thread_id=str(candidate["thread_id"]))
    pending = await load(runner, owner_source)
    if pending and pending["phase"] not in {"cancelled", "done", "failed"}:
        raise ValueError(f"Owner '{selector}' is also retiring.")
    return candidate


def handoff_key(state, item):
    # A plain token: the mailbox note id derives from it with the note's text.
    binding = json.dumps([state.get("handoff_generation", state["generation"]), item["id"]])
    return "retire-" + hashlib.sha256(binding.encode("utf-8")).hexdigest()


async def _verify_destination(runner, source, dest):
    owner_source = replace(source, thread_id=str(dest["thread_id"]))
    owner_key = runner._session_key_for_source(owner_source)
    if (owner_key != dest["session_key"]
            or await asyncio.to_thread(runner.session_store.peek_session_id, owner_key) != dest["session_id"]):
        raise RuntimeError("Handoff destination binding changed")


async def receipt(runner, source, state, item, dest):
    """Deliver context or a reference to existing work. Only transfer() moves its route."""
    handoff = state.get("handoffs", {}).get(item["id"], {})
    if item["kind"] == "context":
        if handoff.get("receipt_id"):
            if handoff.get("transport") != "session-relay-mailbox":
                raise RuntimeError(f"Unresolved legacy context handoff needs reconciliation: {item['id']}")
            return await confirm_receipt(runner, source, state, handoff, dest)
        await _verify_destination(runner, source, dest)
        body = ("📨 Topic merged\nThe retired topic's lasting subject now lives here. "
                "This context transfer requests no new work or reply.\n---\n"
                + json.dumps(item["record"], ensure_ascii=False))
    else:
        if item["kind"] not in {"cron", "process", "delegation"}:
            raise RuntimeError(f"Unsupported unresolved handoff: {item['id']}")
        await _verify_destination(runner, source, dest)
        body = handoff_reference(source, state, item)
    target = address(source, dest["session_id"])
    receipt_id = note_id(handoff_key(state, item), body)
    if handoff.get("receipt_id"):
        if handoff["receipt_id"] != receipt_id:
            raise RuntimeError(f"Saved handoff does not match the native work reference: {item['id']}")
        return await confirm_receipt(runner, source, state, handoff, dest)
    await publish_note(runner, source, {"id": receipt_id, "target": target,
                                        "sender": address(source, state["session_id"]), "text": body, "fyi": True})
    # Persist before the bounded wait, including when the read fails or the turn is
    # interrupted. Recovery must read this receipt, not send the handoff again.
    handoff = state.setdefault("handoffs", {}).setdefault(item["id"], {"item": item, "moved": False})
    handoff.update(receipt_id=receipt_id, address=target, destination=dest,
                   transport="session-relay-mailbox")
    await save(runner, source, state)
    return await confirm_receipt(runner, source, state, handoff, dest)


async def confirm_receipt(runner, source, state, handoff, dest):
    target = address(source, dest["session_id"])
    receipt_id = handoff["receipt_id"]
    if handoff.get("address") != target:
        raise RuntimeError("Handoff receipt destination changed")
    readback = await read_receipt(runner, source, str(receipt_id), RELAY_CONFIRM_WAIT)
    if readback is None:
        await require_consumer(runner, source)  # a stopped drainer never answers: fail, never wait
        raise HandoffPending(f"Handoff note {receipt_id} is not confirmed at {target}: no receipt yet")
    if readback.get("id") != receipt_id or readback.get("target") != target:
        raise RuntimeError(f"Handoff receipt {receipt_id} is not confirmed at {target}: receipt identity mismatch")
    status = readback.get("status")
    # pending: the gateway delivers at the target's next turn. unconfirmed: injected but not
    # read back, so it is never resent and stays for a later pass to reconcile.
    if status in {"pending", "unconfirmed"}:
        await require_consumer(runner, source)
        raise HandoffPending(f"Handoff receipt {receipt_id} is not confirmed at {target}: {status}")
    if status == "refused" and readback.get("reason") == "expired":
        # The note waited past the plugin's age limit (the gateway was down or busy) and
        # was never delivered. Clear that refusal and the saved id, so the next pass
        # queues the same note again with a fresh age.
        handoff.pop("receipt_id", None)
        handoff.pop("address", None)
        await save(runner, source, state)
        await asyncio.to_thread(_clear_expired, mailbox_root(runner, source), str(receipt_id))
        raise HandoffPending(f"Handoff receipt {receipt_id} expired before delivery at {target}; it is queued again")
    if status != "delivered":
        reason = readback.get("reason") or readback.get("error") or ""
        raise RuntimeError(f"Handoff receipt {receipt_id} is not confirmed at {target}: {status} {reason}".rstrip())
    if (readback.get("resolved_session") != dest["session_id"]
            or readback.get("session_key") != dest["session_key"]):
        raise RuntimeError(f"Handoff receipt {receipt_id} is not confirmed at {target}: session mismatch")
    return {"receipt_id": receipt_id, "address": target, "destination": dest}


def _handoff_definition(record):
    """The authored definition without gate attempt counters, which every failing gate turn advances.
    Comparison only: definition_digest keeps its fields so in-flight handoff digests still match."""
    definition = authored_definition(record)
    if isinstance(definition.get("gates"), list):
        definition["gates"] = [{key: value for key, value in gate.items() if key != "attempts"}
                               if isinstance(gate, dict) else gate for gate in definition["gates"]]
    return definition


def _session_reference(source, sid):
    # Session IDs can share a prefix. Only rewrite the exact runtime address.
    return re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(address(source, sid)) + r"(?![A-Za-z0-9_-])")


def _contains_address(value, pattern):
    # JSON escaping changes word boundaries, for example after a newline in a prompt.
    if isinstance(value, str):
        return pattern.search(value) is not None
    if isinstance(value, dict):
        return any(_contains_address(k, pattern) or _contains_address(v, pattern) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_address(item, pattern) for item in value)
    return False


def _cron_routes(source, old_sid, dest, record):
    """Project the intended edits from the snapshot, so a retry can recognize a completed move."""
    updates = {}
    origin = record.get("origin") or {}
    if (origin.get("platform") == "telegram" and str(origin.get("chat_id")) == str(source.chat_id)
            and str(origin.get("thread_id")) == str(source.thread_id)):
        updates["origin"] = {**origin, "thread_id": str(dest["thread_id"])}
    old = f"telegram:{source.chat_id}:{source.thread_id}"
    new = f"telegram:{source.chat_id}:{dest['thread_id']}"
    for field in ("deliver", "failure_deliver"):
        value = record.get(field)
        if value == old:
            updates[field] = new
        elif isinstance(value, list) and old in value:
            updates[field] = [new if part == old else part for part in value]
    if str(record.get("attach_to_session") or "") == old_sid:
        updates["attach_to_session"] = dest["session_id"]
    pattern = _session_reference(source, old_sid)
    prompt = record.get("prompt")
    if isinstance(prompt, str) and pattern.search(prompt):
        updates["prompt"] = pattern.sub(address(source, dest["session_id"]), prompt)
    if _contains_address(authored_definition({**record, **updates}), pattern):
        raise RuntimeError(f"Cron {record['id']} has an unsupported embedded destination")
    return updates


def _transfer_cron(source, old_sid, dest, record):
    from cron.jobs import _jobs_lock, get_job, update_job

    job_id = record["id"]
    # Hold the same re-entrant scheduler lock for comparison, update and readback.
    with _jobs_lock():
        current = get_job(job_id)
        if current is None or current.get("state") == "completed":
            return
        updates = _cron_routes(source, old_sid, dest, record)
        if not updates:
            raise RuntimeError(f"Cron {job_id} has no supported movable destination")
        if all(current.get(key) == value for key, value in updates.items()):
            return
        if _handoff_definition(current) != _handoff_definition(record):
            raise RuntimeError(f"Cron {job_id} changed before transfer")
        if current.get("state") == "error" and current.get("enabled", True) and not current.get("next_run_at"):
            # update_job repairs a missing slot. Leave that decision to the scheduler.
            raise RuntimeError(f"Cron {job_id} needs schedule recovery before transfer")
        update_job(job_id, updates)
        readback = get_job(job_id)
        if readback is None or any(readback.get(key) != value for key, value in updates.items()):
            raise RuntimeError(f"Cron {job_id} transfer did not read back")


async def transfer(runner, source, state, item, dest):
    """Change the actual owner. Refuse conflicts rather than overwrite obligations."""
    from terminal_backends.process_registry import process_registry
    old_sid, new_sid = state["session_id"], dest["session_id"]
    kind = item["kind"]
    if kind == "cron":
        await asyncio.to_thread(_transfer_cron, source, old_sid, dest, item["record"])
    elif kind == "delegation":
        from agent.subagents.background import transfer_retirement_owner
        await asyncio.to_thread(transfer_retirement_owner, item["record"]["delegation_id"],
                               state["session_key"], old_sid, dest["session_key"], new_sid)
    elif kind == "process":
        record = item["record"]
        # Destination binding identifies its stable gateway key.
        entries = await asyncio.to_thread(runner.session_store.list_sessions)
        target_entry = next((entry for entry in entries if entry.session_id == new_sid
                             and entry.session_key == dest["session_key"]), None)
        if target_entry is None:
            raise RuntimeError("Process destination has no live routing entry")
        current = await asyncio.to_thread(process_registry.get, record["session_id"])
        if current and current.session_key == target_entry.session_key and current.owner_task_id == new_sid:
            return
        if current is None or current.exited:
            # It finished after the handoff was recorded: nothing running is left to move.
            return
        moved = await asyncio.to_thread(process_registry.transfer_ownership, record["session_id"],
            from_owner=record["owner_task_id"], to_owner=new_sid, to_task_id="session:" + target_entry.session_key,
            to_session_key=target_entry.session_key, note="Topic retirement",
            to_source=target_entry.origin)
        if moved is None or moved.session_key != target_entry.session_key:
            raise RuntimeError("Process ownership changed before transfer")


async def settle_handoffs(runner, source, state):
    # Inventory cannot prove that an older, interrupted handoff was resolved.
    for item_id, handoff in state["handoffs"].items():
        if handoff.get("moved") and (handoff.get("receipt_id") or handoff.get("accepted_task_id")):
            continue
        if ("unassigned_task" in handoff or handoff.get("accepted_task_id")
                or handoff["item"]["kind"] == "task"):
            raise RuntimeError(f"Unresolved legacy handoff needs reconciliation: {item_id}")
        await settle_handoff(runner, source, state, handoff)


async def settle_handoff(runner, source, state, handoff):
    item, dest = handoff["item"], handoff["destination"]
    handoff.update(await receipt(runner, source, state, item, dest))
    await save(runner, source, state)
    if item["kind"] != "context":
        await _verify_destination(runner, source, dest)
    await transfer(runner, source, state, item, dest)
    handoff["moved"] = True
    await save(runner, source, state)


async def prepare(runner, source, state):
    from gateway.telegram_retire_prepare import queue_preparation
    await settle_handoffs(runner, source, state)
    items = await inventory(runner, source, state)
    if not state.get("reason") or (state.get("target") and not state.get("context")):
        return await queue_preparation(runner, source, state, items)
    owners = state.setdefault("owners", {})
    unresolved, selected = [], []
    if state.get("target"):
        try:
            dest = await destination(runner, source, state["target"])
        except ValueError as exc:
            return await queue_preparation(runner, source, state, items,
                busy=f"Merge destination {state['target']} is unavailable: {exc}")
        state["merge_destination"] = dest
        context = {"id": "context:" + dest["session_id"], "kind": "context",
                   "title": "Topic context", "record": {
                       "source_session": state["session_id"], "source_thread": str(source.thread_id),
                       "reason": state["reason"],
                       "summary": state["context"],
                       "history": "Prior decisions, evidence and limits remain searchable in source_session."}}
        if context["id"] not in state["handoffs"]:
            selected.append((context, dest))
    for item in items:
        if item["id"] in state["handoffs"]:
            raise RuntimeError(f"Previously handed-off work still targets this topic: {item['id']}")
        selector = owners.get(item["id"]) or state.get("target")
        if not selector:
            # An exact-title hit is a candidate, not proof of subject ownership.
            # The normal session turn verifies the context and records a choice.
            unresolved.append(item)
            continue
        try:
            dest = await destination(runner, source, selector)
        except ValueError as exc:
            unresolved.append({**item, "blocked_owner": selector, "blocked_reason": str(exc)})
            continue
        selected.append((item, dest))
    for item, dest in selected:
        # The mailbox reference must point to a saved snapshot before delivery.
        handoff = {"item": item, "destination": dest, "moved": False}
        state["handoffs"][item["id"]] = handoff
        await save(runner, source, state)
        await settle_handoff(runner, source, state, handoff)
    if unresolved:
        return await queue_preparation(runner, source, state, unresolved)
    # Repeating discovery catches work created by a final tool call and stale
    # destinations. Nothing can be deleted on an incomplete/failed inventory.
    remaining = await inventory(runner, source, state)
    if remaining:
        raise RuntimeError("Open work still points at this topic after handoff")
    return True
