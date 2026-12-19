"""Discover topic-owned work before retirement and move supported durable owners.

Unknown inventories and transfers fail closed. A relay is not a transfer of a
scheduler callback or process owner, and must never be treated as one.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import asdict, replace
from hermes_platform.resolver import locate_command

from gateway.telegram_retire import save, topic_store
from gateway.telegram_retire_context import authored_definition, context_identity, task_context


logger = logging.getLogger(__name__)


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
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _publish(root, request):
    """Queue the note once: never over a queued, claimed or settled copy of the same id."""
    import os
    from datetime import datetime, timezone
    rid = request["id"]
    inbox = root / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    if ((inbox / f"{rid}.json").exists() or (root / "claimed" / f"{rid}.json").exists()
            or (root / "receipts" / f"{rid}.json").exists()):
        return
    record = {**request, "created_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
    tmp = inbox / f".{rid}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    try:
        os.link(tmp, inbox / f"{rid}.json")  # exclusive: a concurrent copy wins, this one is dropped
    except FileExistsError:
        pass
    finally:
        tmp.unlink(missing_ok=True)


async def publish_note(runner, source, request):
    await asyncio.to_thread(_publish, mailbox_root(runner, source), request)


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


class WorkInProgress(RuntimeError):
    """Execution tokens must settle normally, not be transferred or discarded."""


class UnreportableAssignment(RuntimeError):
    """A task whose original reporting route cannot be reassigned by retirement."""


async def _fyi_task_resolved(runner, source, task_id, origin_address, original_assignment_id):
    task = await cli(runner, source, "tasks", "--json", "show", task_id)
    status = task.get("status") if isinstance(task, dict) and task.get("id") == task_id else None
    if status in ("completed", "cancelled"):
        return True
    if status not in ("todo", "needs_review", "in_progress", "waiting", "blocked"):
        raise RuntimeError(f"Task {task_id} has no exact lifecycle readback")

    # The CLI returns assignments in ledger order. An earlier acceptance does
    # not settle a newer offer, even though the offer changes the inbox route.
    rows = await cli(runner, source, "tasks", "--json", "assignments", task_id)
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip()
            or not isinstance(row.get("assigned_to"), str) or not row["assigned_to"].strip()
            or (row.get("accepted_at") is not None and not isinstance(row["accepted_at"], str))
            for row in rows):
        raise RuntimeError(f"Task {task_id} has no readable assignment history")
    assignment_ids = {row["id"] for row in rows}
    if len(assignment_ids) != len(rows) or (original_assignment_id and original_assignment_id not in assignment_ids):
        raise RuntimeError(f"Task {task_id} has incomplete assignment history")
    return bool(rows and rows[-1]["assigned_to"] != origin_address and (rows[-1].get("accepted_at") or "").strip())


async def inventory(runner, source, state) -> list[dict]:
    from cron.jobs import list_jobs, is_terminal_job
    from agent.subagents.background import retirement_inventory
    from terminal_backends.process_registry import process_registry

    sid, key = state["session_id"], state["session_key"]
    items = []
    origin_address = address(source, sid)
    for job in await asyncio.to_thread(list_jobs, include_disabled=True):
        if is_terminal_job(job) and job.get("state") != "missed":
            continue  # Missed holds still need an owner decision/transfer.
        origin = job.get("origin") or {}
        direct = f"telegram:{source.chat_id}:{source.thread_id}"
        points_here = (str(origin.get("platform")) == "telegram"
                       and str(origin.get("chat_id")) == str(source.chat_id)
                       and str(origin.get("thread_id")) == str(source.thread_id))
        attached = str(job.get("attach_to_session") or "") == sid
        delivery = any(direct in (job.get(field) if isinstance(job.get(field), list) else [job.get(field)])
                       for field in ("deliver", "failure_deliver"))
        embedded = origin_address in json.dumps(authored_definition(job))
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
    if locate_command("tasks").command:
        claims = await cli(runner, source, "tasks", "--json", "claims", "--session", origin_address)
        if not isinstance(claims, list):
            raise RuntimeError("Task claim inventory returned an incomplete response")
        if claims:
            raise WorkInProgress("Active task execution must settle before its topic retires. No claim token was reassigned.")
        tasks = await cli(runner, source, "tasks", "--json", "inbox", "--session", origin_address)
        if not isinstance(tasks, list):
            raise RuntimeError("Task inventory returned an incomplete response")
        for task in tasks:
            items.append({"id": "task:" + str(task["id"]), "kind": "task", "title": task["title"], "record": task})
    elif any("unassigned_task" in handoff for handoff in state.get("handoffs", {}).values()):
        raise RuntimeError("tasks is unavailable; saved task FYIs cannot be reconciled")
    # Saved FYIs are still obligations after a task leaves the inbox, including
    # during passive absence recovery. Only exact ledger evidence clears them.
    live_ids = {item["id"] for item in items}
    for item_id, handoff in state.get("handoffs", {}).items():
        if "unassigned_task" not in handoff:
            continue
        task_id, item = handoff["unassigned_task"], handoff["item"]
        if (not isinstance(task_id, str) or not task_id or item["kind"] != "task"
                or item_id != item["id"] or item_id != "task:" + task_id or str(item["record"]["id"]) != task_id):
            raise RuntimeError("Saved task FYI has no exact task identity")
        resolved = await _fyi_task_resolved(runner, source, task_id, origin_address, item["record"].get("assignment_id"))
        if not resolved and item_id not in live_ids:
            items.append(item)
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


def task_actor_args(actor):
    """Use the ledger's original native attribution, not the retiring session."""
    if actor.startswith("hermes:"):
        agent, separator, session = actor.partition("/")
    else:
        agent, separator, session = actor.partition(":")
    if not separator or not session:
        raise RuntimeError("Task assignment has no native reporting identity")
    return ("--agent-id", agent, "--session-id", session)


