"""The classic CLI's /goal, /loop, /heartbeat managers on a gateway session are proxies over
``session.automation``: no local GoalManager (so no read-write state.db in the CLI pid, no judge model
call), main's read helpers run on the mirrored state, and manager refusals keep main's exceptions."""
import json
from types import SimpleNamespace

import pytest


class _Conn:
    """A fake gateway: runs every call against main's in-process managers on a private store."""

    def __init__(self):
        self.calls = []
        self.closed = False

    def call(self, method, **params):
        from gateway.session_viewer_automation import invoke
        self.calls.append((params['kind'], params['call']))
        return invoke(SimpleNamespace(), params['kind'], params['session_id'], params['call'],
                      params['args'], params['kwargs'])


@pytest.fixture
def cli(tmp_path, monkeypatch):
    from hermes_cli.goals import manager as goals
    from hermes_cli.gateway_session_store import GatewaySessionStore
    from persistence_assembly import open_persistence, profile_scope
    store_handle = open_persistence(profile_scope(home=tmp_path))
    monkeypatch.setattr(goals, '_get_session_db', lambda: store_handle)  # the "gateway's" store
    conn = _Conn()
    store = GatewaySessionStore.__new__(GatewaySessionStore)
    store.connection = conn
    from hermes_cli.cli_loops_mixin import CLILoopsMixin
    obj = CLILoopsMixin.__new__(CLILoopsMixin)
    obj._session_db, obj._gateway_session_open, obj.session_id = store, True, 'sid-1'
    yield SimpleNamespace(cli=obj, conn=conn, db=store_handle)
    store_handle.close()


def test_goal_manager_is_the_gateways(cli):
    mgr = cli.cli._get_goal_manager()
    assert type(mgr).__name__ == 'GatewayGoalManager'
    assert cli.conn.calls == [('goal', 'state')]  # loaded from the gateway, not this process's store
    state = mgr.set('ship it')
    assert state.goal == 'ship it' and mgr.is_active()
    assert mgr.status_line() == '⊙ Goal (active, 0/250 turns): ship it'
    assert json.loads(cli.db.state_meta.get('goal:sid-1'))['goal'] == 'ship it'
    with pytest.raises(IndexError, match='index out of range'):
        mgr.remove_subgoal(4)
    assert cli.cli._get_goal_manager() is mgr  # cached per session id, like main


@pytest.mark.parametrize('command', ['', 'status', 'show'])
def test_goal_status_renders_gateway_completion_history_without_mutation(cli, command):
    from hermes_cli.gateway_automation import dispatch_goal_command
    from hermes_cli.goals import GoalState

    state = GoalState(goal='ship the cache', status='active', revisions=[{
        'kind': 'complete_refused', 'reason': 'missing passing cache tests',
    }])
    cli.db.state_meta.set('goal:sid-1', state.to_json())
    mgr = cli.cli._get_goal_manager()
    before = cli.db.state_meta.get('goal:sid-1')
    calls = list(cli.conn.calls)

    result = dispatch_goal_command(mgr, command, authorize_gate=lambda: None)

    assert 'Goal (active,' in result.output
    assert 'Completion refused: missing passing cache tests' in result.output
    assert result.prompt is None and not result.error
    assert cli.conn.calls == calls
    assert cli.db.state_meta.get('goal:sid-1') == before


def test_no_manager_before_the_gateway_session_is_open(cli):
    cli.cli._gateway_session_open = False
    assert cli.cli._get_goal_manager() is None and cli.conn.calls == []


def test_judge_decision_comes_from_the_gateway(cli, monkeypatch):
    from hermes_cli.goals import manager as goals
    monkeypatch.setattr(goals, 'judge_goal', lambda *a, **k: ('done', 'the report is written', False, None, False))
    mgr = cli.cli._get_goal_manager()
    mgr.set('write the report')
    decision = mgr.evaluate_after_turn('the report is written', user_initiated=True)
    assert decision['message'] == '✓ Goal achieved: the report is written'
    assert ('goal', 'evaluate_after_turn') in cli.conn.calls
    assert mgr.state.status == 'done'


