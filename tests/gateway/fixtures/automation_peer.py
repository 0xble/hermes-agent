"""Ordinary daemon, real terminal child, loopback-only relay/provider peers."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from typing import Any, cast
import shlex
import sqlite3
import subprocess
import sys
import threading
import time

import websockets
from tests.gateway.test_normal_runtime_boot import control
from tests.waiting import async_wait_until
from tests.gateway.fixtures.local_recovery_probe import child_env, websocket, rpc


class AutomationServer(ThreadingHTTPServer):
    requests: list[dict[str, Any]]
    blocked: threading.Event
    release: threading.Event
    hold_completion: bool
    completion_blocked: threading.Event
    completion_release: threading.Event
    gate: Path


class Model(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self):
        server = cast(AutomationServer, self.server)
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        messages = body.get('messages', [])
        if messages:
            server.requests.append(body)
        last = next((m.get('content', '') for m in reversed(messages) if m['role'] == 'user'), '')
        if 'HOLD_AUTOMATION' in str(last):
            server.blocked.set()
            server.release.wait(120)
        if (getattr(server, 'hold_completion', False)
                and 'REAL_TERMINAL_COMPLETION' in str(last)):
            server.completion_blocked.set()
            server.completion_release.wait(120)
        message: dict[str, Any] = {'role': 'assistant', 'content': 'AUTOMATION_ACK'}
        if 'SPAWN_AUTOMATION' in str(last) and messages[-1]['role'] != 'tool':
            code = ('import pathlib,time; p=pathlib.Path(' + repr(str(server.gate)) + '); '
                    '\nwhile not p.exists(): time.sleep(.02)\nprint("REAL_TERMINAL_COMPLETION",flush=True)')
            command = shlex.join([sys.executable, '-c', code])
            message = {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'terminal-spawn',
                'type': 'function', 'function': {'name': 'terminal', 'arguments': json.dumps({
                    'command': command, 'background': True, 'notify_on_complete': not getattr(self.server, 'watch', False),
                    **({'watch_patterns': ['REAL_TERMINAL_COMPLETION']} if getattr(self.server, 'watch', False) else {})})}}]}
        finish = 'tool_calls' if message.get('tool_calls') else 'stop'
        payload = json.dumps({'id': 'local', 'choices': [{'index': 0, 'message': message, 'finish_reason': finish}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}).encode()
        kind = 'application/json'
        if body.get('stream'):
            if message.get('tool_calls'):
                cast(dict[str, Any], message['tool_calls'][0])['index'] = 0
            payload = ('data: ' + json.dumps({'id': 'local', 'choices': [
                {'index': 0, 'delta': message, 'finish_reason': finish}]}) + '\n\ndata: [DONE]\n\n').encode()
            kind = 'text/event-stream'
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


async def _identify_until_ready(home, seconds):
    """Last ``identify`` descriptor once the daemon reports ready, or when ``seconds`` elapse."""
    desc = {}
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            desc = await asyncio.to_thread(control, home, 'identify')
            if desc.get('state') == 'ready':
                break
        except (OSError, ValueError):
            pass
        await asyncio.sleep(.05)
    return desc


def _model_for(home, mode):
    """The fake model server for ``mode``, plus the mode's derived flags."""
    model = AutomationServer(('127.0.0.1', 0), Model)
    model.requests = []
    model.blocked, model.release = threading.Event(), threading.Event()
    model.hold_completion = mode.startswith('restart-')
    model.completion_blocked, model.completion_release = threading.Event(), threading.Event()
    model.gate = home / 'release-terminal'
    spawn_terminal = mode == 'terminal' or mode.startswith('restart-')
    return model, spawn_terminal


