"""``gateway.managed_workers`` opts a session in; one the worker cannot serve runs in the gateway.

With the flag on, ``policy_if_managed`` used to raise ``unsupported_managed_policy`` for every
non-bypass local session that was not a CLI launch on a custom provider with an endpoint, so each
of its admitted turns failed (2026-12-08: 8 ``oneshot`` turns of ``review_candidate``'s ``chat -q``,
which carries no provider, between 11:21 and 11:29 AM PT). A bot platform has no frozen local policy
and never reached that raise; the flag now fails no session.
"""
import json
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_policy import build_policy

CUSTOM = {'provider': 'custom', 'base_url': 'http://127.0.0.1:9/v1'}


def _policy(tmp_path, source, config=None, **launch):
    return build_policy({'source': source, 'cwd': str(tmp_path), 'model': 'm', **launch},
                        config or {'gateway': {'managed_workers': True}})


@pytest.mark.parametrize('source, launch, managed', [
    ('cli', CUSTOM, True),                   # the opted-in launch
    ('tool', CUSTOM, True),                  # the CLI platform under its own label
    ('oneshot', CUSTOM, True),
    ('cli', {}, False),                      # no custom provider: the 2026-12-08 policy
    ('cli', {'provider': 'custom'}, False),  # a custom provider without an endpoint
    ('oneshot', {}, False),
    ('tui', CUSTOM, False),                  # any platform but CLI
    ('gui', CUSTOM, False),
    ('acp', CUSTOM, False),
])
def test_flag_on_never_fails_a_session_it_cannot_serve(tmp_path, source, launch, managed):
    from gateway.session_managed_worker import policy_if_managed
    policy = _policy(tmp_path, source, **launch)
    assert (policy_if_managed(policy) is policy) is managed


@pytest.mark.asyncio
async def test_ineligible_session_completes_its_turn_in_process_with_the_flag_on(tmp_path, monkeypatch):
    """The frozen policy of the 2026-12-08 failures: an ``oneshot`` launch with no provider, flag on.
    Real authority, drain and ``execute_admission``; only the agent turn is a stand-in. The turn used
    to die at ``managed_policy`` with ``unsupported_managed_policy`` before it reached that stand-in."""
    from gateway.platforms.event import MessageEvent
    from gateway.session_managed_worker import managed_policy
    from tests.gateway.test_turn_bubble_cleanup import _owner
    from tests.waiting import async_wait_until

    _, authority, adapter, source, _, cleaned = await _owner(monkeypatch)
    policy = _policy(tmp_path, 'oneshot')
    monkeypatch.setattr('gateway.session_policy.policy_for_source', lambda runner, source: policy)

    await adapter.handle_message(MessageEvent(text='ineligible', source=source, message_id='m1'))
    await async_wait_until(lambda: 'ineligible' in {text for text, _ in cleaned}, 15)
    assert ('ineligible', True) in cleaned
    ref = SimpleNamespace(session_id=next(iter(authority.sessions)))
    assert managed_policy(authority, ref) is None
    assert not getattr(authority, '_managed_workers', {})


def test_telegram_session_with_the_flag_on_stays_in_process():
    """A bot platform has no frozen local policy, so it never reached the raise; this guards that
    route under the flag."""
    from gateway.session_managed_worker import managed_policy
    source = SessionSource(platform=Platform.TELEGRAM, chat_id='1', user_id='u')
    runner = SimpleNamespace(config={'gateway': {'managed_workers': True}})
    authority = SimpleNamespace(runner=runner, sessions={'sid': SimpleNamespace(source=source)})
    assert managed_policy(authority, SimpleNamespace(session_id='sid')) is None


def test_bypass_sessions_stay_managed_without_the_flag(tmp_path):
    from gateway.session_managed_worker import policy_if_managed
    from gateway.session_local import _bypass_policy
    safe = _bypass_policy({'cwd': str(tmp_path), 'model': 'm', 'safe_mode': True, **CUSTOM}, private_secrets={})
    assert policy_if_managed(safe) is safe
    assert json.loads(safe.config_json).get('gateway', {}).get('managed_workers') is not True