async def assign_task(runner, source, state, task_id, target, record=None):
    origin = address(source, state["session_id"])
    actor = record.get("assigned_by") if record else target
    report_to = record.get("report_to") if record else target
    # Preserve external result routes. If the result was explicitly addressed
    # to the retiring topic, its successor owns it under a new reportable offer.
    if report_to == origin and actor:
        actor = target
    elif not actor or actor != report_to:
        raise UnreportableAssignment(
            f"Task {task_id} needs an accepted assignment that preserves its external result recipient "
            "before the topic can retire (no reportable original assignment).")
    expected = {"assigned_to": target, "assigned_by": actor, "report_to": actor}

    async def latest():
        rows = await cli(runner, source, "tasks", "--json", "assignments", task_id)
        if not isinstance(rows, list) or (record and not rows):
            raise RuntimeError(f"Task {task_id} has no readable assignment history")
        return rows[-1] if rows else {}

    current = await latest()
    if all(current.get(key) == value for key, value in expected.items()):
        return
    if current and (not record or not record.get("assignment_id")
            or current.get("id") != record["assignment_id"]
            or current.get("assigned_to") != origin
            or current.get("assigned_by") != record["assigned_by"]
            or current.get("report_to") != record["report_to"]):
        raise RuntimeError(f"Task {task_id} assignment changed before transfer")
    # The ledger allows only 1 pending offer. Acceptance is not execution and
    # releases that offer without claiming or settling the original task.
    if current and not current.get("accepted_at"):
        await cli(runner, source, "tasks", "--json", "accept", task_id)
    await cli(runner, source, "tasks", "--json", *task_actor_args(actor), "assign", task_id,
              "--to", target, "--report-to", actor)
    assigned = await latest()
    if not all(assigned.get(key) == value for key, value in expected.items()):
        raise RuntimeError(f"Task {task_id} reporting assignment was not read back")


