"""Cowork-inspired bounded automatic re-runs for cron fires that never reached the model.

Contract (cron/unreachable_retry.py): a recurring job whose run fails with a transient
network/DNS error before ANY model call gets its ``next_run_at`` pulled earlier along a
bounded ladder (5/15/30 min); a run that reaches the model resets the ladder, and the
ladder never fires past its last rung.
"""

from datetime import datetime, timedelta, timezone, UTC

import pytest

import cron.scheduler as sched
from cron import unreachable_retry as ur
from cron.scheduler_bookkeeping import finish_completed_run
from cron.scheduler_tick import process_due_job
from cron.jobs import create_job, get_due_jobs, get_job, load_jobs, mark_job_run, save_jobs


@pytest.fixture
def tmp_cron_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def test_unreachable_failure_pulls_next_run_earlier_then_ladder_exhausts(
    tmp_cron_home, monkeypatch,
):
    """Failed-unreachable runs re-fire on the 5/15/30-minute ladder instead of waiting a
    full period, and the ladder stops after its last rung (falls back to the schedule). A
    cron job's ladder instant is off its lattice yet must be due, not re-anchored as a stale
    expression edit."""
    # Interval, not a cron expression: the natural next fire is always a full day out. A
    # fixed clock time ("0 3 * * *") makes the 30-minute rung land past the natural fire
    # in the half hour before it, and plan_retry rightly yields to the schedule (CI red).
    job = create_job("nightly report", "every 24h")
    job_id = job["id"]

    now = datetime.now(UTC)
    for i, delay in enumerate(ur.RETRY_DELAYS_SECONDS):
        assert mark_job_run(job_id, False, "ConnectError: dns", model_unreachable=True)
        j = get_job(job_id)
        nxt = datetime.fromisoformat(j["next_run_at"])
        # Pulled to roughly now + ladder delay, far before the daily occurrence.
        assert timedelta(0) < nxt - now <= timedelta(seconds=delay + 120), (
            f"attempt {i}: expected retry ~{delay}s out, got {nxt - now}")
        assert j[ur.STATE_KEY]["attempt"] == i + 1

    # Ladder exhausted: the next unreachable failure keeps the natural schedule.
    assert mark_job_run(job_id, False, "ConnectError: dns", model_unreachable=True)
    j = get_job(job_id)
    assert j.get(ur.STATE_KEY) is None
    assert datetime.fromisoformat(j["next_run_at"]) - now > timedelta(hours=1)

    pinned = datetime(2026, 9, 18, 12, 1, tzinfo=UTC)
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: pinned)
    monkeypatch.setattr(ur, "_hermes_now", lambda: pinned)
    weekly = create_job("weekly digest", "0 12 * * 5")
    assert mark_job_run(weekly["id"], False, "ConnectError: dns", model_unreachable=True)
    retry_at = datetime.fromisoformat(get_job(weekly["id"])["next_run_at"])
    assert retry_at == pinned + timedelta(seconds=ur.RETRY_DELAYS_SECONDS[0])
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: retry_at + timedelta(seconds=1))
    assert weekly["id"] in {due["id"] for due in get_due_jobs()}

    # A direct jobs.json expression edit while a retry is parked re-anchors without firing.
    assert mark_job_run(weekly["id"], False, "ConnectError: dns", model_unreachable=True)
    retry_at = datetime.fromisoformat(get_job(weekly["id"])["next_run_at"])
    jobs = load_jobs()
    next(j for j in jobs if j["id"] == weekly["id"])["schedule"]["expr"] = "0 9 * * 1"
    save_jobs(jobs)
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: retry_at + timedelta(seconds=1))
    assert weekly["id"] not in {due["id"] for due in get_due_jobs()}


