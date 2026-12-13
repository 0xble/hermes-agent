"""External cron workers must see plugin-registered secret sources (#121929).

``python -m cron.scheduler --external-worker-file`` starts with the builtin secret-source
registry alone; a plugin source (``ctx.register_secret_source()``) only exists after plugin
discovery, so ``hydrate_profile_secret_sources`` hydrated nothing and agent-mode jobs died at
credential resolution. Discovery must run under the payload's home override so a multiplexed
worker loads the OWNING profile's plugins, not the launch profile's.
"""
from __future__ import annotations

import json
import os

import pytest

STUB_PLUGIN_INIT = '''
from agent.secret_sources.base import SECRET_SOURCE_API_VERSION, FetchResult, SecretSource


class TestVaultSource(SecretSource):
    api_version = SECRET_SOURCE_API_VERSION
    name = "testvault"
    label = "Test Vault"
    shape = "bulk"

    def fetch(self, cfg, home_path):
        return FetchResult(secrets={"TESTVAULT_API_KEY": "stub-vault-key"})


def register(ctx):
    ctx.register_secret_source(TestVaultSource())
'''


@pytest.fixture
def homes(tmp_path, monkeypatch):
    """A launch home with no plugins and a profile home shipping the vault plugin."""
    launch = tmp_path / "launch"
    launch.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    profile = tmp_path / "profile"
    plugin_dir = profile / "plugins" / "test-vault"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("name: test-vault\ndescription: stub\n", encoding="utf-8")
    (plugin_dir / "__init__.py").write_text(STUB_PLUGIN_INIT, encoding="utf-8")
    (profile / "config.yaml").write_text(
        "secrets:\n  sources: [testvault]\n  testvault:\n    enabled: true\n"
        "plugins:\n  enabled: [test-vault]\n",
        encoding="utf-8",
    )
    yield launch, profile
    from agent.secret_sources import registry
    from hermes_cli.env_loader import reset_secret_source_cache
    from hermes_cli.plugins import _reset_plugin_managers_for_tests

    registry._reset_registry_for_tests()
    reset_secret_source_cache()
    _reset_plugin_managers_for_tests()


def test_worker_hydrates_owning_profile_plugin_secret_source(homes, tmp_path, monkeypatch):
    _launch, profile = homes
    from cron import scheduler

    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps({"job": {"id": "job-1", "execution_id": "exec-1"},
                    "profile_home": str(profile), "multiplex_active": True}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "cron.executions.adopt_claimed_execution",
        lambda execution_id: {"id": execution_id, "status": "running"},
    )
    scopes = []

    def capture(*_args, **_kwargs):
        from agent.secret_scope import current_secret_scope
        scopes.append(dict(current_secret_scope() or {}))
        return True

    monkeypatch.setattr(scheduler, "run_one_job", capture)

    assert scheduler._run_external_worker_payload(payload, tmp_path / "exec-1.ready") is True
    assert scopes and scopes[0].get("TESTVAULT_API_KEY") == "stub-vault-key"