def same_handoff_context(saved, expected, kind):
    """Compare the same authored identity for legacy briefs and compact manifests."""
    if saved == expected:
        return True
    if kind != "cron":
        return False
    try:
        prefix, wanted = expected.split("\n", 1)
        saved_prefix, actual = saved.split("\n", 1)
        actual, wanted = json.loads(actual), json.loads(wanted)
        if actual.get("definition_ref") and wanted.get("definition_ref"):
            return saved_prefix == prefix and actual == wanted
        return saved_prefix == prefix and context_identity(actual) == context_identity(wanted)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def original_handoff_context(context):
    """Separate the original structured brief from destination-appended notes."""
    try:
        prefix, payload = context.split("\n", 1)
        _, end = json.JSONDecoder().raw_decode(payload)
        return prefix + "\n" + payload[:end]
    except (AttributeError, TypeError, ValueError):
        return None


async def accepted_handoff_task(runner, source, saved, context, kind, target):
    """Read ownership and preserved content without ever editing destination work."""
    task_id = saved["id"]
    rows = await cli(runner, source, "tasks", "--json", "assignments", task_id)
    if not isinstance(rows, list):
        raise RuntimeError(f"Task {task_id} has no readable assignment history")
    assignment = rows[-1] if rows else {}
    if assignment and any(assignment.get(key) != target for key in ("assigned_to", "assigned_by", "report_to")):
        raise RuntimeError(f"Task {task_id} handoff assignment changed")
    original = original_handoff_context(saved.get("context"))
    current_preserved = same_handoff_context(original, context, kind)
    preserved = current_preserved
    appended = preserved and original != saved.get("context")
    accepted = bool(assignment.get("accepted_at")) or saved.get("status") in {
        "in_progress", "waiting", "blocked", "needs_review", "done", "cancelled"}
    if not preserved or (assignment and not (accepted or appended)):
        history = await cli(runner, source, "tasks", "--json", "log", task_id)
        events = history.get("events") if isinstance(history, dict) else None
        if not isinstance(events, list):
            raise RuntimeError(f"Task {task_id} has no readable history")
        for event in events:
            if event.get("task_id") != task_id:
                continue
            data = event.get("event_data") or {}
            preserved |= same_handoff_context(original_handoff_context(data.get("context")), context, kind)
            accepted |= event.get("actor") == target and event.get("event_type") == "updated"
    if not preserved or (not current_preserved and not accepted):
        raise RuntimeError(f"Task {task_id} handoff context was not read back")
    # Acceptance must belong to this exact destination assignment. A matching
    # creator alone is not proof that the destination owns the delivered task.
    if (accepted or appended) and not assignment:
        raise RuntimeError(f"Task {task_id} has no destination assignment")
    return bool(accepted or appended)


