"""Tests for search result caching."""

from research_agent.cache import SearchResultCache, compute_cache_key
from research_agent.core.models import SearchResponse, DedupedSearchResult, SearchResult, ProviderExecutionStatus


def _make_response(request_id, queries):
    """Helper to create SearchResponse with required fields."""
    result = SearchResult(
        title="Test",
        url="https://example.com",
        original_url="https://example.com",
        snippet="Test snippet",
        source="perplexity",
        published_at=None,
        rank=1,
        query=queries[0] if queries else "test",
        metadata={},
    )
    return SearchResponse(
        request_id=request_id,
        strategy="fallback",
        queries=queries,
        results=[DedupedSearchResult(result=result, providers=["perplexity"], queries=queries, occurrences=1)],
        provider_statuses=[ProviderExecutionStatus(
            provider="perplexity",
            status="SUCCESS",
            calls=1,
            succeeded=1,
            empty=0,
            failed=0,
            skipped=0,
            result_count=1,
            duration_ms=100,
            error_categories=[],
        )],
        total_hits=1,
        duplicate_count=0,
    )


def test_compute_cache_key_deterministic():
    """Test that cache key is deterministic."""
    key1 = compute_cache_key(
        query="Machine Learning",
        language="en",
        country="US",
        strategy="fallback",
        max_results=10,
    )
    key2 = compute_cache_key(
        query="Machine Learning",
        language="en",
        country="US",
        strategy="fallback",
        max_results=10,
    )
    assert key1 == key2


def test_cache_put_and_get():
    """Test storing and retrieving from cache."""
    cache = SearchResultCache()
    response = _make_response("req-123", ["test"])

    cache.put(query="test", language="en", country="US", strategy="fallback", max_results=10, response=response)
    cached = cache.get(query="test", language="en", country="US", strategy="fallback", max_results=10)

    assert cached is not None
    assert cached.request_id == "req-123"
    stats = cache.get_stats()
    assert stats["hits"] == 1


def test_cache_miss():
    """Test cache miss."""
    cache = SearchResultCache()
    cached = cache.get(query="nonexistent", language="en", country="US", strategy="fallback", max_results=10)
    assert cached is None
    stats = cache.get_stats()
    assert stats["misses"] == 1


def test_cache_invalidation():
    """Test cache invalidation."""
    cache = SearchResultCache()
    response = _make_response("req-123", ["test"])
    cache.put(query="test", language=None, country=None, strategy="fallback", max_results=10, response=response)
    assert cache.get_stats()["entries"] == 1

    deleted = cache.invalidate()
    assert deleted == 1
    assert cache.get_stats()["entries"] == 0
