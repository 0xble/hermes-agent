"""A dead shared socket is one failure domain, not four provider attempts.

Only loopback fake servers are used. The primary and chain entries intentionally
inherit endpoints from provider definitions, as in the overnight proxy outage.
"""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import errno
import json
import socket
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from agent.backend_identity import BackendIdentity, FailureScope, same_endpoint
from agent.chat_completion_helpers import _should_skip_fallback_candidate
from agent.error_classifier import classify_api_error
from agent.turn_iteration_prep import apply_retry_restarts
from agent.turn_retry_state import TurnRetryState


@contextmanager
def _server(port=0):
    class Requests(list):
        status = 200
        malformed = False
        disconnect = False
        read_timeout_models = frozenset()
        tool_call_models = frozenset()

    requests = Requests()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if not self.path.endswith(('/chat/completions', '/responses')):
                self.send_error(404)
                return
            requests.append(body)
            if body['model'] in requests.read_timeout_models:
                Event().wait(0.25)  # health: allow HX013 -- the fake server withholds its reply so the client hits a real read timeout
                return
            if requests.disconnect:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if requests.status != 200:
                self.send_error(requests.status)
                return
            if requests.malformed:
                data = b'{"choices": []}'
            elif body['model'] in requests.tool_call_models and not any(
                    m.get('role') == 'tool' for m in body['messages']):
                data = json.dumps({
                'id': 'local-tool', 'object': 'chat.completion', 'created': 1, 'model': body['model'],
                'choices': [{'index': 0, 'finish_reason': 'tool_calls', 'message': {
                    'role': 'assistant', 'content': None, 'tool_calls': [{
                        'id': 'call_local', 'type': 'function',
                        'function': {'name': 'web_search', 'arguments': '{}'}}]}}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 4, 'total_tokens': 5},
                }).encode()
            else:
                data = json.dumps({
                'id': 'local', 'object': 'chat.completion', 'created': 1,
                'model': body['model'],
                'choices': [{'index': 0, 'finish_reason': 'stop',
                             'message': {'role': 'assistant', 'content': 'Grok actually answered.'}}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 4, 'total_tokens': 5},
                }).encode()
            content_type = 'application/json'
            if self.path.endswith('/responses') and not requests.malformed:
                response = {
                    'id': 'resp_local', 'object': 'response', 'created_at': 1,
                    'status': 'completed', 'model': body['model'],
                    'output': [{'id': 'msg_local', 'type': 'message', 'status': 'completed',
                                'role': 'assistant', 'content': [{'type': 'output_text',
                                'text': 'Grok actually answered.', 'annotations': []}]}],
                    'usage': {'input_tokens': 1, 'output_tokens': 4, 'total_tokens': 5},
                }
                events = [{'type': 'response.output_text.delta', 'item_id': 'msg_local',
                           'output_index': 0, 'content_index': 0, 'delta': 'Grok actually answered.'},
                          {'type': 'response.completed', 'response': response}]
                data = ''.join(f'event: {e["type"]}\ndata: {json.dumps(e)}\n\n' for e in events).encode()
                content_type = 'text/event-stream'
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/v1', requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def routes(monkeypatch):
    # Pick a free loopback port, then release it: Darwin silently drops SYNs to a
    # still-bound non-listening socket (a timeout, not the refusal under test).
    with socket.socket() as refused, _server() as (healthy, requests):
        refused.bind(('127.0.0.1', 0))
        dead = f'http://127.0.0.1:{refused.getsockname()[1]}/v1'
        refused.close()
        config = {'providers': {
            'sol': {'base_url': dead}, 'claude': {'base_url': dead},
            'muse': {'base_url': dead},
        }, 'model': {'context_length': 256000}, 'agent': {'auto_recover': {'enabled': False}}}
        monkeypatch.setattr('hermes_cli.config.load_config', lambda: config)
        monkeypatch.setattr('hermes_cli.config.load_config_readonly', lambda: config)
        monkeypatch.setattr('hermes_cli.config.read_raw_config_readonly', lambda: config)
        monkeypatch.setenv('XAI_BASE_URL', healthy)
        yield dead, healthy, config, requests


