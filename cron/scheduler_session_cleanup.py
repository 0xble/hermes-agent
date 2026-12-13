"""Owner-handle cleanup for cron fires, including gates that never construct an agent."""
import logging

logger = logging.getLogger(__name__)


def owner_store(owner):
    """A detached execution borrows the assignment-bound client, never the owner's SQLite handle."""
    return getattr(owner, "persistence", None) or getattr(owner, "db", None)


def cleanup_repositories(store):
    """Use the same bounded cleanup for owner repositories and a detached worker's RPCs."""
    from types import SimpleNamespace

    from agent.runtime_session_store import RuntimeSessionStore
    from persistence.conversation.sessions import SessionLifecycleStatus

    if not isinstance(store, RuntimeSessionStore):
        return getattr(store, "sessions", None), getattr(store, "lineage", None)

    def statuses(ids):
        return {sid: SessionLifecycleStatus(value) for sid, value in store.session_lifecycle_statuses(ids).items()}

    # Only the owner can reserve a working directory. A worker cannot change it.
    sessions = SimpleNamespace(set_title=store.set_session_title, next_title_in_lineage=store.get_next_title_in_lineage,
                               lifecycle_statuses=statuses, end=store.end_session)
    return sessions, SimpleNamespace(tip=store.get_compression_tip)


def _end_suppressed_cron_session(db, job: dict, job_id: str, job_name: str, cron_session_id: str) -> None:
    """End the admission's row without acquiring, releasing or closing its lent store.

    End BEFORE cosmetic writes: a timeout disables the shared bounded proxy, so a stalled
    title must not prevent the lifecycle write. At most one abandoned worker uses this handle.
    Receipts and terminal admissions remain available for exact retry and lazy resume.
    """
    from cron.scheduler import (
        _BoundedCronSessionDB, _set_cron_session_title, _hermes_now, safe_strftime,
    )

    if db is None:
        return
    sessions, _ = cleanup_repositories(db)
    bounded = _BoundedCronSessionDB(sessions, job_id)
    try:
        bounded.end(cron_session_id, "cron_suppressed")
        title = " ".join(job_name.split())[:60].strip() or f"cron {job_id}"
        _set_cron_session_title(bounded, cron_session_id,
                               f"{title} · {safe_strftime(_hermes_now(), '%b %d %H:%M')}")
        # No filesystem validation during teardown: this is the admission's configured cwd,
        # not a directory we are about to execute in. A disconnected mount must not block end.
        workdir = (job.get("workdir") or "").strip()
        if workdir and hasattr(sessions, "update_cwd"):
            bounded.update_cwd(cron_session_id, workdir)
    except (Exception, KeyboardInterrupt):
        logger.debug("Job '%s': suppressed session cleanup failed", job_id, exc_info=True)


def finish_cron_run(job, job_name, session_id, owner_execution, scope, session_db,
                    agent, worker_future, defer_agent_teardown):
    """One cleanup decision: a live worker owns teardown, otherwise finalize this fire now."""
    from cron.scheduler import _finalize_cron_session, _run_cron_cleanup_with_timeout, _teardown_cron_agent
    from cron.scheduler_detached_worker import defer_teardown_to_running_worker

    job_id = job["id"]
    workdir = scope.workdir if scope is not None else None
    deferred = defer_teardown_to_running_worker(
        worker_future, session_db, agent, job_id, job_name, session_id, workdir=workdir)
    try:
        if scope is not None:
            scope.exit()
    finally:
        if not deferred:
            if session_db is not None and agent is None:
                # A gate or setup refusal returned before any agent ran: end the admission's row,
                # then release the store this fire acquired up front (bounded: a wedged handle
                # must not hold the fire).
                if owner_execution is not None:
                    _end_suppressed_cron_session(session_db, job, job_id, job_name, session_id)
                _run_cron_cleanup_with_timeout(
                    session_db.close, job_id=job_id,
                    label="unused session store release")
            elif session_db is not None:
                # Finalization is best-effort bookkeeping: it must never replace the run's
                # result or skip the agent teardown below.
                try:
                    _finalize_cron_session(session_db, agent, job_id, job_name, session_id, workdir=workdir)
                except (Exception, KeyboardInterrupt) as e:  # health: allow BLE001 -- carried verbatim from the v0.23.5 merge (upstream code or retained fork code); refactor is follow-up, not part of the sync
                    logger.warning("Job '%s': cron session finalization failed: %s", job_id, e)
            elif owner_execution is not None:
                # The owner's store (a detached child's owner carries its worker store as ``db``).
                _end_suppressed_cron_session(owner_store(owner_execution[0]), job, job_id, job_name, session_id)
            if scope is not None:
                if defer_agent_teardown is None:
                    _teardown_cron_agent(agent, job_id)
                elif agent is not None:
                    defer_agent_teardown.append(agent)
