"""A logical retain reuses its ID on retry, not on the next append."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from tests.plugins.memory.test_hindsight_provider import _make_mock_client

pytest_plugins = ["tests.plugins.memory.test_hindsight_provider"]


def test_retain_request_id_belongs_to_the_job_not_the_document(provider, caplog):
    seen = []

    async def retain(**kwargs):
        seen.append((kwargs["document_id"], kwargs.get("operation_id"), kwargs["items"][0]["content"]))
        if len(seen) == 1:
            raise TimeoutError("response lost")
        return SimpleNamespace(operation_id=kwargs.get("operation_id"), operation_ids=None)

    provider._client.aretain_batch = AsyncMock(side_effect=retain)
    first = provider._make_turn_retain_job(['["first"]'], document_id="doc", update_mode="append", label="retain")
    second = provider._make_turn_retain_job(['["second"]'], document_id="doc", update_mode="append", label="retain")
    with caplog.at_level("INFO", logger="plugins.memory.hindsight"):
        with pytest.raises(TimeoutError, match="response lost"):
            first()
        second()
        first()

    assert [doc for doc, _, _ in seen] == ["doc"] * 3
    first_id, second_id, retry_id = [str(UUID(request_id)) for _, request_id, _ in seen]
    assert first_id == retry_id
    assert first_id != second_id
    assert seen[0] == seen[2]
    assert seen[0][2] != seen[1][2]
    assert f"retain dispatch failed: id={first_id}" in caplog.text


def test_sync_retain_sends_no_request_id(provider_with_config):
    provider = provider_with_config(retain_async=False)
    provider._client = _make_mock_client()
    job = provider._make_turn_retain_job(['["turn"]'], document_id="doc", update_mode=None, label="retain")
    job()
    assert "operation_id" not in provider._client.aretain_batch.await_args.kwargs
