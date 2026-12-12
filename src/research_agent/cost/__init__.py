"""Cost tracking for search provider requests.

Tracks per-project usage of Perplexity API calls with cost attribution.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from research_agent.logging import get_logger

log = get_logger(__name__)


class CostStatus(StrEnum):
    """Status of cost calculation for a request."""

    CONFIRMED = "CONFIRMED"  # Actual provider billing confirmed
    ESTIMATED = "ESTIMATED"  # Calculated from verified pricing config
    UNKNOWN = "UNKNOWN"  # Cannot determine cost (insufficient provider metadata)
    FAILED = "FAILED"  # Request failed; no charge


@dataclass(frozen=True)
class UsageRecord:
    """Record of a single Perplexity API request."""

    timestamp: datetime
    project_id: str
    provider: str
    provider_request_id: str | None
    query_hash: str  # SHA-256 of normalized query (never full query)
    cost_status: CostStatus
    estimated_cost_usd: float | None = None
    actual_cost_usd: float | None = None
    success: bool = True
    cache_hit: bool = False


class CostTracker:
    """In-memory cost tracking for search requests.

    Tracks usage by project with configurable TTL. All storage is in-memory;
    records are lost on restart.
    """

    def __init__(self, ttl_hours: int = 24):
        if ttl_hours < 1 or ttl_hours > 720:
            raise ValueError("ttl_hours must be between 1 and 720")
        self._ttl = timedelta(hours=ttl_hours)
        self._records: list[UsageRecord] = []

    def record(
        self,
        project_id: str,
        provider: str,
        provider_request_id: str | None,
        query_hash: str,
        success: bool,
        cache_hit: bool = False,
        estimated_cost_usd: float | None = None,
    ) -> UsageRecord:
        """Record a search request.

        Args:
            project_id: Project identifier (e.g., "default", "tenant-123")
            provider: Provider name (e.g., "perplexity")
            provider_request_id: Request ID from provider (if available)
            query_hash: SHA-256 hash of normalized query
            success: Whether the request succeeded
            cache_hit: Whether this was a cache hit (not a provider call)
            estimated_cost_usd: Estimated cost in USD (if calculable)

        Returns:
            UsageRecord written to tracking
        """
        # Determine cost status
        if cache_hit:
            # Cache hits don't generate provider requests
            cost_status = CostStatus.UNKNOWN
        elif not success:
            cost_status = CostStatus.FAILED
        elif estimated_cost_usd is not None:
            cost_status = CostStatus.ESTIMATED
        else:
            cost_status = CostStatus.UNKNOWN

        record = UsageRecord(
            timestamp=datetime.now(timezone.utc),
            project_id=project_id,
            provider=provider,
            provider_request_id=provider_request_id,
            query_hash=query_hash,
            cost_status=cost_status,
            estimated_cost_usd=estimated_cost_usd,
            success=success,
            cache_hit=cache_hit,
        )
        self._records.append(record)
        log.info(
            "cost.record",
            project_id=project_id,
            provider=provider,
            query_hash=query_hash,
            cost_status=cost_status.value,
            cache_hit=cache_hit,
        )
        return record

    def get_project_summary(
        self, project_id: str, since: datetime | None = None
    ) -> dict[str, object]:
        """Get cost summary for a project.

        Args:
            project_id: Project ID to summarize
            since: If provided, only include records after this timestamp (UTC)

        Returns:
            Summary dict with counts and estimated costs
        """
        self._cleanup_expired()

        records = [
            r
            for r in self._records
            if r.project_id == project_id and (since is None or r.timestamp > since)
        ]

        total_requests = len(records)
        successful_requests = sum(1 for r in records if r.success)
        cache_hits = sum(1 for r in records if r.cache_hit)
        estimated_total = sum(
            r.estimated_cost_usd or 0.0 for r in records if r.cost_status == CostStatus.ESTIMATED
        )

        return {
            "project_id": project_id,
            "period_start": since.isoformat() if since else None,
            "total_requests": total_requests,
            "successful_requests": successful_requests,
            "failed_requests": total_requests - successful_requests,
            "cache_hits": cache_hits,
            "provider_calls": total_requests - cache_hits,
            "estimated_total_usd": round(estimated_total, 4),
        }

    def get_all_records(self, since: datetime | None = None) -> list[UsageRecord]:
        """Get all usage records (optionally filtered by time).

        Args:
            since: If provided, only return records after this timestamp (UTC)

        Returns:
            List of UsageRecords, oldest first
        """
        self._cleanup_expired()

        if since is None:
            return list(self._records)

        return [r for r in self._records if r.timestamp > since]

    def _cleanup_expired(self) -> None:
        """Remove records older than TTL (called before each query)."""
        cutoff = datetime.now(timezone.utc) - self._ttl
        original_count = len(self._records)
        self._records = [r for r in self._records if r.timestamp > cutoff]
        if len(self._records) < original_count:
            log.info(
                "cost.cleanup",
                records_removed=original_count - len(self._records),
                ttl_hours=self._ttl.total_seconds() / 3600,
            )