def _agent(routes, *, responses=False, tools=()):
    from run_agent import AIAgent
    dead, _healthy, _config, _requests = routes
    chain = [{'provider': p, 'model': m} for p, m in [
        ('custom:claude', 'Claude'), ('custom:muse', 'Muse'), ('custom:sol', 'Sol'), ('xai-oauth', 'Grok')]]
    # Built-in xAI routes default to Responses (#54671), which always streams. These tests drive a
    # chat-completions loopback server, so the entry pins its wire explicitly either way.
    chain[-1]['api_mode'] = 'codex_responses' if responses else 'chat_completions'
    tool_defs = [{'type': 'function', 'function': {
        'name': name, 'description': name, 'parameters': {'type': 'object', 'properties': {}}}} for name in tools]
    with patch('tools.schemas.get_tool_definitions', return_value=tool_defs), \
            patch('tools.schemas.check_toolset_requirements', return_value={}):
        agent = AIAgent(provider='custom:sol', model='Sol', api_key='local-test-only', base_url=dead,
                        quiet_mode=True, skip_context_files=True, skip_memory=True,
                        fallback_model=chain)
    agent.client = openai.OpenAI(api_key='local-test-only', base_url=dead, max_retries=0,
                                timeout=httpx.Timeout(1))
    agent._cached_system_prompt = 'Answer the user.'
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    # Route switches reset streaming to the configured seed, so pin both.
    agent._disable_streaming = agent._disable_streaming_seed = True
    agent._api_max_retries = 3
    return agent


@contextmanager
def _run_locally(agent, routes):
    # Only OAuth credential/client construction is replaced for Grok, not activation,
    # request execution, retry routing, rebuilt-message handling, or response processing.
    from agent.auxiliary_client import resolve_provider_client
    _, healthy, _, _ = routes
    activated = []

    def local_client(provider, **kwargs):
        activated.append(provider)
        if provider == 'xai-oauth':
            return openai.OpenAI(api_key='local-test-only', base_url=healthy,
                                 max_retries=0, timeout=1), kwargs['model']
        assert provider.startswith('custom:'), 'never resolve a live vendor in this test'
        client, model = resolve_provider_client(provider, **kwargs)
        client.max_retries = 0
        client.timeout = httpx.Timeout(1)
        return client, model

    with patch('agent.auxiliary_client.resolve_provider_client', side_effect=local_client), \
            patch('agent.turn_api_error.interruptible_backoff_sleep', return_value=None), \
            patch.object(agent, '_try_recover_primary_transport', return_value=False), \
            patch.object(agent, '_persist_session'), patch.object(agent, '_save_trajectory'), \
            patch.object(agent, '_cleanup_task_resources'):
        yield activated


def test_refused_inherited_proxy_skips_aliases_and_grok_executes(routes):
    agent = _agent(routes)
    with _run_locally(agent, routes) as activated:
        result = agent.run_conversation('Please answer.')
    assert result['final_response'] == 'Grok actually answered.'
    assert result['turn_exit_reason'].startswith('text_response')
    assert activated == ['xai-oauth'], 'dead sibling aliases must not even construct clients'
    assert [r['model'] for r in routes[3]] == ['Grok']


def _identity(url, provider='sol', model='Sol'):
    return BackendIdentity.build(provider=provider, base_url=url, model=model)


def test_offline_inherited_identity_never_reads_credentials_or_activates(routes):
    from agent.route_binding import resolve_route_identity
    dead, _, config, _ = routes
    config['providers']['claude']['key_env'] = 'MUST_NOT_READ'
    with patch('agent.secret_scope.get_secret_str', side_effect=AssertionError('credential read')), \
            patch('hermes_cli.runtime_provider_custom.get_secret_str', side_effect=AssertionError('credential read')), \
            patch('agent.auxiliary_client.resolve_provider_client', side_effect=AssertionError('activation')):
        identity = resolve_route_identity({'provider': 'custom:claude', 'model': 'Claude'})
    assert same_endpoint(identity, _identity(dead))