def test_will_retry_mirrors_plan_retry_yield(tmp_cron_home):
    """``will_retry`` answers True only when ``plan_retry`` would park a re-run. Called after
    ``mark_job_run`` — valid, the predictor reads only persisted job state."""
    fast = create_job("fast poll", "every 2m")
    assert mark_job_run(fast["id"], False, "ConnectError: dns", model_unreachable=True)
    j = get_job(fast["id"])
    assert j is not None
    assert j.get(ur.STATE_KEY) is None, "2m cadence beats the 5m rung: plan_retry yields"
    assert ur.will_retry(j) is False, "yielded: no re-run is scheduled, notice must go out"

    slow = create_job("nightly report", "every 24h")
    assert mark_job_run(slow["id"], False, "ConnectError: dns", model_unreachable=True)
    js = get_job(slow["id"])
    assert js is not None
    assert js[ur.STATE_KEY]["attempt"] == 1
    assert ur.will_retry(js) is True, "5m rung beats the 24h cadence: re-run is scheduled"

    mid = create_job("ten minute sync", "every 10m")
    assert mark_job_run(mid["id"], False, "ConnectError: dns", model_unreachable=True)
    jm = get_job(mid["id"])
    assert jm is not None
    # 10m cadence beats the 15m and 30m rungs: the ladder can never climb past attempt 1,
    # so the exhaustion escape is unreachable. At attempt 1 the next (15m) rung loses to the
    # 10m run, so this failure's notice goes out rather than being held for a retry.
    assert jm[ur.STATE_KEY]["attempt"] == 1
    assert ur.will_retry(jm) is False, "10m cadence beats the 15m rung: yielded, notice goes out"

    last = create_job("final run", "every 24h", repeat=1)
    assert ur.will_retry(get_job(last["id"])) is False, "final finite repeat completes the job"


def test_reaching_the_model_resets_ladder_and_oneshots_never_retry(tmp_cron_home):
    """Any run that reached the model clears retry state; one-shots (pre-claimed
    dispatch, at-most-times #38758) never enter the ladder."""
    job = create_job("hourly sync", "every 12h")
    job_id = job["id"]
    assert mark_job_run(job_id, False, "ConnectError: dns", model_unreachable=True)
    assert get_job(job_id)[ur.STATE_KEY]["attempt"] == 1

    # A normal failed run (model reached) resets the ladder and stays on schedule.
    assert mark_job_run(job_id, False, "agent error")
    j = get_job(job_id)
    assert j.get(ur.STATE_KEY) is None
    now = datetime.now(UTC)
    assert datetime.fromisoformat(j["next_run_at"]) - now > timedelta(hours=11)

    # One-shot: flag is ignored, no retry state, no resurrection.
    once = create_job("one shot", _iso(datetime.now(UTC) + timedelta(minutes=1)))
    assert mark_job_run(once["id"], False, "ConnectError: dns", model_unreachable=True)
    remaining = get_job(once["id"])
    assert remaining is None or remaining.get(ur.STATE_KEY) is None


