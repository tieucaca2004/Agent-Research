"""Integration tests for cache and cost tracking integration."""

import pytest
import httpx
import respx

from research_agent.config import Settings
from research_agent.core.models import SearchOptions
from research_agent.pipeline.search import build_search_service


@pytest.mark.asyncio
async def test_cache_prevents_provider_call():
    """Prove that cached result prevents Perplexity API call."""
    # Setup: Real Perplexity provider with mock HTTP
    settings = Settings(
        perplexity_api_key="test-key",
        cache_enabled=True,
        cache_ttl_seconds=3600,
        cost_tracking_enabled=True,
    )

    service = build_search_service(settings, httpx.AsyncClient())

    # Mock Perplexity response
    perplexity_response = {
        "id": "req-123",
        "results": [
            {
                "title": "Test Article",
                "url": "https://example.com/test",
                "snippet": "Test snippet",
                "date": "2026-01-01",
            }
        ],
        "server_time": "2026-12-12T11:54:00Z",
    }

    call_count = 0

    async def track_calls(request):
        nonlocal call_count
        if request.url.path == "/search":
            call_count += 1
        return httpx.Response(200, json=perplexity_response)

    async with respx.mock(base_url="https://api.perplexity.ai") as respx_mock:
        respx_mock.post("/search").mock(side_effect=track_calls)

        options = SearchOptions(max_results=10, timeout_s=15.0)

        # First call: should hit Perplexity
        run1 = await service.search(["test query"], options, project_id="test-project")
        assert len(run1.hits) == 1
        assert call_count == 1  # Provider called once

        # Check cost was tracked
        summary = service.cost_tracker.get_project_summary("test-project")
        assert summary["provider_calls"] == 1
        assert summary["cache_hits"] == 0

        # Second call with IDENTICAL parameters: should hit cache
        run2 = await service.search(["test query"], options, project_id="test-project")
        assert len(run2.hits) == 1
        assert call_count == 1  # Still 1 — Perplexity NOT called again!

        # Check cost: cache hit recorded, provider NOT charged
        summary = service.cost_tracker.get_project_summary("test-project")
        assert summary["provider_calls"] == 1  # Still 1
        assert summary["cache_hits"] == 1  # Now 1 cache hit

        # Different query: should call Perplexity again
        run3 = await service.search(["different query"], options, project_id="test-project")
        assert call_count == 2  # Provider called for different query


@pytest.mark.asyncio
async def test_project_attribution_independent():
    """Prove that different projects are tracked separately."""
    settings = Settings(
        perplexity_api_key="test-key",
        cache_enabled=False,  # Disable cache to test project tracking independently
        cost_tracking_enabled=True,
    )

    service = build_search_service(settings, httpx.AsyncClient())

    perplexity_response = {
        "id": "req-789",
        "results": [
            {
                "title": "Project Test",
                "url": "https://example.com/test3",
                "snippet": "Project snippet",
                "date": "2026-01-03",
            }
        ],
        "server_time": "2026-12-12T11:54:02Z",
    }

    async with respx.mock(base_url="https://api.perplexity.ai") as respx_mock:
        respx_mock.post("/search").mock(return_value=httpx.Response(200, json=perplexity_response))

        options = SearchOptions(max_results=10, timeout_s=15.0)

        # Request from project-a
        await service.search(["query"], options, project_id="project-a")

        # Same query from project-b (cache disabled, so provider called again)
        await service.search(["query"], options, project_id="project-b")

        # Check cost tracking per project
        summary_a = service.cost_tracker.get_project_summary("project-a")
        summary_b = service.cost_tracker.get_project_summary("project-b")

        # Both projects should have their own records (since cache is disabled)
        assert summary_a["provider_calls"] >= 1
        assert summary_b["provider_calls"] >= 1
        assert summary_a["project_id"] == "project-a"
        assert summary_b["project_id"] == "project-b"