async def receipt(runner, source, state, item, dest):
    """Preserve work as tasks, or context alone as a non-actionable merge settlement."""
    handoff = state.get("handoffs", {}).get(item["id"], {})
    if handoff.get("receipt_id"):
        return await confirm_receipt(runner, source, handoff, dest)
    target = address(source, dest["session_id"])
    if item["kind"] == "context":
        body = ("📨 Topic merged\nThe retired topic's lasting subject now lives here. "
                "This context transfer requests no new work or reply.\n---\n"
                + json.dumps(item["record"], ensure_ascii=False))
        return await send_receipt(runner, source, state, item, dest, body, {"fyi": True})
    if item["kind"] == "task":
        task_id = str(item["record"]["id"])
    else:
        # tasks handoff reports to its sender, and the mailbox refuses a self-send.
        # Create/assign under the destination, then send the note from the source.
        owner_source = replace(source, thread_id=str(dest["thread_id"]))
        owner_key = runner._session_key_for_source(owner_source)
        if (owner_key != dest["session_key"]
                or await asyncio.to_thread(runner.session_store.peek_session_id, owner_key) != dest["session_id"]):
            raise RuntimeError("Handoff destination binding changed")
        title = f"Retired topic: {item['kind']}"
        context = task_context(source, state, item)
        key = handoff_key(state, item)
        # Resolve an existing key before add, so only a proven dedupe hit may
        # have destination edits. A fresh create still requires full content.
        # The query language reads "word:" as a field filter even inside quotes, so search the
        # colon-free words and match the key here. ``--all`` returns every page.
        matches = await cli(runner, owner_source, "tasks", "--json", "query",
                            f'"Retired topic" {item["kind"]}', "--all")
        if isinstance(matches, dict) and not matches.get("has_more") and not matches.get("truncated"):
            matches = matches.get("items")
        if not isinstance(matches, list):
            raise RuntimeError("Handoff task lookup returned an incomplete response")
        matches = [task for task in matches if task.get("dedupe_key") == key]
        if len(matches) > 1:
            raise RuntimeError("Handoff task key is ambiguous")
        prior = matches[0] if matches else None
        if prior is None and (handoff.get("receipt_id") or handoff.get("accepted_task_id")):
            raise RuntimeError("Delivered handoff task was not found by its key")
        created = prior if prior is not None else await cli(
            runner, owner_source, "tasks", "--json", "add", title,
            "--context", context, "--dedupe-key", key)
        task_id = str(created.get("id") or "")
        if not task_id or (handoff.get("accepted_task_id") and handoff["accepted_task_id"] != task_id):
            raise RuntimeError(f"Task {task_id} handoff context was not read back")
        saved = await cli(runner, source, "tasks", "--json", "show", task_id)
        profile = source.profile or "default"
        creator = f"agent_id=hermes:{profile};session_id={profile}/{dest['session_id']}"
        if (not task_id or saved.get("id") != task_id or saved.get("title") != title
                or saved.get("dedupe_key") != key or saved.get("source") != creator):
            raise RuntimeError(f"Task {task_id} handoff context was not read back")
        if prior is None and saved.get("context") != context and original_handoff_context(saved.get("context")) != context:
            raise RuntimeError(f"Task {task_id} handoff context was not read back")
        if prior is not None or saved.get("context") != context or saved.get("status", "todo") != "todo":
            if await accepted_handoff_task(runner, source, saved, context, item["kind"], target):
                return {"accepted_task_id": task_id, "address": target, "destination": dest}
    if handoff.get("receipt_id"):
        return await confirm_receipt(runner, source, handoff, dest)
    try:
        await assign_task(runner, source, state, task_id, target,
                          item["record"] if item["kind"] == "task" else None)
    except UnreportableAssignment:
        # The ledger cannot re-point this task's reporting route. Send context once, but
        # leave the obligation in the source inventory until the task ledger clears it.
        body = (f"📦 Topic handoff (unassigned)\nTask {task_id} was open in the retiring topic but its "
                "reporting assignment cannot be transferred. It stays in the task ledger; take ownership "
                "of it from there. This note requests no reply.")
        handoff["unassigned_task"] = task_id
        return await send_receipt(runner, source, state, item, dest, body, {"fyi": True})
    # The full resumption context is already in the canonical ledger.
    body = f"📦 Topic handoff\nContinue task {task_id} from the retiring topic. Read its current ledger context before acting."
    return await send_receipt(runner, source, state, item, dest, body, {"task_id": task_id})


async def send_receipt(runner, source, state, item, dest, body, intent):
    """Use the same idempotency and exact-transcript receipt gate for either intent."""
    target = address(source, dest["session_id"])
    receipt_id = note_id(handoff_key(state, item), body)
    await publish_note(runner, source, {"id": receipt_id, "target": target,
                                        "sender": address(source, state["session_id"]), "text": body, **intent})
    # Persist before the bounded wait, including when the read fails or the turn is
    # interrupted. Recovery must read this receipt, not send the handoff again.
    handoff = state.setdefault("handoffs", {}).setdefault(item["id"], {"item": item, "moved": False})
    handoff.update(receipt_id=receipt_id, address=target, destination=dest)
    await save(runner, source, state)
    return await confirm_receipt(runner, source, handoff, dest)


