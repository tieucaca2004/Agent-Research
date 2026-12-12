"""Request coalescing to prevent concurrent duplicate API calls.

When multiple callers request the same search parameters simultaneously,
only one provider call is made; all callers wait for and share the result.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

from research_agent.cache import compute_cache_key
from research_agent.core.models import SearchResponse
from research_agent.logging import get_logger

log = get_logger(__name__)


@dataclass
class InFlightRequest:
    """Tracks an in-flight provider request and its waiters."""

    cache_key: str
    future: asyncio.Future[SearchResponse]
    started_at: datetime


class RequestCoalescer:
    """Coalesce concurrent identical search requests.

    When identical requests arrive while one is in-flight, subsequent
    callers wait for and share the result instead of making duplicate
    provider calls.

    Thread-safe (async-safe): uses asyncio primitives only.
    """

    def __init__(self):
        self._in_flight: dict[str, InFlightRequest] = {}

    async def get_or_start(
        self,
        query: str,
        language: str | None,
        country: str | None,
        strategy: str,
        max_results: int,
        provider_callable,
    ) -> SearchResponse:
        """Get a cached in-flight result or start a new provider request.

        Args:
            query: Search query
            language: Language filter
            country: Country filter
            strategy: Search strategy (fallback/fanout)
            max_results: Max results to return
            provider_callable: Async callable that executes the actual provider request

        Returns:
            SearchResponse (either from active in-flight request or fresh call)

        Raises:
            Whatever provider_callable raises
        """
        key = compute_cache_key(query, language, country, strategy, max_results)

        # Check if request is already in-flight
        in_flight = self._in_flight.get(key)
        if in_flight is not None:
            log.debug("coalescer.waiter", cache_key=key)
            try:
                # Wait for the in-flight request to complete
                result = await asyncio.wait_for(in_flight.future, timeout=None)
                log.debug("coalescer.waiter_complete", cache_key=key)
                return result
            except asyncio.CancelledError:
                # Waiter was cancelled; remove stale entry if the creator also cancelled
                if in_flight.future.done() and in_flight.future.cancelled():
                    self._in_flight.pop(key, None)
                raise

        # Start new request
        future: asyncio.Future[SearchResponse] = asyncio.Future()
        self._in_flight[key] = InFlightRequest(
            cache_key=key,
            future=future,
            started_at=datetime.now(timezone.utc),
        )

        try:
            log.debug("coalescer.start", cache_key=key)
            result = await provider_callable()
            future.set_result(result)
            log.debug("coalescer.complete", cache_key=key)
            return result
        except Exception as exc:
            future.set_exception(exc)
            log.error("coalescer.failed", cache_key=key, error_type=type(exc).__name__)
            raise
        finally:
            # Clean up in-flight tracking
            self._in_flight.pop(key, None)

    def clear_on_error(self, cache_key: str) -> None:
        """Manually clear an in-flight entry (e.g., on timeout/cancellation).

        This should only be called if get_or_start() did not clean up properly.
        """
        if cache_key in self._in_flight:
            in_flight = self._in_flight.pop(cache_key)
            if not in_flight.future.done():
                in_flight.future.cancel()
            log.warning("coalescer.manual_cleanup", cache_key=cache_key)

    def get_in_flight_count(self) -> int:
        """Return number of currently in-flight requests."""
        return len(self._in_flight)
