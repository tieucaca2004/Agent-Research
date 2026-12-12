"""Tests for request coalescing (duplicate prevention)."""

import asyncio
import pytest

from research_agent.dedup_requests import RequestCoalescer
from research_agent.core.models import SearchResponse, DedupedSearchResult, SearchResult, ProviderExecutionStatus


def _make_response(request_id, queries):
    """Helper to create SearchResponse."""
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
            provider="perplexity", status="SUCCESS", calls=1, succeeded=1, empty=0, failed=0,
            skipped=0, result_count=1, duration_ms=100, error_categories=[],
        )],
        total_hits=1,
        duplicate_count=0,
    )


@pytest.mark.asyncio
async def test_coalescer_single_request():
    """Test that a single request executes normally."""
    coalescer = RequestCoalescer()
    response = _make_response("req-123", ["test"])

    async def mock_provider():
        await asyncio.sleep(0.01)
        return response

    result = await coalescer.get_or_start(
        query="test", language=None, country=None, strategy="fallback",
        max_results=10, provider_callable=mock_provider,
    )

    assert result.request_id == "req-123"
    assert coalescer.get_in_flight_count() == 0


@pytest.mark.asyncio
async def test_coalescer_concurrent_duplicate_requests():
    """Test that concurrent identical requests are coalesced."""
    coalescer = RequestCoalescer()
    call_count = 0
    response = _make_response("req-123", ["test"])

    async def mock_provider():
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0.1)
        return response

    tasks = [
        coalescer.get_or_start(
            query="test", language=None, country=None, strategy="fallback",
            max_results=10, provider_callable=mock_provider,
        )
        for _ in range(5)
    ]

    results = await asyncio.gather(*tasks)

    assert len(results) == 5
    assert all(r.request_id == "req-123" for r in results)
    assert call_count == 1  # Provider called once
    assert coalescer.get_in_flight_count() == 0


@pytest.mark.asyncio
async def test_coalescer_handles_provider_error():
    """Test that coalescer properly propagates provider errors."""
    coalescer = RequestCoalescer()

    async def failing_provider():
        await asyncio.sleep(0.01)
        raise ValueError("Provider failed")

    with pytest.raises(ValueError, match="Provider failed"):
        await coalescer.get_or_start(
            query="test", language=None, country=None, strategy="fallback",
            max_results=10, provider_callable=failing_provider,
        )

    assert coalescer.get_in_flight_count() == 0
