"""Search result caching to reduce duplicate Perplexity API calls."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from research_agent.core.models import SearchResponse
from research_agent.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class CacheEntry:
    """Metadata for a cached search result."""

    cache_key: str
    response: SearchResponse
    cached_at: datetime
    expires_at: datetime
    hits: int = 0

    def is_expired(self) -> bool:
        """Check if this entry has expired."""
        return datetime.now(timezone.utc) > self.expires_at


def compute_cache_key(
    query: str,
    language: str | None,
    country: str | None,
    strategy: str,
    max_results: int,
) -> str:
    """Compute deterministic cache key from search parameters.

    Normalizes query (lowercase, collapse whitespace) and includes all
    materially relevant parameters.
    """
    normalized_query = " ".join(query.lower().split())
    parts = [
        normalized_query,
        language or "",
        country or "",
        strategy,
        str(max_results),
    ]
    combined = "|".join(parts)
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()


class SearchResultCache:
    """In-memory search result cache.

    Caches successful SearchResponse objects to reduce provider API calls.
    Expired entries are removed on access; periodic cleanup not implemented for V1.
    """

    def __init__(self, max_entries: int = 1000, ttl_seconds: int = 3600):
        if max_entries < 10 or max_entries > 100000:
            raise ValueError("max_entries must be between 10 and 100000")
        if ttl_seconds < 60 or ttl_seconds > 86400:
            raise ValueError("ttl_seconds must be between 60 and 86400")

        self._max_entries = max_entries
        self._ttl = timedelta(seconds=ttl_seconds)
        self._entries: dict[str, CacheEntry] = {}
        self._hits = 0
        self._misses = 0

    def get(
        self,
        query: str,
        language: str | None,
        country: str | None,
        strategy: str,
        max_results: int,
    ) -> SearchResponse | None:
        """Retrieve cached result if available and not expired.

        Returns None if cache miss or entry is expired.
        """
        key = compute_cache_key(query, language, country, strategy, max_results)
        entry = self._entries.get(key)

        if entry is None:
            self._misses += 1
            log.debug("cache.miss", cache_key=key)
            return None

        if entry.is_expired():
            del self._entries[key]
            self._misses += 1
            log.debug("cache.expired", cache_key=key)
            return None

        self._hits += 1
        updated_entry = entry
        if entry.hits > 0:
            # Immutable dataclass, so create new one with updated hit count
            updated_entry = CacheEntry(
                cache_key=entry.cache_key,
                response=entry.response,
                cached_at=entry.cached_at,
                expires_at=entry.expires_at,
                hits=entry.hits + 1,
            )
            self._entries[key] = updated_entry

        log.debug("cache.hit", cache_key=key, total_hits=self._hits)
        return entry.response

    def put(self, query: str, language: str | None, country: str | None, strategy: str, max_results: int, response: SearchResponse) -> None:
        """Store a successful search response in cache.

        If cache is at max capacity, removes oldest (least recently cached) entry.
        """
        key = compute_cache_key(query, language, country, strategy, max_results)

        if key in self._entries:
            # Update expiry but preserve hit count
            existing = self._entries[key]
            self._entries[key] = CacheEntry(
                cache_key=key,
                response=response,
                cached_at=datetime.now(timezone.utc),
                expires_at=datetime.now(timezone.utc) + self._ttl,
                hits=existing.hits,
            )
            log.debug("cache.update", cache_key=key)
            return

        # Evict oldest entry if at capacity
        if len(self._entries) >= self._max_entries:
            oldest_key = min(self._entries.keys(), key=lambda k: self._entries[k].cached_at)
            del self._entries[oldest_key]
            log.info("cache.eviction", evicted_key=oldest_key, max_entries=self._max_entries)

        self._entries[key] = CacheEntry(
            cache_key=key,
            response=response,
            cached_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc) + self._ttl,
            hits=0,
        )
        log.info("cache.stored", cache_key=key, entries_count=len(self._entries))

    def invalidate(self, pattern: str | None = None) -> int:
        """Clear cache entries matching pattern, or all if pattern is None.

        Args:
            pattern: If provided, only delete keys containing this substring.
                     If None, clear all entries.

        Returns:
            Number of entries deleted
        """
        if pattern is None:
            count = len(self._entries)
            self._entries.clear()
            self._hits = 0
            self._misses = 0
            log.info("cache.invalidate_all", entries_deleted=count)
            return count

        keys_to_delete = [k for k in self._entries.keys() if pattern in k]
        for key in keys_to_delete:
            del self._entries[key]
        log.info("cache.invalidate_pattern", pattern=pattern, entries_deleted=len(keys_to_delete))
        return len(keys_to_delete)

    def get_stats(self) -> dict[str, object]:
        """Return cache performance statistics."""
        total_lookups = self._hits + self._misses
        hit_rate = (self._hits / total_lookups * 100) if total_lookups > 0 else 0.0

        return {
            "entries": len(self._entries),
            "max_entries": self._max_entries,
            "ttl_seconds": int(self._ttl.total_seconds()),
            "hits": self._hits,
            "misses": self._misses,
            "total_lookups": total_lookups,
            "hit_rate_percent": round(hit_rate, 2),
        }