@pytest.mark.parametrize("turn_age", [None, -1.0, 1.0])
def test_gateway_proxy_pierces_only_waits_predating_turn(cli, monkeypatch, turn_age):
    from unittest.mock import Mock
    from hermes_cli.goals import manager as goals

    judge = Mock(return_value=('continue', 'more work', False, None, False))
    monkeypatch.setattr(goals, 'judge_goal', judge)
    mgr = cli.cli._get_goal_manager()
    mgr.set('wait for the report')
    mgr.wait_for_seconds(86_400, reason='report due tomorrow')
    since = mgr.state.waiting_since
    turn_started_at = None if turn_age is None else since + turn_age

    decision = mgr.evaluate_after_turn('report update', turn_started_at=turn_started_at)

    if turn_age is None or turn_age > 0:
        judge.assert_not_called()
        assert decision['should_continue'] is False
        assert mgr.state.waiting_since == since
    else:
        judge.assert_not_called()
        assert decision['should_continue'] is False
        assert mgr.state.waiting_since == since


def test_cli_queue_answers_only_the_question_that_was_already_pending(cli, monkeypatch):
    import queue
    from hermes_cli.goals import manager as goals

    viewer = cli.cli
    viewer._pending_input, viewer._agent_running = queue.Queue(), False
    viewer._expand_paste_references = str
    viewer._last_turn_started = True
    viewer._last_turn_result = {"completed": True, "final_response": "OK"}
    mgr = viewer._get_goal_manager()
    mgr.set("publish")
    viewer._queue_enqueue("yes")
    old = viewer._pending_input.get_nowait()
    # The CLI mirror can still say active: a different viewer paused the goal.
    goals.GoalManager(viewer.session_id)._pause_state(goals.NEEDS_USER_PAUSE_PREFIX + "publish?")
    evidence = []

    def judge(goal, reply):
        evidence.append(reply)
        return "continue", "wait", False, None, False

    monkeypatch.setattr(goals, "judge_goal", judge)
    viewer._maybe_continue_goal_after_turn(user_message=old)
    viewer._queue_enqueue("not yet")
    viewer._maybe_continue_goal_after_turn(user_message=viewer._pending_input.get_nowait())
    assert evidence == ["User's reply:\nnot yet"]


def test_cli_queued_goal_respects_pause_and_does_not_swallow_matching_user_text(cli, monkeypatch):
    import queue
    from hermes_cli.goals import manager as goals
    from hermes_cli.cli_process_notifications import CLIProcessNotificationsMixin

    viewer = cli.cli
    viewer._pending_input = queue.Queue()
    viewer._last_turn_started = True
    viewer._last_turn_result = {"final_response": "not finished", "completed": True}
    mgr = viewer._get_goal_manager()
    mgr.set("finish the report")
    other = goals.GoalManager(viewer.session_id)
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("continue", "next", False, None, False))
    viewer._pending_input.put("/goal pause")
    viewer._maybe_continue_goal_after_turn(user_message="finish the report")
    assert viewer._pending_input.get_nowait() == "/goal pause"
    other.pause()
    reminder = viewer._pending_input.get_nowait()
    unwrap = CLIProcessNotificationsMixin._tui_unwrap_input
    assert not unwrap(viewer, reminder)[0]
    assert unwrap(viewer, str(reminder))[0] == reminder

    mgr.resume()
    def clear_during_judgment(*args, **kwargs):
        goals.GoalManager(viewer.session_id).clear()
        return "continue", "obsolete", False, None, False
    monkeypatch.setattr(goals, "judge_goal", clear_during_judgment)
    assert not mgr.evaluate_after_turn("progress")["should_continue"]
    assert not mgr.is_active()


def test_idle_polls_cost_no_round_trip(cli):
    hb = cli.cli._get_heartbeat_manager()
    loop = cli.cli._get_loop_manager()
    goal = cli.cli._get_goal_manager()
    before = len(cli.conn.calls)
    assert hb.due_prompt() is None and not loop.is_due() and goal.is_waiting() is False
    assert len(cli.conn.calls) == before
    hb.set('pulse', 60)
    assert hb.is_active() and hb.status_line().startswith('♥ Heartbeat (every 1m')
    loop.set('check', interval_seconds=60, times=1)
    assert loop.is_due() and loop.fire_tick().startswith('[/loop wakeup #1')
    assert loop.complete_tick('done')['message'] == '✓ Loop finished — ran 1/1 times.'