@pytest.mark.parametrize("rung_tail", ["finish", "crash", "worker", "ownership_lost"])
def test_ladder_reruns_do_not_spend_extra_repeat_budget(tmp_cron_home, monkeypatch, rung_tail):
    """A ladder re-run repeats an occurrence that already counted toward ``repeat``, so it must
    not count again. Otherwise an outage that outlasts the ladder retires a finite job with zero
    model calls, where the same outage with the ladder off costs it one run (#109990 fixed only
    the final-run notice). Drives the tick's claim hand-off and bookkeeping tail: the claimed
    snapshot's ``next_run_at`` has already moved to the natural slot when the run is recorded."""
    clock = [datetime.now(UTC)]
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: clock[0])
    monkeypatch.setattr(ur, "_hermes_now", lambda: clock[0])
    monkeypatch.setattr(sched, "finish_execution", lambda *_a, **_kw: None)
    runs = []
    monkeypatch.setattr(sched, "run_one_job", lambda job, **_kw: runs.append(job) or True)
    # "crash": a rung whose run raises leaves through the crash tail, which must not count it either.
    monkeypatch.setattr(sched, "run_job", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(sched, "mark_execution_running", lambda *_a, **_kw: {})
    monkeypatch.setattr(sched, "_deliver_crash_failure", lambda *_a, **_kw: (None, "suppressed"))
    job_id = create_job("digest", "every 24h", repeat=2)["id"]

    held = []
    # Every fire (the occurrence and each rung) carries its own execution id, as in production:
    # completions are deduplicated per execution, so a reused id would make later rungs no-ops.
    for rung in range(1 + len(ur.RETRY_DELAYS_SECONDS)):  # the occurrence, then every rung
        execution_id = f"exec-{rung}"
        clock[0] = datetime.fromisoformat(get_job(job_id)["next_run_at"]) + timedelta(seconds=1)
        due = next(d for d in get_due_jobs() if d["id"] == job_id)
        assert process_due_job(dict(due, execution_id=execution_id), None, None, False)
        run = runs[-1]
        if rung_tail == "crash" and held:
            assert sched._run_one_job_body(run) is False
            assert get_job(job_id)["repeat"]["completed"] == 1, "a crashed rung must not count"
            return
        if rung_tail == "worker" and held:
            # A rung whose restart-safe worker died is recovered as an unknown outcome.
            monkeypatch.setattr(
                sched, "get_execution", lambda *_a, **_kw: {"status": "unknown", "error": "worker died"})
            from cron.scheduler_worker_failure import record_unknown_worker_outcome
            assert record_unknown_worker_outcome(run)
            assert get_job(job_id)["repeat"]["completed"] == 1, "a dead-worker rung must not count"
            return
        if rung_tail == "ownership_lost" and held:
            # A rung cancelled at the transport (dashboard drain) is recorded as interrupted.
            import threading
            cancelled = threading.Event()
            cancelled.set()
            monkeypatch.setattr(sched, "run_job", lambda *_a, **_kw: (True, "out", "done", None))
            assert sched._run_one_job_body(run, transport_cancel=cancelled) is True
            j = get_job(job_id)
            assert j["last_error"] == sched._OWNERSHIP_LOST_INTERRUPTED
            assert j["repeat"]["completed"] == 1, "an interrupted rung must not count"
            return
        run["_model_unreachable"] = True
        held.append(ur.will_retry(run))
        assert finish_completed_run(
            sched._RunDelivery(job=run, success=False, error="ConnectError: dns"),
            run["fire_claim"]["by"], execution_id)
        assert get_job(job_id)["repeat"]["completed"] == 1, "only the occurrence itself counts"

    j = get_job(job_id)
    assert j["state"] == "scheduled" and j.get(ur.STATE_KEY) is None
    assert datetime.fromisoformat(j["next_run_at"]) - clock[0] > timedelta(hours=23)
    # A rung on the last slot no longer completes the job, so its notice is held as well.
    assert held == [True, True, True, False]
    # But a rung whose limit was edited down to the count does retire the job: send its notice.
    assert not ur.will_retry(dict(runs[1], repeat={"times": 1, "completed": 1}))


@pytest.mark.parametrize(("message", "result", "flagged"), [
    # The model route answered 503 before any tool ran: re-run on the ladder.
    ("HTTP 503: Our servers are currently overloaded. Please try again later.", {}, True),
    ("HTTP 503: auth_unavailable: no auth available (providers=codex; last upstream error: "
     "server_is_overloaded: Our servers are currently overloaded.)", {}, True),
    # A tool already ran in this turn: a re-run could repeat its side effect.
    ("HTTP 503: servers overloaded", {"tool_calls_attempted": 2, "tool_calls_refused": 0}, False),
    ("HTTP 503: auth_unavailable: no auth available (last upstream error: usage_limit_reached: "
     "The usage limit has been reached)", {"failure_reason": "billing"}, False),
    ("HTTP 503: servers overloaded", {"failure_reason": "billing"}, False),
    # A credit wall behind the 503 is not transient; it alerts at once.
    ("HTTP 503: auth_unavailable: no auth available (last upstream error: Your credit balance "
     "is too low to access the Anthropic API.)", {}, False),
    # Any other agent-reported failure keeps its normal alert.
    ("HTTP 400: invalid_request_error", {}, False),
])
def test_agent_reported_model_route_503_is_rerun_only_before_any_tool(message, result, flagged):
    from cron.dependency_timeout import agent_reported_failure

    job = {"id": "payroll-check", "schedule": {"kind": "cron", "expr": "0 8 * * *"}}
    job["base_url"] = "http://127.0.0.1:8317/v1"
    cause = ur.flag_transient_retry_failure(job, agent_reported_failure(message), None,
                                            {"failed": True, **result})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is flagged
    assert bool(job.get("_model_unreachable")) is flagged


@pytest.mark.parametrize("agent_url,job_url,message,expected", [
    (None, None, "HTTP 503: servers overloaded", False),
    ("https://provider.example/v1", "http://localhost:8317", "HTTP 503: servers overloaded", False),
    ("http://localhost:8317", None, "HTTP 529: overloaded (request id: req_503abc)", False),
    ("http://localhost:8317", None, "HTTP 503: servers overloaded", True),
    ("http://localhost:8317", None, "Error code: 503 - servers overloaded", True),
    # The outer status is the route's: a wrapped upstream 503 under a 502 alerts.
    ("http://localhost:8317", None, "HTTP 502: upstream returned HTTP 503: servers overloaded", False),
    # A status-like ID is not a status field.
    ("http://localhost:8317", None, "HTTP 529: overloaded (request id: status503-abc)", False),
    ("http://localhost:8317", None, "overloaded (request id: status503-abc)", False),
    # Standard status lines and key/value status fields are outer statuses too.
    ("http://localhost:8317", None,
     "HTTP/1.1 502 Bad Gateway: upstream returned HTTP 503: servers overloaded", False),
    ("http://localhost:8317", None, "status=502: upstream returned HTTP 503: servers overloaded", False),
    ("http://localhost:8317", None, "HTTP/1.1 503 Service Unavailable: servers overloaded", True),
    ("http://localhost:8317", None, "status_code=503: servers overloaded", True),
    ("http://localhost:8317", None, "503: servers overloaded", True),
    # A leading ID or count is not a bare status code.
    ("http://localhost:8317", None, "503-abc: servers overloaded", False),
    ("http://localhost:8317", None, "503 requests rejected: servers overloaded", False),
    # A bare leading code with its own reason phrase is the outer status.
    ("http://localhost:8317", None, "502 Bad Gateway: upstream returned HTTP 503: servers overloaded", False),
    ("http://localhost:8317", None, "503 Service Unavailable: servers overloaded", True),
    ("http://localhost:8317", None, "503 Bad Gateway: servers overloaded", False),
])
def test_retry_requires_loopback_and_explicit_503(agent_url, job_url, message, expected):
    from types import SimpleNamespace
    from cron.dependency_timeout import agent_reported_failure

    agent = SimpleNamespace(base_url=agent_url, session_api_calls=1)
    cause = ur.flag_transient_retry_failure(
        {"base_url": job_url}, agent_reported_failure(message), agent, {"failed": True})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is expected


def test_a_503_not_reported_by_the_agent_route_is_not_rerun():
    """A bare 503 from a tool or the job's own code carries no model-route provenance."""
    job = {"id": "payroll-check", "schedule": {"kind": "cron", "expr": "0 8 * * *"}}
    job["base_url"] = "http://127.0.0.1:8317/v1"
    assert ur.flag_transient_retry_failure(
        job, RuntimeError("HTTP 503: servers overloaded"), None, {"failed": True}) is None


@pytest.mark.parametrize("api_mode,primary_mode,job_mode,expected", [
    ("chat_completions", None, None, True),
    # Codex runs tools natively, outside the tally: a native dispatch then a 503 must not re-run.
    ("codex_app_server", None, None, False),
    # A codex turn that failed over to the generic loop keeps its native dispatches.
    ("chat_completions", "codex_app_server", None, False),
    ("chat_completions", None, "codex_app_server", False),
])
def test_runtime_without_tool_tally_is_not_rerun(api_mode, primary_mode, job_mode, expected):
    from types import SimpleNamespace
    from cron.dependency_timeout import agent_reported_failure

    agent = SimpleNamespace(
        base_url="http://127.0.0.1:8317/v1", session_api_calls=1, api_mode=api_mode,
        _primary_runtime={"api_mode": primary_mode} if primary_mode else None)
    job = {"api_mode": job_mode} if job_mode else {}
    cause = ur.flag_transient_retry_failure(
        job, agent_reported_failure("HTTP 503: servers overloaded"), agent, {"failed": True})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is expected


@pytest.mark.parametrize("status_code,expected", [(502, False), (503, True)])
def test_structured_status_outranks_status_text(status_code, expected):
    from types import SimpleNamespace
    from cron.dependency_timeout import agent_reported_failure

    exc = agent_reported_failure("HTTP 503: servers overloaded")
    exc.status_code = status_code
    agent = SimpleNamespace(base_url="http://127.0.0.1:8317/v1", session_api_calls=1)
    cause = ur.flag_transient_retry_failure({}, exc, agent, {"failed": True})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is expected


_DNS_503 = "HTTP 503: auth_unavailable (last upstream error: Name or service not known)"


@pytest.mark.parametrize("agent_url,api_mode,result,expected", [
    # Network text inside an explicit HTTP status cannot bypass the 503 gate.
    ("https://provider.example/v1", "chat_completions", {}, False),
    ("http://127.0.0.1:8317/v1", "chat_completions", {"failure_reason": "billing"}, False),
    ("http://127.0.0.1:8317/v1", "codex_app_server", {}, False),
    ("http://127.0.0.1:8317/v1", "chat_completions", {"tool_calls_attempted": 1}, False),
    ("http://127.0.0.1:8317/v1", "chat_completions", {}, True),
])
def test_agent_reported_http_status_with_network_text_takes_the_503_gate(
        agent_url, api_mode, result, expected):
    from types import SimpleNamespace
    from cron.dependency_timeout import agent_reported_failure

    agent = SimpleNamespace(base_url=agent_url, session_api_calls=0, api_mode=api_mode)
    cause = ur.flag_transient_retry_failure(
        {}, agent_reported_failure(_DNS_503), agent, {"failed": True, **result})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is expected


@pytest.mark.parametrize("api_mode,expected", [("chat_completions", True), ("codex_app_server", False)])
def test_agent_reported_network_failure_without_status_keeps_transport_retry(api_mode, expected):
    from types import SimpleNamespace
    from cron.dependency_timeout import agent_reported_failure

    agent = SimpleNamespace(base_url="https://provider.example/v1", session_api_calls=0, api_mode=api_mode)
    cause = ur.flag_transient_retry_failure(
        {}, agent_reported_failure("Connection error: Name or service not known"), agent, {"failed": True})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is expected


@pytest.mark.parametrize("message,expected", [
    # A serialized error body: the first quoted status field is the route's own status.
    ('{"status_code":502,"message":"upstream returned HTTP 503: servers overloaded"}', False),
    ("{'status': '502', 'message': 'upstream returned HTTP 503: servers overloaded'}", False),
    ('{"status_code": 503, "message": "servers overloaded"}', True),
])
def test_quoted_status_field_is_the_outer_status(message, expected):
    from types import SimpleNamespace
    from cron.dependency_timeout import agent_reported_failure

    agent = SimpleNamespace(base_url="http://127.0.0.1:8317/v1", session_api_calls=1)
    cause = ur.flag_transient_retry_failure(
        {}, agent_reported_failure(message), agent, {"failed": True})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is expected


@pytest.mark.parametrize("api_mode,primary_mode", [
    ("codex_app_server", None), ("chat_completions", "codex_app_server")])
def test_untallied_runtime_never_enters_any_ladder(api_mode, primary_mode):
    """A codex turn (or one that failed over from codex) may have run native tools the tally never
    saw, so neither a locked session store nor a raw transport failure re-runs it."""
    from types import SimpleNamespace

    agent = SimpleNamespace(
        base_url="http://127.0.0.1:8317/v1", session_api_calls=0, api_mode=api_mode,
        _primary_runtime={"api_mode": primary_mode} if primary_mode else None)
    locked = {"failed": True, "failure_reason": "session_persistence_failed:locked"}
    assert ur.flag_transient_retry_failure({}, RuntimeError("locked"), agent, locked) is None
    transport = OSError("Temporary failure in name resolution")
    assert ur.flag_transient_retry_failure({}, transport, agent, None) is None
    # The same failures on a tallied runtime keep their ladders.
    tallied = SimpleNamespace(base_url="http://127.0.0.1:8317/v1", session_api_calls=0,
                              api_mode="chat_completions", _primary_runtime=None)
    assert ur.flag_transient_retry_failure({}, RuntimeError("locked"), tallied, locked) == ur.STORAGE_BUSY_CAUSE
    assert ur.flag_transient_retry_failure({}, transport, tallied, None) == ur.MODEL_UNREACHABLE_CAUSE


@pytest.mark.parametrize("status_code,expected", [(503, True), (502, False)])
def test_proxy_503_quoting_upstream_dns_text_survives_the_summarizer(status_code, expected):
    """Through the real failure envelope: the agent's summary of an SDK 503 whose body quotes an
    upstream DNS error keeps the status, and the scheduler's agent-reported failure re-runs it."""
    from types import SimpleNamespace
    from run_agent import AIAgent

    class _SdkError(Exception):
        body = {"error": {"message": "auth_unavailable: no auth available "
                                     "(last upstream error: Name or service not known)"}}

    sdk_error = _SdkError("Service Unavailable")
    sdk_error.status_code = status_code  # type: ignore[attr-defined]
    summary = AIAgent._summarize_api_error(sdk_error)
    assert summary.startswith(f"HTTP {status_code}: auth_unavailable")
    with pytest.raises(RuntimeError) as raised:
        sched._final_response_from_result(
            {"failed": True, "completed": False, "error": summary}, "payroll", "payroll", AIAgent)
    agent = SimpleNamespace(base_url="http://127.0.0.1:8317/v1", session_api_calls=1,
                            api_mode="chat_completions", _primary_runtime=None)
    cause = ur.flag_transient_retry_failure({}, raised.value, agent, {"failed": True})
    assert (cause == ur.MODEL_UNREACHABLE_CAUSE) is expected