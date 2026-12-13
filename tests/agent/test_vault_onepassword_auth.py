"""onepass auth routes stay isolated per account when Connect is absent."""
import subprocess
from unittest.mock import patch

import pytest

from agent.secret_scope import set_secret_scope, reset_secret_scope, set_multiplex_active
from agent.vault_backends.base import MissingCredential
from agent.vault_backends.onepassword import OnePasswordLoginBackend


def test_service_token_binding_and_connect_auth_boundaries(monkeypatch):
    set_multiplex_active(True)
    scope = set_secret_scope({'OP_SERVICE_ACCOUNT_TOKEN': 'synthetic-service-token', 'ONEPASSWORD_ACCOUNT': 'personal'})
    monkeypatch.setattr('agent.vault_backends.onepassword.canonical_account',
                        lambda onepass, account, default='': account or default)
    try:
        backend = OnePasswordLoginBackend({'binary_path': '/synthetic/onepass'})
        with patch.object(backend, '_onepass', return_value='/synthetic/onepass'), patch(
                'agent.vault_backends.onepassword.run_cli', return_value=subprocess.CompletedProcess([], 0, '[]', '')) as cli:
            assert backend.list_items() == []
            assert cli.call_args.args[0][0] == '/synthetic/onepass'
            assert cli.call_args.kwargs['env']['OP_SERVICE_ACCOUNT_TOKEN'] == 'synthetic-service-token'
            assert 'synthetic-service-token' not in repr(cli.call_args.args)
        blank = set_secret_scope({'ONEPASSWORD_ACCOUNT': 'personal'})
        try:
            # The primary account has no token of its own here: onepass authenticates it with the
            # account's stored binding, and Hermes neither prompts nor forwards another credential.
            backend = OnePasswordLoginBackend()
            assert backend.needs_unlock is False and backend.is_unlocked()
            with patch.object(backend, '_onepass', return_value='/synthetic/onepass'), patch(
                    'agent.vault_backends.onepassword.run_cli', return_value=subprocess.CompletedProcess([], 0, '[]', '')) as cli:
                assert backend.list_items() == []
                env = cli.call_args.kwargs['env']
                assert 'OP_SERVICE_ACCOUNT_TOKEN' not in env and not any(k.startswith('OP_SESSION') for k in env)
            # An additional account never borrows the primary's binding.
            extra = OnePasswordLoginBackend.additional_accounts({'accounts': [
                {'alias': 'biz', 'account': 'biz', 'service_account_token_env': 'OP_SERVICE_ACCOUNT_TOKEN_BIZ'}]})[0]
            with patch('agent.vault_backends.onepassword.run_cli') as cli:
                with pytest.raises(MissingCredential, match='OP_SERVICE_ACCOUNT_TOKEN_BIZ'):
                    extra.list_items()
                cli.assert_not_called()
        finally:
            reset_secret_scope(blank)
        partial = set_secret_scope({'OP_CONNECT_TOKEN': 'synthetic-connect-token'})
        try:
            with pytest.raises(RuntimeError, match='both host and token'):
                OnePasswordLoginBackend().list_items()
        finally: reset_secret_scope(partial)
    finally:
        reset_secret_scope(scope); set_multiplex_active(False)