@pytest.mark.parametrize('kind', ['refused', 'dns', 'unreachable', 'connect_timeout'])
def test_proven_connection_failure_is_endpoint_scoped(kind):
    causes = {
        'refused': ConnectionRefusedError(errno.ECONNREFUSED, 'Connection refused'),
        'dns': socket.gaierror(socket.EAI_NONAME, 'nodename nor servname provided'),
        'unreachable': OSError(errno.ENETUNREACH, 'Network is unreachable'),
        'connect_timeout': httpx.ConnectTimeout('connect timed out'),
    }
    error = openai.APIConnectionError(request=httpx.Request('POST', 'http://127.0.0.1:1/v1'))
    error.__cause__ = causes[kind]
    classified = classify_api_error(error)
    assert classified.failure_scope == FailureScope.ENDPOINT


@pytest.mark.parametrize('error', [httpx.ReadTimeout('read timed out'),
                                   RuntimeError('Connection error.'),
                                   RuntimeError('429 rate limit'),
                                   RuntimeError('401 authentication failed'),
                                   RuntimeError('404 model not found')])
def test_other_failures_do_not_invalidate_endpoint(error):
    assert getattr(classify_api_error(error), 'failure_scope', FailureScope.MODEL) != FailureScope.ENDPOINT


def _skip(agent, entry):
    return _should_skip_fallback_candidate(
        agent, entry, (entry["provider"], entry["model"]), entry["provider"], entry["model"], set())


def _candidate_agent(dead):
    return SimpleNamespace(provider='sol', base_url=dead, api_mode='chat_completions', model='Sol',
                           _turn_failed_endpoints=[_identity(dead)],
                           _turn_attempted_routes=[_identity(dead)])


def test_inherited_alias_is_skipped_but_explicit_override_and_different_port_are_not(routes):
    dead, healthy, _, _ = routes
    agent = _candidate_agent(dead)
    assert _skip(agent, {'provider': 'custom:claude', 'model': 'Claude'})
    assert not _skip(agent, {'provider': 'custom:claude', 'model': 'Claude', 'base_url': healthy})
    # Same hostname, different port is a different failure domain.
    assert same_endpoint(_identity(dead), _identity(healthy)) is False


@pytest.mark.parametrize('key', ['api', 'url', 'base_url', 'baseUrl'])
def test_every_runtime_endpoint_spelling_joins_the_failed_domain(routes, key):
    """The offline identity sees the endpoint the runtime resolver routes to, whatever its spelling."""
    from agent.route_binding import resolve_route_identity
    from hermes_cli.runtime_provider import _get_named_custom_provider
    dead, _, config, _ = routes
    config['providers']['alias'] = {key: dead}
    runtime = _get_named_custom_provider('custom:alias', config=config, resolve_credentials=False)
    assert runtime['base_url'] == dead
    assert same_endpoint(resolve_route_identity({'provider': 'custom:alias', 'model': 'Alias'}), _identity(dead))
    assert _skip(_candidate_agent(dead), {'provider': 'custom:alias', 'model': 'Alias'})


def test_connection_failure_covers_other_paths_and_wire_modes_on_same_socket(routes):
    dead, _, _, _ = routes
    agent = _candidate_agent(dead)
    assert _skip(agent, {
        'provider': 'custom:claude', 'model': 'Claude', 'base_url': dead + '/messages',
        'api_mode': 'anthropic_messages',
    })


def test_read_timeout_does_not_skip_sibling(routes):
    dead, _, _, _ = routes
    agent = _candidate_agent(dead)
    agent._turn_failed_endpoints = []
    assert not _skip(agent, {'provider': 'custom:claude', 'model': 'Claude'})


def _restart(agent, count):
    retry = TurnRetryState()
    retry.restart_with_rebuilt_messages = True
    return apply_retry_restarts(
        agent, _retry=retry, response=None, interrupted=False, messages=[], conversation_history=[],
        user_message='hi', api_kwargs={}, current_turn_user_idx=0, final_response=None,
        retry_count=0, max_retries=3, api_call_count=1, restart_count=count,
        length_continue_retries=0, _preflight_compression_blocked=True, _turn_exit_reason='unknown')


