"""Per-worker LRU cache for verified immutable model versions."""

from collections import OrderedDict
from collections.abc import Callable
from uuid import UUID

from src.scoring.contracts import RiskModel


class ModelVersionCache:
    """Bounded per-worker LRU cache keyed by immutable model version UUID."""

    def __init__(self, maxsize: int = 5) -> None:
        if maxsize <= 0:
            raise ValueError("maxsize must be positive.")
        self._maxsize = maxsize
        self._entries: OrderedDict[UUID, RiskModel] = OrderedDict()

    @property
    def maxsize(self) -> int:
        """Return the maximum number of cached model versions."""
        return self._maxsize

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, version_id: object) -> bool:
        return version_id in self._entries

    def keys(self) -> tuple[UUID, ...]:
        """Return cached version UUIDs ordered from least to most recently used."""
        return tuple(self._entries.keys())

    def get(self, version_id: UUID) -> RiskModel | None:
        """Return a cached model version and mark it most recently used."""
        model = self._entries.get(version_id)
        if model is not None:
            self._entries.move_to_end(version_id)
        return model

    def put(self, version_id: UUID, model: RiskModel) -> None:
        """Store a verified immutable model version, evicting LRU entries above maxsize."""
        if version_id in self._entries:
            self._entries[version_id] = model
            self._entries.move_to_end(version_id)
            return
        self._entries[version_id] = model
        while len(self._entries) > self._maxsize:
            self._entries.popitem(last=False)

    def get_or_load(
        self,
        version_id: UUID,
        loader: Callable[[], RiskModel],
    ) -> RiskModel:
        """Return a cached model or verify, load, and cache it on a miss."""
        cached = self.get(version_id)
        if cached is not None:
            return cached
        loaded = loader()
        self.put(version_id, loaded)
        return loaded
