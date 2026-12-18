"""Tests for the per-worker LRU cache of verified immutable model versions."""

from decimal import Decimal
from uuid import uuid7

import pytest

from src.scoring.cache import ModelVersionCache
from src.scoring.contracts import HeuristicParams
from src.scoring.heuristic import HeuristicRiskModel


def _make_model(ceiling: str) -> HeuristicRiskModel:
    """Create an immutable HeuristicRiskModel instance for cache testing."""
    return HeuristicRiskModel(
        HeuristicParams(
            revenue_per_employee_floor=Decimal(40000),
            requested_to_revenue_ceiling=Decimal(ceiling),
        )
    )


def test_cache_evicts_least_recently_used_above_five_versions() -> None:
    """Evict the least-recently-used version when inserting a sixth version."""
    cache = ModelVersionCache(maxsize=5)
    assert cache.maxsize == 5
    versions = [uuid7() for _ in range(6)]
    loads: dict[object, int] = {}

    def loader_for(version_id: object, ceiling: str):
        def _load() -> HeuristicRiskModel:
            loads[version_id] = loads.get(version_id, 0) + 1
            return _make_model(ceiling)

        return _load

    # Insert 5 versions: v0 (oldest) .. v4 (newest)
    for idx in range(5):
        cache.get_or_load(versions[idx], loader_for(versions[idx], f"0.{idx + 1}0"))
    assert len(cache) == 5
    assert cache.keys() == tuple(versions[:5])

    # Access v0 -> refreshes v0 to MRU, making v1 the LRU entry; loader is not re-run
    hit = cache.get_or_load(versions[0], loader_for(versions[0], "0.10"))
    assert hit.params.requested_to_revenue_ceiling == Decimal("0.10")
    assert loads[versions[0]] == 1
    assert cache.keys() == (
        versions[1],
        versions[2],
        versions[3],
        versions[4],
        versions[0],
    )

    # Insert v5 -> v1 is evicted, v0 remains cached
    cache.get_or_load(versions[5], loader_for(versions[5], "0.60"))
    assert len(cache) == 5
    assert versions[1] not in cache
    assert versions[0] in cache
    assert versions[5] in cache
    assert cache.keys() == (
        versions[2],
        versions[3],
        versions[4],
        versions[0],
        versions[5],
    )

    # Reloading evicted v1 invokes loader again
    cache.get_or_load(versions[1], loader_for(versions[1], "0.20"))
    assert loads[versions[1]] == 2
    assert versions[2] not in cache


def test_cache_does_not_store_or_evict_when_loader_fails() -> None:
    """Failed verification/load must neither cache the version nor evict valid entries."""
    cache = ModelVersionCache(maxsize=5)
    valid_ids = [uuid7() for _ in range(5)]
    for idx, vid in enumerate(valid_ids):
        cache.put(vid, _make_model(f"0.{idx + 1}0"))

    bad_id = uuid7()

    def failing_loader() -> HeuristicRiskModel:
        raise ValueError("corrupted")

    with pytest.raises(ValueError, match="corrupted"):
        cache.get_or_load(bad_id, failing_loader)

    assert bad_id not in cache
    assert len(cache) == 5
    assert cache.keys() == tuple(valid_ids)