async def confirm_receipt(runner, source, handoff, dest):
    target = address(source, dest["session_id"])
    receipt_id = handoff["receipt_id"]
    if handoff.get("address") != target:
        raise RuntimeError("Handoff receipt destination changed")
    readback = await read_receipt(runner, source, str(receipt_id), RELAY_CONFIRM_WAIT)
    if readback is None:
        raise HandoffPending(f"Handoff note {receipt_id} is not confirmed at {target}: no receipt yet")
    if readback.get("id") != receipt_id or readback.get("target") != target:
        raise RuntimeError(f"Handoff receipt {receipt_id} is not confirmed at {target}: receipt identity mismatch")
    status = readback.get("status")
    # pending: the gateway delivers at the target's next turn. unconfirmed: injected but not
    # read back, so it is never resent and stays for a later pass to reconcile.
    if status in {"pending", "unconfirmed"}:
        raise HandoffPending(f"Handoff receipt {receipt_id} is not confirmed at {target}: {status}")
    if status != "delivered":
        reason = readback.get("reason") or readback.get("error") or ""
        raise RuntimeError(f"Handoff receipt {receipt_id} is not confirmed at {target}: {status} {reason}".rstrip())
    return {"receipt_id": receipt_id, "address": target, "destination": dest}


def _handoff_definition(record):
    """The authored definition without gate attempt counters, which every failing gate turn advances.
    Comparison only: definition_digest keeps its fields so in-flight handoff digests still match."""
    definition = authored_definition(record)
    if isinstance(definition.get("gates"), list):
        definition["gates"] = [{key: value for key, value in gate.items() if key != "attempts"}
                               if isinstance(gate, dict) else gate for gate in definition["gates"]]
    return definition


async def transfer(runner, source, state, item, dest):
    """Change the actual owner. Refuse conflicts rather than overwrite obligations."""
    from cron.jobs import get_job, update_job
    from terminal_backends.process_registry import process_registry
    old_sid, new_sid = state["session_id"], dest["session_id"]
    kind = item["kind"]
    if kind == "cron":
        job_id = item["record"]["id"]
        current = await asyncio.to_thread(get_job, job_id)
        if current is None:
            # Deleted after the handoff was recorded: there is no job left to move.
            return
        before = json.dumps(current)
        old_address, new_address = address(source, old_sid), address(source, new_sid)
        old_delivery = f"telegram:{source.chat_id}:{source.thread_id}"
        new_delivery = f"telegram:{source.chat_id}:{dest['thread_id']}"
        updates = {}
        origin = current.get("origin") or {}
        if str(origin.get("chat_id")) == str(source.chat_id) and str(origin.get("thread_id")) == str(source.thread_id):
            updates["origin"] = {**origin, "thread_id": str(dest["thread_id"])}
        for field in ("deliver", "failure_deliver", "prompt"):
            if isinstance(current.get(field), str):
                if field == "prompt":
                    updates[field] = current[field].replace(old_address, new_address)
                else:
                    updates[field] = new_delivery if current[field] == old_delivery else current[field]
            elif isinstance(current.get(field), list):
                updates[field] = [new_delivery if value == old_delivery else value for value in current[field]]
        if str(current.get("attach_to_session") or "") == old_sid:
            updates["attach_to_session"] = new_sid
        await asyncio.to_thread(update_job, job_id, updates)
        readback = await asyncio.to_thread(get_job, job_id)
        if readback is None or any(readback.get(field) != value for field, value in updates.items()):
            raise RuntimeError(f"Cron {job_id} transfer did not read back")
        if before == json.dumps(readback) and (old_address in before or old_delivery in before):
            raise RuntimeError(f"Cron {job_id} has no supported movable destination")
    elif kind == "delegation":
        from agent.subagents.background import transfer_retirement_owner
        await asyncio.to_thread(transfer_retirement_owner, item["record"]["delegation_id"],
                               state["session_key"], old_sid, dest["session_key"], new_sid)
    elif kind == "process":
        record = item["record"]
        # Destination binding identifies its stable gateway key.
        entries = await asyncio.to_thread(runner.session_store.list_sessions)
        target_entry = next((entry for entry in entries if entry.session_id == new_sid), None)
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


