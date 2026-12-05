"""A chained Responses turn replays the earlier turn's user row as the model saw it, including
its ``api_content`` (memory prefetch, plugin context), not a synthetic row rebuilt from the raw
request text."""
import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.platforms.api_server_openai_routes import _iter_stream_items


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True], ids=['json', 'sse'])
async def test_previous_response_chain_keeps_turn_user_api_content(api, owner, stream):
    seen = []

    async def handle(event):
        from gateway.session_api_turn import api_execution
        from gateway.session_results import execution_result
        history = api_execution.get()['history']
        seen.append(history)
        user = {'role': 'user', 'content': event.text}
        if event.text == 'first':
            user['api_content'] = 'first\n\n<user_memory>project is ALPHA</user_memory>'
        execution_result.get()['result'] = {'final_response': 'a', 'messages': [
            *history, user, {'role': 'assistant', 'content': 'a'}]}
        return 'a'
    owner.runner._handle_message = handle
    app = web.Application()
    app.router.add_post('/v1/responses', api._handle_responses)
    stage = "starting the test client"
    timeout_guard = None
    try:
        async with asyncio.timeout(15) as timeout_guard:
            async with TestClient(TestServer(app)) as client:
                stage = "the first Responses POST"
                first = await client.post('/v1/responses', json={'input': 'first'})
                stage = "the first Responses body"
                rid = (await first.json())['id']
                stage = "the chained Responses POST"
                second = await client.post('/v1/responses', json={
                    'input': 'second', 'previous_response_id': rid, 'stream': stream})
                stage = "the chained Responses body"
                body = await second.text()
                assert second.status == 200, body
    except TimeoutError:
        if timeout_guard is None or not timeout_guard.expired():
            raise
        pytest.fail(
            f"Responses {'SSE' if stream else 'JSON'} chain timed out after 15 seconds while awaiting {stage}",
        )
    users = [m for m in seen[1] if m['role'] == 'user']
    assert users[0]['content'] == 'first'
    assert users[0].get('api_content', '').endswith('ALPHA</user_memory>'), seen[1]
    assert [m['role'] for m in seen[1]] == ['user', 'assistant']


@pytest.mark.asyncio
async def test_responses_stream_handles_agent_completion_before_eos_callback():
    """An agent can finish before its done callback gets a chance to publish EOS."""
    stream_q = asyncio.Queue()
    agent_task = asyncio.get_running_loop().create_future()
    class Response:
        async def write(self, _data):
            pass

    async def consume():
        return [item async for item in _iter_stream_items(stream_q, agent_task, Response())]

    consumer = asyncio.create_task(consume())
    agent_task.set_result(None)
    # No EOS is published yet: completion must still hand control back to the
    # Responses writer, which emits the terminal event after collect_result.
    assert await asyncio.wait_for(consumer, timeout=0.1) == []
