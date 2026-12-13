"""Durable owner notices for scheduler failures that normal/local lanes must not hide."""


def queue_owner_failure(job: dict, receipt: str, content: str, *, output_file=None) -> None:
    """Queue once per caller-supplied occurrence identity via the cron failure route.

    The outbox keeps attempted-send tombstones, including after restart. A caller must
    commit this receipt BEFORE consuming its occurrence from jobs.json. Transport
    delivery is at-most-once (not a claim of exactly-once remote acknowledgement).
    Honor an explicit remote failure lane. Local-only jobs record a ``detected``
    incident (``hermes cron incidents``) for an incident router to screen instead of
    notifying their origin directly.
    """
    from cron import delivery_queue
    from cron.scheduler import _upsert_incident_for_failure
    from cron.scheduler_delivery import _delivery_lane_value, _normalize_deliver_value

    explicit_failure_lane = job.get("failure_deliver")
    explicit = bool(str(explicit_failure_lane or "").strip())
    lane = _normalize_deliver_value(_delivery_lane_value(job, for_failure=True)).strip().lower()
    if lane == "local" or (not explicit and job.get("output_local_only")):
        # Storage errors must reach the occurrence owner. Don't consume a missed window
        # on the assumption that a best-effort incident write succeeded.
        from cron.incidents import upsert_incident
        upsert_incident(job["id"], content, job_name=job.get("name"), output_file=output_file,
                        failure_type="script" if job.get("_script_failed") else None)
        return
    notice = dict(job)
    for key in ("output_local_only", "failure_deliver"):
        notice.pop(key, None)
    notice["execution_id"] = receipt
    notice["deliver"] = explicit_failure_lane if explicit else "origin"
    _withheld, incident_id = _upsert_incident_for_failure(
        job, content, output_file=output_file)
    if incident_id:
        notice["_failure_incident_id"] = incident_id
    # Do not use incident cooldown to suppress a different missed occurrence.
    delivery_queue.enqueue(receipt, notice, content, for_failure=True, terminal_gate=False)


def queue_delivery_failure(job: dict, execution_id: str, error: str, *, status: str = "failed") -> None:
    """Tell the owner a result's send failed for good, once per execution.

    The run succeeded and its output exists, but the queue marked the send ``failed`` or
    ``unknown``, which only ``hermes cron list`` showed. The notice names the job's output directory. ``error`` is the queue's stored,
    redacted error. Failure notices are never alerted about again (a failing failure lane would
    otherwise loop), and the receipt makes a retried call a no-op.
    """
    name = job.get("name") or job.get("id")
    outcome = "may not have been delivered" if status == "unknown" else "was not delivered"
    try:
        from cron.jobs import _job_output_dir
        where = f"Saved run output, when the run kept one, is in {_job_output_dir(job['id'])}."
    except ValueError:  # an id that cannot name an output directory
        where = "`hermes cron list` shows the delivery status."
    queue_owner_failure(
        job, f"delivery-failed:{execution_id}",
        f"The result of {name} ({job.get('id')}) ran but {outcome}: {error}. {where}")
