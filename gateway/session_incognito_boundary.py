"""Atomic exclusion of durable producers before a topic's privacy publication."""


def require_open_store(store):
    """A JSONL fallback (no handle) or a read-only handle cannot prove the absence of durable work."""
    if store is None or getattr(store, 'read_only', True):
        from persistence.core.errors import AuthorityRefusal
        raise AuthorityRefusal('storage_unavailable')


def enter_privacy(store, session_id, publish):
    """Run ``publish(saved_prefix)`` inside the store's privacy boundary and return its result.

    The store refuses while the topic's runtime lineage has live durable work, and holds its
    writer exclusion and the privacy transition across ``publish``: no write is admitted between
    the check and the published boundary. ``saved_prefix`` is the settled public conversation,
    as the live replay read loads it.
    """
    require_open_store(store)
    return store.runtime.enter_privacy(
        session_id, lambda prefix: publish([message.as_openai_message() for message in prefix]))