async def recover_context_receipt(runner, source, state):
    """Older failures saved the receipt in error text before saving the map."""
    match = re.fullmatch(
        r"Handoff receipt ([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}) "
        r"is not confirmed at (\S+?)(?:: .*)?", state.get("error") or "")
    if not match:
        return
    receipt_id, target = match.groups()
    handoffs = state["handoffs"].values()
    if any(handoff.get("receipt_id") == receipt_id for handoff in handoffs):
        return
    candidates = [handoff for handoff in handoffs
                  if handoff.get("item", {}).get("kind") == "context"
                  and not handoff.get("receipt_id") and not handoff.get("moved")
                  and address(source, handoff["destination"]["session_id"]) == target]
    if len(candidates) != 1:
        raise RuntimeError(f"Handoff receipt {receipt_id} has no unambiguous saved context destination")
    # This records an existing receipt identity, not a delivery claim. The normal
    # exact-target status read below must still confirm delivered/replied.
    candidates[0].update(receipt_id=receipt_id, address=target)
    await save(runner, source, state)


async def settle_handoffs(runner, source, state):
    await recover_context_receipt(runner, source, state)
    # Reconcile receipts independently of source inventory. A crash after moving
    # an item must not forget a still-unconfirmed handoff just because it moved.
    for item_id, handoff in state["handoffs"].items():
        if handoff.get("fyi_confirmed") or (
                (handoff.get("receipt_id") or handoff.get("accepted_task_id")) and handoff.get("moved")):
            continue
        await settle_handoff(runner, source, state, handoff)


async def settle_handoff(runner, source, state, handoff):
    item, dest = handoff["item"], handoff["destination"]
    handoff.update(await receipt(runner, source, state, item, dest))
    if handoff.get("unassigned_task"):
        handoff["fyi_confirmed"] = True
        await save(runner, source, state)
        return  # A delivered FYI is not an accepted assignment.
    await save(runner, source, state)
    await transfer(runner, source, state, item, dest)
    handoff["moved"] = True
    await save(runner, source, state)


async def prepare(runner, source, state):
    from gateway.telegram_retire_prepare import queue_preparation
    await settle_handoffs(runner, source, state)
    try:
        items = await inventory(runner, source, state)
    except WorkInProgress as exc:
        return await queue_preparation(runner, source, state, [], busy=str(exc))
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
            if state["handoffs"][item["id"]].get("unassigned_task"):
                raise RuntimeError(f"Task {item['record']['id']} still needs an accepted assignment or a user decision in the task ledger")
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
        # Save the intent before either external side effect. Both receipt and
        # assignment routes have stable keys and readbacks on restart.
        handoff = {"item": item, "destination": dest, "moved": False}
        state["handoffs"][item["id"]] = handoff
        await save(runner, source, state)
        await settle_handoff(runner, source, state, handoff)
    if unresolved:
        return await queue_preparation(runner, source, state, unresolved)
    # Repeating discovery catches work created by a final tool call and stale
    # destinations. Nothing can be deleted on an incomplete/failed inventory.
    try:
        remaining = await inventory(runner, source, state)
    except WorkInProgress as exc:
        return await queue_preparation(runner, source, state, [], busy=str(exc))
    if remaining:
        raise RuntimeError("Open work still points at this topic after handoff")
    return True