def test_at_cap_one_unvisited_independent_domain_gets_request_not_just_activation(routes):
    dead, _healthy, _, requests = routes
    agent = _agent(routes)
    agent._turn_failed_endpoints = [_identity(dead)]
    agent._turn_attempted_routes = [_identity(dead)]
    with _run_locally(agent, routes):
        assert agent._try_activate_fallback()
        verdict = _restart(agent, 3)
        assert verdict.action == 'continue'
        # Exercise exactly the route admitted by the production restart gate.
        result = agent.client.chat.completions.create(model=agent.model, messages=[{'role': 'user', 'content': 'hi'}])
    assert result.choices[0].message.content == 'Grok actually answered.'
    assert [r['model'] for r in requests] == ['Grok']
    assert verdict.restart_count == 3, 'do not raise the global restart cap'
    assert _restart(agent, 3).action == 'break', 'one turn-local allowance only'


@pytest.mark.parametrize('visited, failed', [(True, True), (False, False)])
def test_cap_never_grants_visited_domain_or_non_connection_failure(routes, visited, failed):
    dead, healthy, _, _ = routes
    agent = _candidate_agent(dead)
    agent.provider, agent.model, agent.base_url = 'xai-oauth', 'Grok', healthy
    if visited:
        agent._turn_attempted_routes.append(_identity(healthy, 'xai-oauth', 'Grok'))
    if not failed:
        agent._turn_failed_endpoints = []
    agent.iteration_budget = SimpleNamespace(refund=MagicMock())
    assert _restart(agent, 3).action == 'break'
    agent.iteration_budget.refund.assert_not_called()


def test_next_turn_clears_failed_domain_and_primary_can_recover(routes):
    agent = _agent(routes)
    with _run_locally(agent, routes):
        first = agent.run_conversation('first')
        assert first['final_response'] == 'Grok actually answered.'
        # Bring back the exact previously refused socket, with no runtime/config edits.
        from urllib.parse import urlsplit
        with _server(port=urlsplit(routes[0]).port) as (_, recovered_requests):
            second = agent.run_conversation('second')
        assert [r['model'] for r in recovered_requests] == ['Sol']
    assert second['final_response'] == 'Grok actually answered.'
    assert agent.provider == 'custom:sol'
    assert [r['model'] for r in routes[3]] == ['Grok']
    assert getattr(agent, '_turn_failed_endpoints', []) == []
    assert [i.model for i in agent._turn_attempted_routes] == ['sol']


def test_switch_limit_copy_names_only_requested_routes(routes):
    from agent.turn_finalizer import _explain_abnormal_exit
    import logging
    agent = _agent(routes)
    agent._turn_attempted_routes = [_identity(routes[0])]
    agent.provider, agent.model = 'xai-oauth', 'Grok'  # activated, never requested
    text = _explain_abnormal_exit(agent, None, 'rebuilt_restart_limit_exceeded', False, logging.getLogger(__name__))
    assert 'switch limit' in text.lower()
    assert 'sol' in text.lower()
    assert 'Grok' not in text
    assert 'every route' not in text.lower()


def test_full_turn_at_switch_cap_still_requests_the_independent_route(routes):
    from functools import wraps
    agent = _agent(routes)

    @wraps(apply_retry_restarts)
    def at_cap(agent, **kwargs):
        if agent.model == 'Grok' and kwargs['_retry'].restart_with_rebuilt_messages:
            kwargs['restart_count'] = 3
        return apply_retry_restarts(agent, **kwargs)

    with _run_locally(agent, routes) as activated, \
            patch('agent.conversation_loop.apply_retry_restarts', new=at_cap):
        result = agent.run_conversation('answer at the cap')
    assert result['final_response'] == 'Grok actually answered.'
    assert activated == ['xai-oauth']
    assert [r['model'] for r in routes[3]] == ['Grok']


