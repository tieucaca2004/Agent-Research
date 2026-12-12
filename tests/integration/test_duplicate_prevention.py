"""Integration tests for duplicate prevention (request coalescing)."""

import asyncio
import pytest
import httpx
import respx

from research_agent.config import Settings
from research_agent.core.models import SearchOptions
from research_agent.pipeline.search import build_search_service


@pytest.mark.asyncio
async def test_concurrent_identical_requests_coalesced_to_one_provider_call():
    """Prove that 5 concurrent identical requests execute provider exactly once."""
    settings = Settings(
        perplexity_api_key="test-key",
        cache_enabled=False,  # Disable cache to test coalescing independently
        request_coalescing_enabled=True,
        cost_tracking_enabled=True,
    )

    service = build_search_service(settings, httpx.AsyncClient())

    perplexity_response = {
        "id": "req-coalesce-1",
        "results": [
            {
                "title": "Coalesced Result",
                "url": "https://example.com/coalesce",
                "snippet": "Result for coalescing test",
                "date": "2026-01-01",
            }
        ],
        "server_time": "2026-12-12T12:05:00Z",
    }

    provider_call_count = 0
    call_started_at = []

    async def track_calls(request):
        nonlocal provider_call_count
        if request.url.path == "/search":
            provider_call_count += 1
            call_started_at.append(asyncio.get_event_loop().time())
            await asyncio.sleep(0.1)  # Simulate network delay
        return httpx.Response(200, json=perplexity_response)

    async with respx.mock(base_url="https://api.perplexity.ai") as respx_mock:
        respx_mock.post("/search").mock(side_effect=track_calls)

        options = SearchOptions(max_results=10, timeout_s=15.0)

        # Launch 5 concurrent identical requests
        tasks = [
            service.search(["coalesce test"], options, project_id="test-project")
            for _ in range(5)
        ]
        results = await asyncio.gather(*tasks)

        # All 5 should get valid results
        assert len(results) == 5
        for run in results:
            assert len(run.hits) == 1
            assert run.hits[0].title == "Coalesced Result"

        # But provider should be called only ONCE
        assert provider_call_count == 1

        # Check cost: 1 provider call, not 5
        summary = service.cost_tracker.get_project_summary("test-project")
        assert summary["provider_calls"] == 1


@pytest.mark.asyncio
async def test_different_queries_bypass_coalescing():
    """Prove that different queries run independently (not coalesced)."""
    settings = Settings(
        perplexity_api_key="test-key",
        cache_enabled=False,
        request_coalescing_enabled=True,
        cost_tracking_enabled=True,
    )

    service = build_search_service(settings, httpx.AsyncClient())

    perplexity_response = {
        "id": "req-different",
        "results": [
            {
                "title": "Result",
                "url": "https://example.com/result",
                "snippet": "Result snippet",
                "date": "2026-01-01",
            }
        ],
        "server_time": "2026-12-12T12:06:00Z",
    }

    provider_call_count = 0

    async def track_calls(request):
        nonlocal provider_call_count
        if request.url.path == "/search":
            provider_call_count += 1
            await asyncio.sleep(0.05)
        return httpx.Response(200, json=perplexity_response)

    async with respx.mock(base_url="https://api.perplexity.ai") as respx_mock:
        respx_mock.post("/search").mock(side_effect=track_calls)

        options = SearchOptions(max_results=10, timeout_s=15.0)

        # Launch concurrent requests with DIFFERENT queries
        tasks = [
            service.search([f"query{i}"], options, project_id="test-project")
            for i in range(5)
        ]
        results = await asyncio.gather(*tasks)

        # All should return valid results
        assert len(results) == 5
        for run in results:
            assert len(run.hits) == 1

        # Provider should be called 5 times (different queries, no coalescing)
        assert provider_call_count == 5


