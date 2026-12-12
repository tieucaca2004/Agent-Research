"""SearchService: runs a set of queries against the configured providers.

Depends only on the ``SearchProvider`` interface — adding a provider never changes this module.

Strategies:
- ``fallback`` (default): per query, providers are tried in priority order; the next one is
  used only if the previous one failed or returned zero results.
- ``fanout``: every provider is queried and results are merged.

Reliability:
- retryable errors (timeout, transport, 5xx, 429) are retried up to ``max_retries`` times
  with exponential backoff (``Retry-After`` honoured, capped);
- a per-run circuit breaker stops calling a provider after ``circuit_breaker_threshold``
  consecutive failed calls;
- one provider failing does not fail the run; only if *every* attempt failed and nothing
  was found is ``AllSearchProvidersFailedError`` raised.

Every provider call is recorded as a ``SearchAttempt`` (provenance + observability).

Timeouts: besides the HTTP client's per-operation timeout inside each adapter, every provider
try is bounded by ``options.timeout_s`` of wall-clock time at service level
(``ProviderTimeoutError``, category ``TIMEOUT``, retryable).

Observability: each run has a ``request_id`` bound to every log line; queries are logged
only as ``query_hash`` (SHA-256 prefix) + length, never verbatim.

``SearchRun.to_response()`` builds the ``SearchResponse`` with deterministic ordering:
hits sorted by (query order, provider priority, provider rank); the first hit per normalized
URL is canonical and every contributing provider/query is kept.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

import httpx
import structlog

from research_agent.config import Settings
from research_agent.core.errors import (
    AllSearchProvidersFailedError,
    NoSearchProviderConfiguredError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderTimeoutError,
)
from research_agent.core.models import (
    DedupedSearchResult,
    ProviderExecutionStatus,
    ProviderRunStatus,
    SearchOptions,
    SearchResponse,
    SearchResult,
)
from research_agent.cache import SearchResultCache
from research_agent.cost import CostTracker
from research_agent.dedup_requests import RequestCoalescer
from research_agent.logging import get_logger
from research_agent.providers.search.base import SearchProvider
from research_agent.providers.search.registry import build_search_providers

log = get_logger(__name__)

Sleep = Callable[[float], Awaitable[None]]
MAX_BACKOFF_S = 30.0

AttemptStatus = Literal["OK", "EMPTY", "FAILED", "SKIPPED_CIRCUIT_OPEN"]
Strategy = Literal["fallback", "fanout"]


def query_hash(query: str) -> str:
    """Stable, non-reversible identifier for logging a query without its text."""
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class SearchAttempt:
    provider: str
    query: str
    status: AttemptStatus
    result_count: int
    duration_ms: int
    tries: int
    error: dict[str, object] | None = None
    exception: ProviderError | None = field(default=None, repr=False, compare=False)
    coalesced: bool = False  # True if result was shared from another concurrent request


@dataclass
class SearchRun:
    hits: list[SearchResult] = field(default_factory=list)
    """Every normalized hit, including duplicates (full provenance)."""
    attempts: list[SearchAttempt] = field(default_factory=list)
    request_id: str = ""
    strategy: Strategy = "fallback"
    queries: list[str] = field(default_factory=list)
    """Cleaned queries in execution order."""
    providers: list[str] = field(default_factory=list)
    """Provider names in priority order."""

    @property
    def results(self) -> list[SearchResult]:
        """Hits unique by normalized URL; first occurrence (query order, then rank) wins."""
        seen: set[str] = set()
        unique: list[SearchResult] = []
        for hit in self.hits:
            if hit.url not in seen:
                seen.add(hit.url)
                unique.append(hit)
        return unique

    @property
    def duplicate_count(self) -> int:
        return len(self.hits) - len(self.results)

    @property
    def errors(self) -> list[dict[str, object]]:
        return [a.error for a in self.attempts if a.error is not None]

    def _order_key(self, index: int, hit: SearchResult) -> tuple[int, int, int, int]:
        q = self.queries.index(hit.query) if hit.query in self.queries else len(self.queries)
        p = (
            self.providers.index(hit.source)
            if hit.source in self.providers
            else len(self.providers)
        )
        return (q, p, hit.rank, index)

    def to_response(self) -> SearchResponse:
        ordered = [
            hit
            for _, hit in sorted(
                enumerate(self.hits), key=lambda pair: self._order_key(pair[0], pair[1])
            )
        ]
        groups: dict[str, list[SearchResult]] = {}
        for hit in ordered:
            groups.setdefault(hit.url, []).append(hit)
        results = [
            DedupedSearchResult(
                result=group[0],
                providers=_unique([h.source for h in group]),
                queries=_unique([h.query for h in group]),
                occurrences=len(group),
            )
            for group in groups.values()
        ]
        return SearchResponse(
            request_id=self.request_id,
            strategy=self.strategy,
            queries=list(self.queries),
            results=results,
            provider_statuses=[self._provider_status(name) for name in self.providers],
            total_hits=len(self.hits),
            duplicate_count=len(self.hits) - len(results),
        )

    def _provider_status(self, provider: str) -> ProviderExecutionStatus:
        attempts = [a for a in self.attempts if a.provider == provider]
        skipped = sum(1 for a in attempts if a.status == "SKIPPED_CIRCUIT_OPEN")
        succeeded = sum(1 for a in attempts if a.status == "OK")
        empty = sum(1 for a in attempts if a.status == "EMPTY")
        failed = sum(1 for a in attempts if a.status == "FAILED")
        calls = succeeded + empty + failed
        status: ProviderRunStatus
        if not attempts:
            status = "NOT_CALLED"
        elif calls == 0:
            status = "SKIPPED"
        elif failed == calls:
            status = "FAILED"
        elif failed:
            status = "PARTIAL"
        elif succeeded:
            status = "SUCCESS"
        else:
            status = "EMPTY"
        categories = sorted(
            {str(a.error.get("category")) for a in attempts if a.error and a.error.get("category")}
        )
        return ProviderExecutionStatus(
            provider=provider,
            status=status,
            calls=calls,
            succeeded=succeeded,
            empty=empty,
            failed=failed,
            skipped=skipped,
            result_count=sum(a.result_count for a in attempts),
            duration_ms=sum(a.duration_ms for a in attempts),
            error_categories=categories,
        )


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


class _CircuitBreaker:
    def __init__(self, threshold: int) -> None:
        self._threshold = threshold
        self._failures: dict[str, int] = {}

    def is_open(self, provider: str) -> bool:
        return self._failures.get(provider, 0) >= self._threshold

    def record(self, provider: str, *, success: bool) -> None:
        self._failures[provider] = 0 if success else self._failures.get(provider, 0) + 1


class SearchService:
    def __init__(
        self,
        providers: Sequence[SearchProvider],
        *,
        strategy: Strategy = "fallback",
        max_retries: int = 1,
        concurrency: int = 4,
        circuit_breaker_threshold: int = 3,
        base_backoff_s: float = 0.5,
        sleep: Sleep = asyncio.sleep,
        cache_enabled: bool = True,
        cache_ttl_seconds: int = 3600,
        cache_max_entries: int = 1000,
        cost_tracking_enabled: bool = True,
        cost_tracking_ttl_hours: int = 24,
        request_coalescing_enabled: bool = True,
        default_project_id: str = "default",
    ) -> None:
        if not providers:
            raise NoSearchProviderConfiguredError([])
        names = [p.name for p in providers]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate providers: {names}")
        self._providers = list(providers)
        self._strategy = strategy
        self._max_retries = max_retries
        self._concurrency = concurrency
        self._breaker_threshold = circuit_breaker_threshold
        self._base_backoff_s = base_backoff_s
        self._sleep = sleep
        self._default_project_id = default_project_id

        # Initialize cache (if enabled)
        self._cache = SearchResultCache(cache_max_entries, cache_ttl_seconds) if cache_enabled else None
        self._cache_enabled = cache_enabled

        # Initialize cost tracker (if enabled)
        self._cost_tracker = CostTracker(cost_tracking_ttl_hours) if cost_tracking_enabled else None
        self._cost_tracking_enabled = cost_tracking_enabled

        # Initialize request coalescer (if enabled)
        self._coalescer = RequestCoalescer() if request_coalescing_enabled else None
        self._coalescing_enabled = request_coalescing_enabled

    @property
    def cache(self) -> SearchResultCache | None:
        """Access to result cache (if enabled)."""
        return self._cache

    @property
    def cost_tracker(self) -> CostTracker | None:
        """Access to cost tracker (if enabled)."""
        return self._cost_tracker

    @property
    def coalescer(self) -> RequestCoalescer | None:
        """Access to request coalescer (if enabled)."""
        return self._coalescer

    @property
    def provider_names(self) -> list[str]:
        return [p.name for p in self._providers]

    async def search(
        self,
        queries: Sequence[str],
        options: SearchOptions,
        *,
        request_id: str | None = None,
        project_id: str | None = None,
    ) -> SearchRun:
        request_id = request_id or uuid.uuid4().hex
        project_id = project_id or self._default_project_id
        with structlog.contextvars.bound_contextvars(request_id=request_id, project_id=project_id):
            return await self._search(queries, options, request_id, project_id)

    async def _search(
        self, queries: Sequence[str], options: SearchOptions, request_id: str, project_id: str
    ) -> SearchRun:
        cleaned: list[str] = []
        for q in queries:
            q = " ".join(q.split())
            if q and q not in cleaned:
                cleaned.append(q)
        if not cleaned:
            raise ValueError("at least one non-empty query is required")

        breaker = _CircuitBreaker(self._breaker_threshold)
        semaphore = asyncio.Semaphore(self._concurrency)

        async def run_query(query: str) -> tuple[list[SearchResult], list[SearchAttempt]]:
            async with semaphore:
                # Try cache first (before strategy branching)
                if self._cache_enabled:
                    cached_response = self._cache.get(
                        query, options.language, options.country, self._strategy, options.max_results
                    )
                    if cached_response is not None:
                        # Cache hit: record in cost tracker as "cache hit"
                        if self._cost_tracking_enabled:
                            query_h = query_hash(query)
                            self._cost_tracker.record(
                                project_id=project_id,
                                provider="perplexity",  # Still attribute to Perplexity
                                provider_request_id=None,
                                query_hash=query_h,
                                success=True,
                                cache_hit=True,
                            )
                        log.info(
                            "search.cache_hit",
                            query_hash=query_hash(query),
                            strategy=self._strategy,
                        )
                        # Convert SearchResponse back to hits + attempts (synthetic for cache hits)
                        # Create a synthetic successful attempt for observability
                        synthetic_attempt = SearchAttempt(
                            provider="perplexity",
                            query=query,
                            status="OK",
                            result_count=len(cached_response.results),
                            duration_ms=0,  # Cache hit is instant
                            tries=1,
                        )
                        return [h.result for h in cached_response.results], [synthetic_attempt]

                # No cache hit: execute actual search strategy
                if self._strategy == "fanout":
                    return await self._fanout_with_tracking(query, options, breaker, project_id)
                return await self._fallback_with_tracking(query, options, breaker, project_id)

        per_query = await asyncio.gather(*(run_query(q) for q in cleaned))

        run = SearchRun(
            request_id=request_id,
            strategy=self._strategy,
            queries=cleaned,
            providers=self.provider_names,
        )
        for hits, attempts in per_query:
            run.hits.extend(hits)
            run.attempts.extend(attempts)

        if not run.hits and all(
            a.status in ("FAILED", "SKIPPED_CIRCUIT_OPEN") for a in run.attempts
        ):
            raise AllSearchProvidersFailedError(
                [a.exception for a in run.attempts if a.exception is not None]
            )
        log.info(
            "search.run_completed",
            queries=len(cleaned),
            hits=len(run.hits),
            unique=len(run.results),
            duplicates=run.duplicate_count,
            failed_attempts=sum(1 for a in run.attempts if a.status == "FAILED"),
        )
        return run

    async def _fallback(
        self, query: str, options: SearchOptions, breaker: _CircuitBreaker
    ) -> tuple[list[SearchResult], list[SearchAttempt]]:
        attempts: list[SearchAttempt] = []
        for provider in self._providers:
            hits, attempt = await self._call(provider, query, options, breaker)
            attempts.append(attempt)
            if hits:
                return hits, attempts
        return [], attempts

    async def _fallback_with_tracking(
        self, query: str, options: SearchOptions, breaker: _CircuitBreaker, project_id: str
    ) -> tuple[list[SearchResult], list[SearchAttempt]]:
        """Fallback strategy with cache storage and cost tracking."""
        hits, attempts = await self._fallback(query, options, breaker)

        # Record cost for successful attempts (but NOT for coalesced ones)
        if self._cost_tracking_enabled and hits:
            query_h = query_hash(query)
            for attempt in attempts:
                # Only record cost for actual provider calls, not shared/coalesced results
                if attempt.status in ("OK", "EMPTY") and not attempt.coalesced:
                    self._cost_tracker.record(
                        project_id=project_id,
                        provider=attempt.provider,
                        provider_request_id=None,  # Perplexity doesn't expose per-query IDs in this layer
                        query_hash=query_h,
                        success=(attempt.status == "OK"),
                        cache_hit=False,
                    )

        # Cache successful results
        if self._cache_enabled and hits:
            response = SearchRun(
                request_id="",  # Will be set by caller
                strategy=self._strategy,
                queries=[query],
                providers=self.provider_names,
                hits=hits,
                attempts=attempts,
            ).to_response()
            self._cache.put(query, options.language, options.country, self._strategy, options.max_results, response)
            log.info(
                "search.cache_stored",
                query_hash=query_hash(query),
                result_count=len(hits),
            )

        return hits, attempts

    async def _fanout(
        self, query: str, options: SearchOptions, breaker: _CircuitBreaker
    ) -> tuple[list[SearchResult], list[SearchAttempt]]:
        outcomes = await asyncio.gather(
            *(self._call(p, query, options, breaker) for p in self._providers)
        )
        hits = [h for provider_hits, _ in outcomes for h in provider_hits]
        return hits, [attempt for _, attempt in outcomes]

    async def _fanout_with_tracking(
        self, query: str, options: SearchOptions, breaker: _CircuitBreaker, project_id: str
    ) -> tuple[list[SearchResult], list[SearchAttempt]]:
        """Fanout strategy with cache storage and cost tracking."""
        hits, attempts = await self._fanout(query, options, breaker)

        # Record cost for all attempts (whether they succeeded or failed)
        # BUT NOT for coalesced ones (those don't incur provider charges)
        if self._cost_tracking_enabled:
            query_h = query_hash(query)
            for attempt in attempts:
                # Only record if not coalesced and not skipped by circuit breaker
                if attempt.status not in ("SKIPPED_CIRCUIT_OPEN",) and not attempt.coalesced:
                    self._cost_tracker.record(
                        project_id=project_id,
                        provider=attempt.provider,
                        provider_request_id=None,
                        query_hash=query_h,
                        success=(attempt.status == "OK"),
                        cache_hit=False,
                    )

        # Cache successful results
        if self._cache_enabled and hits:
            response = SearchRun(
                request_id="",
                strategy=self._strategy,
                queries=[query],
                providers=self.provider_names,
                hits=hits,
                attempts=attempts,
            ).to_response()
            self._cache.put(query, options.language, options.country, self._strategy, options.max_results, response)
            log.info(
                "search.cache_stored",
                query_hash=query_hash(query),
                result_count=len(hits),
            )

        return hits, attempts

    async def _call(
        self,
        provider: SearchProvider,
        query: str,
        options: SearchOptions,
        breaker: _CircuitBreaker,
    ) -> tuple[list[SearchResult], SearchAttempt]:
        # Coalescing works at the query+provider level
        # If coalescing is enabled and another call with the same provider+query is in-flight,
        # wait for and share its result instead of making a duplicate provider call
        if self._coalescing_enabled and self._coalescer is not None:
            coalesce_key = f"{provider.name}:{query_hash(query)}"
            
            # Initialize tracking dict if needed (once per service instance)
            if not hasattr(self, "_call_in_flight"):
                self._call_in_flight: dict[str, asyncio.Future] = {}
            
            # Check if request is already in-flight
            existing_future = self._call_in_flight.get(coalesce_key)
            
            if existing_future is not None and not existing_future.done():
                # Request is currently in-flight; wait for it
                try:
                    log.debug("coalescer.waiter", coalesce_key=coalesce_key, provider=provider.name)
                    hits, attempt = await existing_future
                    # Mark this result as coalesced (shared from another call)
                    coalesced_attempt = SearchAttempt(
                        provider=attempt.provider,
                        query=attempt.query,
                        status=attempt.status,
                        result_count=attempt.result_count,
                        duration_ms=attempt.duration_ms,
                        tries=attempt.tries,
                        error=attempt.error,
                        exception=attempt.exception,
                        coalesced=True,  # This result was shared
                    )
                    log.debug("coalescer.waiter_complete", coalesce_key=coalesce_key, provider=provider.name)
                    return hits, coalesced_attempt
                except asyncio.CancelledError:
                    log.debug("coalescer.waiter_cancelled", coalesce_key=coalesce_key)
                    raise
                except Exception as exc:
                    # In-flight call failed; this waiter also sees the error
                    log.debug("coalescer.waiter_error", coalesce_key=coalesce_key, error=type(exc).__name__)
                    raise
            
            elif existing_future is not None and existing_future.done():
                # Request completed; reuse result
                try:
                    log.debug("coalescer.reuse", coalesce_key=coalesce_key, provider=provider.name)
                    hits, attempt = existing_future.result()
                    # Mark this result as coalesced
                    coalesced_attempt = SearchAttempt(
                        provider=attempt.provider,
                        query=attempt.query,
                        status=attempt.status,
                        result_count=attempt.result_count,
                        duration_ms=attempt.duration_ms,
                        tries=attempt.tries,
                        error=attempt.error,
                        exception=attempt.exception,
                        coalesced=True,  # This result was shared
                    )
                    return hits, coalesced_attempt
                except Exception as exc:
                    log.debug("coalescer.reuse_error", coalesce_key=coalesce_key, error=type(exc).__name__)
                    # Fall through to execute new call
            
            # No in-flight request; start a new one
            future: asyncio.Future = asyncio.Future()
            self._call_in_flight[coalesce_key] = future
            
            try:
                log.debug("coalescer.start", coalesce_key=coalesce_key, provider=provider.name)
                result = await self._call_uncoalesced(provider, query, options, breaker)
                future.set_result(result)
                log.debug("coalescer.complete", coalesce_key=coalesce_key, provider=provider.name)
                return result
            except Exception as exc:
                future.set_exception(exc)
                log.warning("coalescer.failed", coalesce_key=coalesce_key, provider=provider.name, error=type(exc).__name__)
                raise
            finally:
                # Clean up: keep the future for a brief moment for waiters to retrieve
                # (They might be just about to call future.result())
                # In async context, the cleanup happens after all awaits complete
                self._call_in_flight.pop(coalesce_key, None)
        else:
            # Coalescing disabled; call directly
            return await self._call_uncoalesced(provider, query, options, breaker)

    async def _call_uncoalesced(
        self,
        provider: SearchProvider,
        query: str,
        options: SearchOptions,
        breaker: _CircuitBreaker,
    ) -> tuple[list[SearchResult], SearchAttempt]:
        """Execute provider call without coalescing (actual implementation)."""
        if breaker.is_open(provider.name):
            log.warning("search.circuit_open", provider=provider.name, query_hash=query_hash(query))
            return [], SearchAttempt(provider.name, query, "SKIPPED_CIRCUIT_OPEN", 0, 0, 0)

        started = time.monotonic()
        tries = 0
        while True:
            tries += 1
            try:
                hits = await self._bounded_search(provider, query, options)
            except ProviderError as exc:
                if exc.retryable and tries <= self._max_retries:
                    delay = self._backoff(tries, exc)
                    log.warning(
                        "search.retry",
                        provider=provider.name,
                        query_hash=query_hash(query),
                        error_code=exc.code,
                        error_category=exc.category,
                        attempt=tries,
                        delay_s=delay,
                    )
                    await self._sleep(delay)
                    continue
                breaker.record(provider.name, success=False)
                duration_ms = int((time.monotonic() - started) * 1000)
                log.warning(
                    "search.provider_failed",
                    provider=provider.name,
                    query_hash=query_hash(query),
                    duration_ms=duration_ms,
                    error=exc.to_dict(),
                )
                return [], SearchAttempt(
                    provider.name, query, "FAILED", 0, duration_ms, tries, exc.to_dict(), exc
                )
            breaker.record(provider.name, success=True)
            duration_ms = int((time.monotonic() - started) * 1000)
            status: AttemptStatus = "OK" if hits else "EMPTY"
            log.info(
                "search.provider_call",
                provider=provider.name,
                query_hash=query_hash(query),
                query_len=len(query),
                status=status,
                results=len(hits),
                duration_ms=duration_ms,
                tries=tries,
            )
            return hits, SearchAttempt(provider.name, query, status, len(hits), duration_ms, tries)

    @staticmethod
    async def _bounded_search(
        provider: SearchProvider, query: str, options: SearchOptions
    ) -> list[SearchResult]:
        try:
            async with asyncio.timeout(options.timeout_s):
                return await provider.search(query, options)
        except TimeoutError:
            raise ProviderTimeoutError(
                provider.name, f"service-level timeout after {options.timeout_s}s"
            ) from None

    def _backoff(self, tries: int, exc: ProviderError) -> float:
        if isinstance(exc, ProviderRateLimitedError) and exc.retry_after_s is not None:
            return min(exc.retry_after_s, MAX_BACKOFF_S)
        return min(self._base_backoff_s * (2.0 ** (tries - 1)), MAX_BACKOFF_S)


def build_search_service(settings: Settings, client: httpx.AsyncClient) -> SearchService:
    """Wire a ``SearchService`` from configuration.

    Raises ``NoSearchProviderConfiguredError`` (code ``REQUIRES_CONFIGURATION``) when no
    provider in ``SEARCH_PROVIDERS`` has its credentials set.
    """
    log.info("search.configuration", **settings.safe_summary())
    return SearchService(
        build_search_providers(settings, client),
        strategy=settings.search_strategy,
        max_retries=settings.search_max_retries,
        concurrency=settings.search_concurrency,
        circuit_breaker_threshold=settings.search_circuit_breaker_threshold,
        cache_enabled=settings.cache_enabled,
        cache_ttl_seconds=settings.cache_ttl_seconds,
        cache_max_entries=settings.cache_max_entries,
        cost_tracking_enabled=settings.cost_tracking_enabled,
        cost_tracking_ttl_hours=settings.cost_tracking_records_ttl_hours,
        request_coalescing_enabled=settings.request_coalescing_enabled,
        default_project_id=settings.default_project_id,
    )


def default_search_options(settings: Settings, **overrides: object) -> SearchOptions:
    return SearchOptions.model_validate(
        {
            "max_results": settings.search_max_results,
            "timeout_s": settings.search_timeout_s,
            **overrides,
        }
    )