def test_reserved_route_tool_call_continuation_completes_the_turn(routes):
    """A valid response settles the one-request allowance: its tool continuation is a normal request."""
    from functools import wraps
    agent = _agent(routes, tools=('web_search',))
    routes[3].tool_call_models = {'Grok'}

    @wraps(apply_retry_restarts)
    def at_cap(agent, **kwargs):
        if agent.model == 'Grok' and kwargs['_retry'].restart_with_rebuilt_messages:
            kwargs['restart_count'] = 3
        return apply_retry_restarts(agent, **kwargs)

    with _run_locally(agent, routes) as activated, \
            patch('agent.conversation_loop.apply_retry_restarts', new=at_cap), \
            patch('tools.calls.handle_function_call', return_value='{"results": []}') as tool:
        result = agent.run_conversation('search, then answer at the cap')
    tool.assert_called_once()
    assert result['final_response'] == 'Grok actually answered.'
    assert result.get('failed') is not True
    assert activated == ['xai-oauth']
    grok = routes[3]
    assert [r['model'] for r in grok] == ['Grok', 'Grok'], 'the tool continuation must reach the route'
    assert any(m.get('role') == 'tool' for m in grok[1]['messages'])
    assert agent._turn_independent_attempt_used is True, 'no second allowance this turn'


@pytest.mark.parametrize("malformed,streaming", [(False, False), (True, False), (False, True)])
def test_reserved_route_failure_is_one_request_without_retry_or_further_activation(routes, malformed, streaming):
    from functools import wraps
    agent = _agent(routes)
    routes[3].status = 200 if malformed else 503
    routes[3].malformed = malformed
    # Activation restores _disable_streaming from the seed, so the seed decides the fallback's wire mode.
    agent._disable_streaming = agent._disable_streaming_seed = not streaming

    @wraps(apply_retry_restarts)
    def at_cap(agent, **kwargs):
        if agent.model == 'Grok' and kwargs['_retry'].restart_with_rebuilt_messages:
            kwargs['restart_count'] = 3
        return apply_retry_restarts(agent, **kwargs)

    with _run_locally(agent, routes) as activated, \
            patch('agent.conversation_loop.apply_retry_restarts', new=at_cap):
        result = agent.run_conversation('answer at the cap')
    assert result['failed'] is True
    assert activated == ['xai-oauth']
    assert [r['model'] for r in routes[3]] == ['Grok']
    assert [bool(r.get('stream')) for r in routes[3]] == [streaming], 'the fallback request used the intended wire mode'
    assert [i.model for i in agent._turn_attempted_routes] == ['sol', 'grok']
    if not malformed:
        assert 'Requested routes: Sol via custom:sol, Grok via xai-oauth.' in result['final_response']


def test_real_metadata_loader_projects_secrets_before_expansion(tmp_path, monkeypatch):
    from agent.route_binding import resolve_route_identity
    from hermes_cli import config as cfg
    path = tmp_path / 'route-metadata.yaml'
    path.write_text('providers:\n  shared:\n    base_url: http://127.0.0.1:8317/v1\n'
                    '    api_key: ${UNRELATED_TOKEN}\n    key_env: NEVER_READ_TOKEN\n'
                    'auxiliary:\n  compression:\n    api_key: ${OTHER_TOKEN}\n')
    monkeypatch.setattr(cfg, 'get_config_path', lambda: path)
    monkeypatch.setattr(cfg, 'read_raw_config_readonly', lambda: cfg._read_raw_config_impl(want_deepcopy=False))
    monkeypatch.setattr(cfg.managed_scope, 'load_managed_config', lambda: {
        'providers': {'shared': {'base_url': 'http://127.0.0.1:9999/v1', 'api_key': '${MANAGED_TOKEN}'}}})
    lookup = cfg._env_ref_lookup

    def no_credentials(key):
        assert 'TOKEN' not in key, f'credential read: {key}'
        return lookup(key)

    monkeypatch.setattr(cfg, '_env_ref_lookup', no_credentials)
    with patch('hermes_cli.runtime_provider_custom.get_secret_str', side_effect=AssertionError('credential read')), \
            patch('agent.auxiliary_client.resolve_provider_client', side_effect=AssertionError('activation')):
        identity = resolve_route_identity({'provider': 'custom:shared', 'model': 'Sol'})
    assert identity.base_url == 'http://127.0.0.1:9999/v1'