@pytest.mark.asyncio
async def test_provider_error_propagates_to_all_waiters():
    """Prove that provider errors are propagated to all waiting callers."""
    settings = Settings(
        perplexity_api_key="test-key",
        cache_enabled=False,
        request_coalescing_enabled=True,
        cost_tracking_enabled=True,
    )

    service = build_search_service(settings, httpx.AsyncClient())

    async def error_response(request):
        if request.url.path == "/search":
            await asyncio.sleep(0.1)
            return httpx.Response(500, json={"error": "Internal Server Error"})
        return httpx.Response(200)

    async with respx.mock(base_url="https://api.perplexity.ai") as respx_mock:
        respx_mock.post("/search").mock(side_effect=error_response)

        options = SearchOptions(max_results=10, timeout_s=15.0)

        # Launch 5 concurrent requests that will all fail
        tasks = [
            service.search(["error test"], options, project_id="test-project")
            for _ in range(5)
        ]

        # All should raise errors
        results = await asyncio.gather(*tasks, return_exceptions=True)
        
        # All 5 results should be exceptions
        assert len(results) == 5
        for result in results:
            assert isinstance(result, Exception)


@pytest.mark.asyncio
async def test_coalescing_with_cache_hit():
    """Verify coalescing works correctly with caching enabled."""
    settings = Settings(
        perplexity_api_key="test-key",
        cache_enabled=True,
        cache_ttl_seconds=3600,
        request_coalescing_enabled=True,
        cost_tracking_enabled=True,
    )

    service = build_search_service(settings, httpx.AsyncClient())

    perplexity_response = {
        "id": "req-cache-coalesce",
        "results": [
            {
                "title": "Cached & Coalesced",
                "url": "https://example.com/cached",
                "snippet": "Cached result",
                "date": "2026-01-01",
            }
        ],
        "server_time": "2026-12-12T12:07:00Z",
    }

    provider_call_count = 0

    async def track_calls(request):
        nonlocal provider_call_count
        if request.url.path == "/search":
            provider_call_count += 1
        return httpx.Response(200, json=perplexity_response)

    async with respx.mock(base_url="https://api.perplexity.ai") as respx_mock:
        respx_mock.post("/search").mock(side_effect=track_calls)

        options = SearchOptions(max_results=10, timeout_s=15.0)

        # First: single call (hits provider, caches result)
        result1 = await service.search(["cache-coalesce test"], options, project_id="proj")
        assert len(result1.hits) == 1
        assert provider_call_count == 1

        # Second: 5 concurrent identical calls (all should hit cache, NOT provider)
        tasks = [
            service.search(["cache-coalesce test"], options, project_id="proj")
            for _ in range(5)
        ]
        results = await asyncio.gather(*tasks)

        # All should get valid results
        assert len(results) == 5
        for run in results:
            assert len(run.hits) == 1

        # Provider still called only 1 time (cache prevents it, not coalescing)
        assert provider_call_count == 1


@pytest.mark.asyncio
async def test_coalescing_disabled():
    """Verify that disabling coalescing allows duplicate provider calls."""
    settings = Settings(
        perplexity_api_key="test-key",
        cache_enabled=False,
        request_coalescing_enabled=False,  # Explicitly disable
        cost_tracking_enabled=True,
    )

    service = build_search_service(settings, httpx.AsyncClient())

    perplexity_response = {
        "id": "req-no-coalesce",
        "results": [
            {
                "title": "No Coalesce",
                "url": "https://example.com/no-coalesce",
                "snippet": "No coalescing",
                "date": "2026-01-01",
            }
        ],
        "server_time": "2026-12-12T12:08:00Z",
    }

    provider_call_count = 0

    async def track_calls(request):
        nonlocal provider_call_count
        if request.url.path == "/search":
            provider_call_count += 1
            await asyncio.sleep(0.1)
        return httpx.Response(200, json=perplexity_response)

    async with respx.mock(base_url="https://api.perplexity.ai") as respx_mock:
        respx_mock.post("/search").mock(side_effect=track_calls)

        options = SearchOptions(max_results=10, timeout_s=15.0)

        # Launch 5 concurrent identical requests
        tasks = [
            service.search(["no-coalesce test"], options, project_id="test-project")
            for _ in range(5)
        ]
        results = await asyncio.gather(*tasks)

        # All should get valid results
        assert len(results) == 5

        # Provider should be called 5 times (no coalescing)
        assert provider_call_count == 5
