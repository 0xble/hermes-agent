"""Decode local receipts written before or after config deduplication."""
import json

from persistence.core.errors import AuthorityRefusal

CONFIG_PREFIX = "gateway.local_policy_config.v1:"


def decode_receipt(conn, raw):
    """*raw* stored receipt with its frozen ``config_json`` restored. Inline receipts (written before
    the shared form) pass through. A ref whose config row is gone refuses as ``storage_unavailable``."""
    receipt = json.loads(raw)
    policy = receipt.get('policy') if isinstance(receipt, dict) else None
    if not isinstance(policy, dict) or 'config_ref' not in policy:
        return receipt
    row = conn.execute('SELECT value FROM state_meta WHERE key=?', (CONFIG_PREFIX + str(policy['config_ref']),)).fetchone()
    if row is None:
        raise AuthorityRefusal('storage_unavailable')
    restored = {key: value for key, value in policy.items() if key != 'config_ref'}
    restored['config_json'] = row[0]
    return {**receipt, 'policy': restored}