async def probe(root, base, mode):
    home, user = base / 'state', base / 'user'
    home.mkdir(); user.mkdir()
    model, spawn_terminal = _model_for(home, mode)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    ready = asyncio.Queue()
    outgoing = []
    async def connector(ws):
        hello = json.loads(await ws.recv())
        assert hello['platform'] == 'telegram', hello
        descriptor = {'contract_version': 1, 'platform': 'telegram', 'label': 'Fixture',
            'max_message_length': 4096, 'supports_draft_streaming': False, 'supports_edit': True,
            'supports_threads': False, 'markdown_dialect': 'plain', 'len_unit': 'chars'}
        await ws.send(json.dumps({'type': 'descriptor', 'descriptor': descriptor}) + '\n')
        await ready.put(ws)
        async for line in ws:
            frame = json.loads(line)
            outgoing.append(frame)
            if frame['type'] == 'outbound':
                await ws.send(json.dumps({'type': 'outbound_result', 'requestId': frame['requestId'],
                    'result': {'success': True, 'message_id': 'fixture-final'}}) + '\n')
            elif frame['type'] == 'going_idle':
                await ws.send(json.dumps({'type': 'going_idle_ack'}) + '\n')

    def rows():
        with sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute('SELECT * FROM session_admissions ORDER BY seq')]

    async def wait_for(predicate, seconds=35):
        await async_wait_until(predicate, timeout=seconds)

    proc = None
    try:
        async with websockets.serve(connector, '127.0.0.1', 0) as relay:
            url = f'http://127.0.0.1:{model.server_port}/v1'
            cfg = {'gateway': {'multiplex_profiles': False, 'completion_notification_batch_window_seconds': 0,
                               'restart_resume_policy': 'continue'},
                'model': {'provider': 'custom', 'default': 'local-fixture', 'base_url': url},
                'streaming': {'enabled': False}, 'terminal': {'cwd': str(home)},
                # The follower must queue behind the held turn: under the default ``interrupt`` a relay
                # follow-up redirects the running turn instead of taking its own FIFO row.
                'display': {'busy_input_mode': 'queue'},
                'approvals': {'mode': 'off'},
                'auxiliary': {'title_generation': {'enabled': False}}}
            (home / 'config.yaml').write_text(json.dumps(cfg))
            env = child_env()
            env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), PYTHONPATH=str(root),
                OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url, PYTHONUNBUFFERED='1',
                HERMES_TEST_ISOLATION=str(home),
                GATEWAY_RELAY_URL=f'ws://127.0.0.1:{next(iter(relay.sockets)).getsockname()[1]}/relay',
                GATEWAY_RELAY_PLATFORMS='telegram', GATEWAY_RELAY_BOT_IDS='{"telegram":{"botId":"fixture-bot"}}',
                GATEWAY_RELAY_ID='fixture-gateway', GATEWAY_RELAY_SECRET='fixture-secret')
            with (home / 'daemon.log').open('w+') as log:
                proc = subprocess.Popen([sys.executable, '-m', 'gateway.run'], cwd=root, env=env,  # noqa: ASYNC220 -- Popen returns immediately; the test drives the child through its handle
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                try:
                    ws = await asyncio.wait_for(ready.get(), 35)
                    desc = await _identify_until_ready(home, 35)
                    assert desc.get('state') == 'ready', desc
                    async def send(identity, text):
                        await ws.send(json.dumps({'type': 'inbound', 'event': {'text': text,
                            'message_id': identity, 'source': {'platform': 'telegram', 'chat_id': 'automation-chat',
                            'chat_type': 'dm', 'user_id': 'fixture-user'}}}) + '\n')
                    await send('spawn', 'SPAWN_AUTOMATION' if spawn_terminal else 'WARM_AUTOMATION')
                    await wait_for(lambda: any(r['request_id'] == 'spawn' and r['status'] == 'terminal' for r in rows()))
                    if spawn_terminal:
                        assert 'REAL_TERMINAL_COMPLETION' in json.dumps(model.requests), 'model did not request real terminal'
                    else:
                        await send('timer-config', '/loop 1m TIMER_AUTOMATION --later --forever')
                        await wait_for(lambda: 'Loop set' in json.dumps(outgoing))
                    sid = rows()[0]['target_session_id']
                    async with websocket(home, desc) as observer:
                        assert 'result' in await rpc(observer, 'session.resume', session_id=sid)
                    if mode.startswith('restart-'):
                        model.gate.touch()
                        assert await asyncio.to_thread(model.completion_blocked.wait, 20)
                        automatic = [r for r in rows() if r['principal_id'].startswith('automation:')]
                        assert len(automatic) == 1 and automatic[0]['status'] == 'started', rows()
                        await send('human-follower', 'HUMAN_FIFO_FOLLOWER')
                        await wait_for(lambda: any(r['request_id'] == 'human-follower' for r in rows()))
                        old_pid, old_epoch = proc.pid, desc['authority_epoch']
                        sent_before_restart = len(outgoing)
                        proc.kill()
                        await asyncio.to_thread(proc.wait, 10)
                        model.hold_completion = False
                        model.completion_release.set()
                        if mode == 'restart-denied':
                            env['GATEWAY_RELAY_SECRET'] = 'changed-fixture-secret'
                        proc = await asyncio.to_thread(subprocess.Popen,
                            [sys.executable, '-m', 'gateway.run'], cwd=root, env=env,
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
                        ws = await asyncio.wait_for(ready.get(), 35)
                        desc = await _identify_until_ready(home, 35)
                        assert desc.get('state') == 'ready', desc
                        assert proc.pid != old_pid and desc['authority_epoch'] > old_epoch
                        if mode == 'restart-denied':
                            ledger = rows()
                            recovered = [r for r in ledger if r['principal_id'].startswith('automation:')]
                            assert len(recovered) == 1 and recovered[0]['outcome'] == 'interrupted', ledger
                            assert recovered[0]['admission_id'] == automatic[0]['admission_id']
                            assert next(r for r in ledger if r['request_id'] == 'human-follower')['status'] == 'queued'
                            verdicts = [line for line in (home / 'logs/gateway.log').read_text().splitlines()
                                if 'Native session startup recovery' in line and sid in line]
                            assert any('profile_mismatch' in line for line in verdicts), verdicts
                            texts = [next((m.get('content', '') for m in reversed(r['messages'])
                                if m['role'] == 'user'), '') for r in model.requests if r.get('messages')]
                            assert sum('REAL_TERMINAL_COMPLETION' in str(t) for t in texts) == 1, texts
                            assert not any('HUMAN_FIFO_FOLLOWER' in str(t) for t in texts), texts
                            print(json.dumps({'ledger': ledger, 'model_inputs': texts, 'recovery_verdicts': verdicts}))
                            return
                        await wait_for(lambda: all(r['status'] == 'terminal' for r in rows()))
                        recovered = [r for r in rows() if r['principal_id'].startswith('automation:')]
                        assert len(recovered) == 1 and recovered[0]['outcome'] == 'interrupted', rows()
                        assert recovered[0]['admission_id'] == automatic[0]['admission_id']
                        def recovered_replies():
                            return [f['action'] for f in outgoing[sent_before_restart:]
                                if f.get('type') == 'outbound' and f.get('action', {}).get('op') == 'send'
                                and f['action'].get('content') == 'AUTOMATION_ACK']

                        # The ledger can settle and a busy notice can arrive before the reply.
                        await wait_for(recovered_replies)
                        revived_sends = recovered_replies()
                        assert len(revived_sends) == 1, outgoing[sent_before_restart:]
                        assert revived_sends[0].get('metadata', {}).get('user_id') == 'fixture-user', revived_sends
                        await send('after-recovery', 'AFTER_RECOVERY')
                        await wait_for(lambda: any(r['request_id'] == 'after-recovery'
                            and r['status'] == 'terminal' for r in rows()))
                        texts = [next((m.get('content', '') for m in reversed(r['messages'])
                            if m['role'] == 'user'), '') for r in model.requests if r.get('messages')]
                        assert sum('REAL_TERMINAL_COMPLETION' in str(t) for t in texts) == 1, texts
                        assert sum('HUMAN_FIFO_FOLLOWER' in str(t) for t in texts) == 1, texts
                        assert sum('AFTER_RECOVERY' in str(t) for t in texts) == 1, texts
                        with sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True) as db:
                            notices = db.execute("SELECT content FROM messages WHERE session_id=? AND role='assistant'",
                                                 (sid,)).fetchall()
                        assert any('interrupt' in str(n).lower() for n in notices), notices
                        print(json.dumps({'old_pid': old_pid, 'new_pid': proc.pid, 'ledger': rows(),
                                          'model_inputs': texts, 'interruption_notices': notices}))
                        return
                    await send('held', 'HOLD_AUTOMATION')
                    assert await asyncio.to_thread(model.blocked.wait, 15)
                    await send('human-follower', 'HUMAN_FIFO_FOLLOWER')
                    await wait_for(lambda: any(r['request_id'] == 'human-follower' for r in rows()))
                    model.gate.touch()
                    if mode != 'terminal':
                        _due_now(home, sid)
                    # Real cadence: the process watcher and the loop watcher each scan every five seconds.
                    # Poll for the producer's commit instead of sleeping out the whole bound.
                    deadline = time.monotonic() + (8 if mode == 'terminal' else 30)
                    while (time.monotonic() < deadline
                           and not any(r['principal_id'].startswith('automation:') for r in rows())):
                        await asyncio.sleep(.1)
                    ledger = rows()
                    automatic = [r for r in ledger if r['principal_id'].startswith('automation:')]
                    assert automatic, {'failure': 'producer ACK bypassed canonical durable FIFO', 'ledger': ledger,
                                       'daemon_tail': (home / 'daemon.log').read_text()[-6000:]}
                    assert automatic[0]['status'] == 'queued', automatic
                    assert next(r for r in ledger if r['request_id'] == 'held')['status'] == 'started'
                    assert automatic[0]['seq'] > next(r for r in ledger if r['request_id'] == 'human-follower')['seq']
                    if mode != 'terminal':
                        # The /heartbeat form (``--later --forever``) keeps heartbeat's quiet delivery marker.
                        assert json.loads(automatic[0]['payload_json'])['native_text_v1']['automation'].get(
                            'heartbeat') == sid, automatic[0]['payload_json']
                    if mode in ('loop_stop', 'loop_replace'):
                        # The tick waits behind the held turn; the user stops or replaces its loop meanwhile.
                        await _change_loop(mode, send, wait_for, outgoing, home, sid)
                    model.release.set()
                    await wait_for(lambda: all(r['status'] == 'terminal' for r in rows()))
                    texts = [next((m.get('content', '') for m in reversed(r['messages']) if m['role'] == 'user'), '')
                             for r in model.requests if r.get('messages')]
                    if mode in ('loop_stop', 'loop_replace'):
                        loop = _assert_tick_dropped(mode, texts, home, sid)
                        print(json.dumps({'ledger': rows(), 'model_inputs': texts, 'loop': loop}))
                        return
                    assert all(r['outcome'] == 'completed' for r in rows()), rows()
                    marker = 'REAL_TERMINAL_COMPLETION' if mode == 'terminal' else 'TIMER_AUTOMATION'
                    assert marker in str(texts[-1]), texts
                    assert 'HUMAN_FIFO_FOLLOWER' in str(texts[-2]), texts
                    print(json.dumps({'daemon_pid': proc.pid, 'ledger': rows(), 'model_inputs': texts,
                                      'observer_closed_before_completion': True}))
                except BaseException:
                    if (home / 'state.db').exists():
                        print(json.dumps({'ledger_at_failure': rows(), 'outgoing': outgoing,
                            'model_inputs': [next((m.get('content', '') for m in reversed(r['messages'])
                                if m['role'] == 'user'), '') for r in model.requests if r.get('messages')]}),
                            file=sys.stderr)
                    print((home / 'daemon.log').read_text()[-24000:], file=sys.stderr)
                    for name in ('logs/gateway.log', 'sessions/sessions.json', 'sessions.json'):
                        diagnostic = home / name
                        if diagnostic.is_file():
                            print(name + '\n' + diagnostic.read_text()[-24000:], file=sys.stderr)
                    raise
    finally:
        model.gate.touch()
        model.release.set()
        model.completion_release.set()
        if proc is not None:
            proc.kill(); proc.wait(timeout=10)
        model.shutdown(); model.server_close()



def _due_now(home, sid):
    """Bring the one-minute loop due now, as its interval elapsing would. The tick must come due only
    behind the held turn and the human follower; the real loop watcher still fires it into the FIFO.
    Same out-of-band store write as ``_change_loop``; waiting out the real minute cost ~60 s per mode."""
    with sqlite3.connect(home / 'state.db') as db:
        key = 'loop:' + sid
        state = json.loads(db.execute('SELECT value FROM state_meta WHERE key = ?', (key,)).fetchone()[0])
        state['next_due_at'] = time.time()
        db.execute('UPDATE state_meta SET value = ? WHERE key = ?', (json.dumps(state), key))


async def _change_loop(mode, send, wait_for, outgoing, home, sid):
    """Stop the loop (typed ``/loop stop``) or replace it while its tick waits in the FIFO."""
    if mode == 'loop_stop':
        await send('loop-change', '/loop stop')
        await wait_for(lambda: 'Loop stopped' in json.dumps(outgoing))
        return
    # Messaging rejects a new /loop mid-turn, so another writer replaces the loop row (as a second
    # driver of the session's store would): a fresh loop, no claim.
    from session_rules.automation import LoopState
    fresh = LoopState(prompt='REPLACED_LOOP', interval_seconds=600.0, current_delay=600.0,
                      max_ticks=0, created_at=time.time(), next_due_at=time.time() + 600)
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('UPDATE state_meta SET value = ? WHERE key = ?', (fresh.to_json(), 'loop:' + sid))


def _assert_tick_dropped(mode, texts, home, sid):
    """Every admission is terminal, the tick's included: had it run, the model saw it."""
    assert not any('TIMER_AUTOMATION' in str(t) for t in texts[1:]), texts  # [0] is the warm turn
    assert 'HUMAN_FIFO_FOLLOWER' in str(texts[-1]), texts
    with sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True) as db:
        raw = db.execute('SELECT value FROM state_meta WHERE key = ?', ('loop:' + sid,)).fetchone()
    loop = json.loads(raw[0])
    if mode == 'loop_stop':
        assert loop['status'] == 'cleared', loop
    else:
        assert loop['prompt'] == 'REPLACED_LOOP' and loop['status'] == 'active', loop
        assert not loop['awaiting_response'] and loop['ticks_fired'] == 0, loop
    return loop


if __name__ == '__main__':
    asyncio.run(probe(Path(__file__).resolve().parents[3], Path(sys.argv[1]), sys.argv[2]))