def test_connection_domain_is_socket_scoped_and_idempotent():
    left = _identity('http://user:secret@example.test:443/one?token=secret').connection_domain()
    right = _identity('https://example.test/two').connection_domain()
    assert same_endpoint(left, right)
    assert left.connection_domain() == left
    assert 'secret' not in left.base_url
    assert not same_endpoint(left, _identity('http://example.test').connection_domain())


def test_real_read_timeout_still_requests_sibling_on_shared_socket(routes):
    _dead, healthy, config, requests = routes
    for definition in config['providers'].values():
        definition['base_url'] = healthy
    local_routes = healthy, healthy, config, requests
    requests.read_timeout_models = {'Sol'}
    agent = _agent(local_routes)
    agent._client_kwargs['timeout'] = httpx.Timeout(0.05)
    with _run_locally(agent, local_routes) as activated:
        result = agent.run_conversation('allow sibling after read timeout')
    assert result['final_response'] == 'Grok actually answered.'
    assert activated == ['custom:claude']
    assert requests[-1]['model'] == 'Claude'
    assert agent._turn_failed_endpoints == []




@pytest.mark.parametrize('disconnect', [False, True])
def test_independent_responses_route_has_one_physical_request_at_cap(routes, disconnect):
    from functools import wraps
    agent = _agent(routes, responses=True)
    routes[3].disconnect = disconnect

    @wraps(apply_retry_restarts)
    def at_cap(agent, **kwargs):
        if agent.model == 'Grok' and kwargs['_retry'].restart_with_rebuilt_messages:
            kwargs['restart_count'] = 3
        return apply_retry_restarts(agent, **kwargs)

    with _run_locally(agent, routes) as activated, \
            patch('agent.conversation_loop.apply_retry_restarts', new=at_cap):
        result = agent.run_conversation('answer using the independent Responses route')
    assert activated == ['xai-oauth']
    assert [r['model'] for r in routes[3]] == ['Grok']
    if disconnect:
        assert result['failed'] is True
    else:
        assert result['final_response'] == 'Grok actually answered.'


@pytest.mark.parametrize('stream', [False, True])
def test_independent_bedrock_attempt_still_evicts_a_stale_client(monkeypatch, stream):
    # A reserved attempt may not retry, but evicting a dead pool sends nothing. Without
    # the eviction, every later turn reuses the cached stale client and keeps failing.
    from urllib3.exceptions import ProtocolError

    from agent import bedrock_adapter
    from agent.chat_completion_helpers import _bedrock_converse_call

    bedrock_adapter.reset_client_cache()
    monkeypatch.setattr(bedrock_adapter, '_require_boto3',
                        lambda: SimpleNamespace(Session=lambda **_: object()))
    monkeypatch.setattr(bedrock_adapter, 'scoped_aws_session_kwargs', dict)
    stale = MagicMock()
    stale.converse.side_effect = stale.converse_stream.side_effect = ProtocolError('Connection aborted.')
    fresh = MagicMock()
    fresh.converse.return_value = {
        'output': {'message': {'role': 'assistant', 'content': [{'text': 'ok'}]}},
        'stopReason': 'end_turn', 'usage': {'inputTokens': 1, 'outputTokens': 1, 'totalTokens': 2}}
    fresh.converse_stream.return_value = {'stream': ['event']}
    built = iter([stale, fresh])
    monkeypatch.setattr(bedrock_adapter, '_new_client', lambda *_args: next(built))
    kwargs = {'__bedrock_region__': 'us-east-1', 'modelId': 'anthropic.claude-test-v1:0',
              'messages': [{'role': 'user', 'content': [{'text': 'hi'}]}]}

    stale_call = stale.converse_stream if stream else stale.converse
    with pytest.raises(ProtocolError):
        _bedrock_converse_call(dict(kwargs), stream=stream, allow_retry=False)
    stale_call.assert_called_once()

    # The next turn builds a fresh pool instead of reusing the dead one.
    result = _bedrock_converse_call(dict(kwargs), stream=stream)
    stale_call.assert_called_once()
    if stream:
        assert result == ['event']
    else:
        assert result.choices[0].message.content == 'ok'
    bedrock_adapter.reset_client_cache()
