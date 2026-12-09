"""The in-memory caches of the study search: query vectors and semantic results."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import numpy as np

from nada_ai.app.studies_schemas import StudyFilters
from nada_ai.search.backend.opensearch import search_cache
from nada_ai.search.backend.opensearch.embeddings import EmbeddingService
from nada_ai.search.backend.opensearch.search_cache import (
    LruCache,
    forget_semantic_results,
    semantic_results_cache,
)
from nada_ai.search.backend.opensearch.studies_search import hybrid, semantic
from nada_ai.settings import Settings
from tests.test_studies_search_semantic import _CROWDED, _bodies, _cluster, _job, _sids


def test_the_least_recently_used_entry_goes_first() -> None:
    cache: LruCache[int] = LruCache(2)
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a")[0] == 1  # "a" is now the most recently used
    cache.put("c", 3)
    assert cache.get("b") is None and cache.get("a")[0] == 1 and cache.get("c")[0] == 3


def test_an_entry_expires_after_its_lifetime() -> None:
    cache: LruCache[int] = LruCache(10, ttl_seconds=60)
    with patch("nada_ai.search.backend.opensearch.search_cache.time.monotonic", side_effect=[100.0, 130.0, 161.0]):
        cache.put("a", 1)
        assert cache.get("a") == (1, 30.0)
        assert cache.get("a") is None
    assert len(cache) == 0


def test_a_cache_of_size_zero_keeps_nothing() -> None:
    cache: LruCache[int] = LruCache(0)
    cache.put("a", 1)
    assert cache.get("a") is None


def _embedding_service(cache_size: int = 1024) -> tuple[EmbeddingService, MagicMock]:
    settings = Settings()
    settings.query_prompt, settings.query_prompt_name = None, None
    settings.embedding_query_cache_size = cache_size
    model = MagicMock()
    model.encode.side_effect = lambda texts, **_: np.array([[float(len(t)), 1.0] for t in texts])
    with patch("nada_ai.search.backend.opensearch.embeddings._load_model", return_value=model):
        return EmbeddingService(settings), model


def test_a_query_is_embedded_once() -> None:
    svc, model = _embedding_service()
    first = svc.encode_query("access to electricity")
    first[0] = -1.0  # a caller changing its vector does not change the cached one
    again = svc.encode_query("access to electricity")
    assert model.encode.call_count == 1 and again.tolist() == [21.0, 1.0]
    svc.encode_query("electricity access")
    assert model.encode.call_count == 2


def test_another_prompt_is_another_vector() -> None:
    svc, model = _embedding_service()
    svc.encode_query("poverty")
    svc.encode_query("poverty", query_prompt="Instruct: find datasets\nQuery: ")
    assert model.encode.call_count == 2


def test_the_query_vector_cache_can_be_turned_off() -> None:
    svc, model = _embedding_service(cache_size=0)
    svc.encode_query("poverty")
    svc.encode_query("poverty")
    assert model.encode.call_count == 2


def _settings(seconds: float = 60, size: int = 128) -> Settings:
    settings = Settings()
    settings.studies_semantic_cache_seconds, settings.studies_semantic_cache_size = seconds, size
    return settings


def test_the_semantic_results_cache_is_one_per_process_and_can_be_turned_off() -> None:
    assert semantic_results_cache(_settings()) is semantic_results_cache(_settings())
    assert semantic_results_cache(_settings(seconds=0)) is None
    assert semantic_results_cache(_settings(size=0)) is None


def test_another_tab_reuses_the_semantic_studies() -> None:
    cache = LruCache(10, 60)
    client = _cluster(**_CROWDED)
    every = asyncio.run(semantic(_job(client, semantic_cache=cache)))
    vector_searches = len(_bodies(client, "vector"))
    tab = asyncio.run(semantic(_job(client, semantic_cache=cache, filters=StudyFilters(types=["timeseries"]))))
    assert len(_bodies(client, "vector")) == vector_searches == 2  # the tab sent no vector search
    assert _sids(tab) == [20, 21] and tab.counts_by_type == every.counts_by_type
    assert tab.request_bodies[0]["semantic_results_cache"]["hit"] is True


def test_a_reused_result_is_not_changed_by_the_search_that_used_it() -> None:
    cache = LruCache(10, 60)
    head_client = _cluster(**_CROWDED, agree=[20])
    asyncio.run(hybrid(_job(head_client, semantic_cache=cache)))  # fusion marks hits, enrich fills idnos
    page = asyncio.run(semantic(_job(_cluster(**_CROWDED), semantic_cache=cache)))
    assert all(h["matched_by"] == ["semantic"] for h in page.hits)


def test_other_filters_or_another_query_search_again() -> None:
    cache = LruCache(10, 60)
    client = _cluster(**_CROWDED)
    asyncio.run(semantic(_job(client, semantic_cache=cache)))
    asyncio.run(semantic(_job(client, semantic_cache=cache, filters=StudyFilters(countries=[16]))))
    asyncio.run(semantic(_job(client, semantic_cache=cache, query="electricity")))
    assert len(_bodies(client, "vector")) == 6


def test_an_index_write_forgets_the_semantic_results() -> None:
    cache = semantic_results_cache(_settings())
    assert cache is search_cache._semantic_results
    cache.put("key", [])
    forget_semantic_results()
    assert cache.get("key") is None