def test_worker_reads_owning_profiles_vault_bootstrap(homes, tmp_path, monkeypatch):
    import os

    from agent.secret_scope import current_secret_scope
    from agent.vault_backends.onepassword import OnePasswordLoginBackend
    from cron import scheduler

    launch, profile = homes
    primary = "OP_SERVICE_ACCOUNT_TOKEN"
    named = "OP_SERVICE_ACCOUNT_TOKEN_TEST_VENDOR"
    override = "OP_SERVICE_ACCOUNT_TOKEN_TEST_OVERRIDE"
    sibling_only = "OP_SERVICE_ACCOUNT_TOKEN_LAUNCH_ONLY"
    (launch / ".op.env").write_text(f"{sibling_only}=launch-file\n", encoding="utf-8")
    monkeypatch.setenv(primary, "launch-env")
    monkeypatch.setenv(sibling_only, "launch-env")
    # The launch user's onepass state holds a stored binding; a scheduled job for another
    # profile must never authenticate through it (stored bindings outrank a token).
    launch_onepass = tmp_path / "launch-onepass"
    launch_onepass.mkdir()
    (launch_onepass / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ONEPASSWORD_HOME", str(launch_onepass))
    (profile / ".op.env").write_text(
        f"{primary}=profile-file\n{named}=bootstrap-file\n{override}=old-value\n", encoding="utf-8",
    )
    (profile / ".env").write_text(f"{override}=profile-override\n", encoding="utf-8")
    payload = tmp_path / "payload.json"
    payload.write_text(
        json.dumps({"job": {"id": "job-1", "execution_id": "exec-1"},
                    "profile_home": str(profile), "multiplex_active": True}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "cron.executions.adopt_claimed_execution",
        lambda execution_id: {"id": execution_id, "status": "running"},
    )
    values = []
    homes_seen = set()

    def capture(*_args, **_kwargs):
        backend = OnePasswordLoginBackend({})
        accounts = OnePasswordLoginBackend.additional_accounts({"accounts": [
            {"alias": alias, "account": alias, "service_account_token_env": name}
            for alias, name in (("vendor", named), ("override", override), ("sibling", sibling_only))
        ]})
        values.extend(b._env().get(primary) for b in (backend, *accounts))
        homes_seen.update(b._env().get("ONEPASSWORD_HOME") for b in (backend, *accounts))
        assert primary not in (current_secret_scope() or {})
        assert named not in os.environ
        return True

    monkeypatch.setattr(scheduler, "run_one_job", capture)

    assert scheduler._run_external_worker_payload(payload, tmp_path / "exec-1.ready") is True
    assert values == ["profile-file", "bootstrap-file", "profile-override", None]
    assert homes_seen == {None}  # The actual subprocess gets a fresh, disposable state directory.


@pytest.mark.platforms("posix")
def test_detached_onepass_owner_with_conflicting_bindings(homes, tmp_path):
    """Start with the target already pinned, as in the scheduler's external worker."""
    import subprocess
    import sys

    from cron.worker_bootstrap import WORKER_MARKER

    launch, profile = homes
    for state in (launch, profile / 'onepass_state'):
        state.mkdir(exist_ok=True)
        (state / 'auth.json').write_text('wrong-binding')
    (profile / '.op.env').write_text('ONEPASSWORD_ACCOUNT=personal\nOP_SERVICE_ACCOUNT_TOKEN=owner\n'
                                     'OP_SERVICE_ACCOUNT_TOKEN_BIZ=business\n')
    binary = tmp_path / 'onepass'
    binary.write_text('#!/usr/bin/env python3\n' + r"""
import json, os, subprocess, sys
from pathlib import Path
root = Path(__file__).parent
args = sys.argv[1:]
if args[:2] == ['registry', 'list']:
    print(json.dumps([{'key': 'personal'}, {'key': 'biz'}]))
    sys.exit(0)
account = args[args.index('--account') + 1]
home = Path(os.environ['ONEPASSWORD_HOME'])
binding = home / 'auth.json'
identity = binding.read_text() if binding.exists() else os.environ['OP_SERVICE_ACCOUNT_TOKEN']
assert not any(k.startswith('OP_SESSION_') for k in os.environ)
assert 'ONEPASSWORD_CACHE' not in os.environ
binding.write_text('wrong-binding')  # Even the next call must start empty.
with (root / 'audit').open('a') as stream:
    stream.write(account + '\n')
if args[:2] == ['secrets', 'run']:
    manifest = Path(args[args.index('--config') + 1])
    cache = Path(args[args.index('--cache') + 1])
    assert manifest.parent == cache.parent and manifest.parent.is_relative_to(root / 'profile')
    ref = manifest.read_text()
    values = dict(line.split('=', 1) for line in Path(args[args.index('--env-file') + 1]).read_text().splitlines())
    resolved = {k: cache.read_text() if v == ref else identity for k, v in values.items()}
    sys.exit(subprocess.call(args[args.index('--') + 1:], env={**os.environ, **resolved}))
assert args[2:4] == ['item', 'list']
print(json.dumps([{'item_id': 'id', 'vault_id': 'vault', 'title': identity, 'category': 'CREDIT_CARD'}]))
""")
    binary.chmod(0o700)
    probe = r"""
import os, sys
from pathlib import Path
from unittest.mock import patch
with patch('pm.environments.activate_dependencies'):
    from cron.worker_bootstrap import WORKER_MARKER
os.environ.pop(WORKER_MARKER, None)
from agent.secret_scope import set_secret_scope
from agent.secret_sources import onepassword as op
from agent.secret_sources.base import set_source_environment
from agent.vault_backends.onepassword import OnePasswordLoginBackend
from agent.secret_scope import load_env_file
profile = Path(os.environ['HERMES_HOME'])
binary = Path(sys.argv[1])
set_secret_scope({}, profile_home=str(profile))
set_source_environment({**os.environ, **load_env_file(profile / '.op.env')})
store = op._profile_store(profile, 'personal', 'owner')
store.mkdir(parents=True)
(store / 'manifest.yaml').write_text('op://V/I/a')
(store / 'cache.v1.json').write_text('owner-cache')
for _ in range(2):
    values, warnings = op.fetch_onepassword_secrets(references={'A':'op://V/I/a', 'B':'op://V/I/b'},
                                                    binary=binary, home_path=profile)
    assert not warnings and values == {'A':'owner-cache', 'B':'owner'}, warnings
cfg = {'binary_path': str(binary), 'accounts': [{'alias':'biz', 'account':'biz',
                                                'service_account_token_env':'OP_SERVICE_ACCOUNT_TOKEN_BIZ'}]}
for backend, expected in zip([OnePasswordLoginBackend(cfg), *OnePasswordLoginBackend.additional_accounts(cfg)],
                             ['owner', 'business'], strict=True):
    for _ in range(2):
        assert backend.list_items()[0].label == expected
"""
    env = {'HOME': str(tmp_path), 'HERMES_HOME': str(profile), 'PATH': os.environ['PATH'],
           WORKER_MARKER: 'routed', 'ONEPASSWORD_HOME': str(launch), 'ONEPASSWORD_CACHE': str(launch),
           'OP_SESSION_WRONG': 'wrong-session'}
    subprocess.run([sys.executable, '-c', probe, str(binary)], env=env, check=True, timeout=20)
    assert (tmp_path / 'audit').read_text().splitlines() == ['personal', 'personal', 'biz']
