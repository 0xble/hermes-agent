"""Catalog fallback, shard 2: each primary fails over to its catalog neighbor."""

import pytest

from tests.e2e.core.providers._catalog_fallback import Row, check_fallback, drive_fallback_shard, fallback_params

SHARD = 2


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict]:
    return drive_fallback_shard(SHARD, tmp_path_factory)


@pytest.mark.parametrize("row", fallback_params(SHARD))
def test_dead_primary_falls_through(row: Row, results: dict[str, dict]) -> None:
    check_fallback(row, results)