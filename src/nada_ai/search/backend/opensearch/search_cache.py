"""In-memory caches of the study search, held by the API process.

Nothing is written to disk or shared between processes: each API process keeps its own copy, and a restart empties
it. Two caches use :class:`LruCache`:

* **query vectors** (:class:`~nada_ai.search.backend.opensearch.embeddings.EmbeddingService`): the embedding of a
  query text. Embedding is the costliest step of a semantic search on a CPU, and a vector only changes with the
  model, so entries never expire; the least recently used are dropped past ``embedding_query_cache_size``.
* **semantic results** (:func:`semantic_results_cache`): the semantic studies of a query and its filters, every type
  (the tab only picks among them), so a tab switch, the next page or another sort reuses them. Entries expire after
  ``studies_semantic_cache_seconds``, and every write to the indexes made by this process empties the cache
  (:func:`forget_semantic_results`); the short lifetime covers the writes of other processes (an ingest from the
  command line).
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Hashable
from typing import Generic, TypeVar

from nada_ai.settings import Settings

V = TypeVar("V")


class LruCache(Generic[V]):
    """A thread-safe least-recently-used cache of at most ``max_entries``, whose entries expire after
    ``ttl_seconds`` (never when ``None``)."""

    def __init__(self, max_entries: int, ttl_seconds: float | None = None) -> None:
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._entries: OrderedDict[Hashable, tuple[float, V]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Hashable) -> tuple[V, float] | None:
        """The value stored for ``key`` and its age in seconds, or ``None`` when absent or expired."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            age = time.monotonic() - entry[0]
            if self.ttl_seconds is not None and age >= self.ttl_seconds:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry[1], age

    def put(self, key: Hashable, value: V) -> None:
        if self.max_entries <= 0:
            return
        with self._lock:
            self._entries[key] = (time.monotonic(), value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_semantic_results: LruCache | None = None
_semantic_results_lock = threading.Lock()


def semantic_results_cache(settings: Settings) -> LruCache | None:
    """The process's cache of semantic results, sized by the settings; ``None`` when turned off (a lifetime or a
    size of 0)."""
    global _semantic_results
    seconds, size = settings.studies_semantic_cache_seconds, settings.studies_semantic_cache_size
    if seconds <= 0 or size <= 0:
        return None
    with _semantic_results_lock:
        if _semantic_results is None:
            _semantic_results = LruCache(size, seconds)
        else:
            _semantic_results.max_entries, _semantic_results.ttl_seconds = size, seconds
        return _semantic_results


def forget_semantic_results() -> None:
    """Empty the semantic results: a study or an index was just written, deleted or recreated."""
    with _semantic_results_lock:
        if _semantic_results is not None:
            _semantic_results.clear()