def test_the_watchdog_fires_a_heartbeat_another_viewer_resumed(cli, monkeypatch):
    """The poller stands down for a CLI running its watchdog, so the watchdog must see a resume made elsewhere."""
    import queue
    import time
    from hermes_cli import cli_loops_mixin
    from hermes_cli.gateway_automation import GatewayHeartbeatManager
    from hermes_cli.heartbeat import load_heartbeat, save_heartbeat
    from tests.waiting import wait_until
    hb = cli.cli._get_heartbeat_manager()
    hb.set('pulse', 60)
    hb.pause()  # /heartbeat pause in this CLI
    GatewayHeartbeatManager('sid-1', cli.conn).resume()  # Desktop resumes it
    state = load_heartbeat('sid-1')
    state.last_fired_at -= 120  # and an interval passes
    save_heartbeat('sid-1', state)

    cli.cli._pending_input, cli.cli._agent_running = queue.Queue(), False
    # One poll: the sleep before the tick asks the loop to exit after it.
    monkeypatch.setattr(cli_loops_mixin, 'time', SimpleNamespace(
        sleep=lambda _s: setattr(cli.cli, '_should_exit', True), time=time.time))
    cli.cli._start_heartbeat_watchdog()
    wait_until(lambda: not cli.cli._heartbeat_watchdog_started, what='the watchdog exited')
    assert [p for p in cli.cli._pending_input.queue if 'pulse' in p]


def test_goal_draft_drafts_on_the_gateway(cli, monkeypatch):
    from hermes_cli.goals import manager as goals
    from hermes_cli.gateway_automation import dispatch_goal_command
    drafted = []
    monkeypatch.setattr('hermes_cli.goals.draft_contract', lambda objective, **k: drafted.append(objective) or None)
    mgr = cli.cli._get_goal_manager()
    lines = []
    result = dispatch_goal_command(mgr, 'draft ship the API', authorize_gate=lambda: None, progress=lines.append)
    assert drafted == ['ship the API'] and ('goal', 'command') in cli.conn.calls
    assert lines == ['Drafting completion contract…']
    assert result.output.startswith('⊙ Goal set (250-turn budget): ship the API') and result.kickoff
    assert mgr.state.goal == 'ship the API'


def test_loop_flags_preserve_legacy_gateway_defaults(cli, monkeypatch):
    from hermes_cli.gateway_client import GatewayClientError
    from hermes_cli.loops import dispatch_loop_command

    original = cli.conn.call
    requests = []

    def legacy(method, **params):
        if params['kind'] == 'loop' and params['call'] == 'set':
            options = params['kwargs']
            requests.append(options)
            if 'forever' in options or 'later' in options:
                raise GatewayClientError("unsupported loop option")
        return original(method, **params)

    monkeypatch.setattr(cli.conn, 'call', legacy)
    loop = cli.cli._get_loop_manager()
    assert dispatch_loop_command(loop, '5m check')['created']
    refused = dispatch_loop_command(loop, '5m --later --forever check')
    assert not refused['created'] and 'gateway' in refused['output'].lower()
    assert len(requests) == 2
    assert requests[-1]['later'] and requests[-1]['forever']
    assert loop.state.prompt == 'check'


@pytest.mark.parametrize('command, budget', [('resume', None), ('continue', None), ('continue 30', 30)])
def test_resume_and_continue_run_on_the_gateway(cli, command, budget):
    """The classic CLI's /goal resume|continue [N] reach the gateway's manager through the proxy; a bare
    form keeps the goal's own budget."""
    from hermes_cli.gateway_automation import dispatch_goal_command
    mgr = cli.cli._get_goal_manager()
    budget = budget or mgr.set('ship it').max_turns
    mgr.set('ship it')
    mgr.pause(reason='turn budget exhausted')
    result = dispatch_goal_command(mgr, command, authorize_gate=lambda: None)
    assert not result.error and result.prompt
    stored = json.loads(cli.db.state_meta.get('goal:sid-1'))
    assert (stored['status'], stored['turns_used'], stored['max_turns']) == ('active', 0, budget)
