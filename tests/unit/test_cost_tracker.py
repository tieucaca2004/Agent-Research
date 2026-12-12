"""Tests for cost tracking module."""

import pytest
from datetime import datetime, timezone, timedelta

from research_agent.cost import CostTracker, CostStatus, UsageRecord


def test_cost_tracker_initialization():
    """Test tracker can be initialized with valid TTL."""
    tracker = CostTracker(ttl_hours=24)
    assert tracker is not None


def test_cost_tracker_invalid_ttl():
    """Test tracker rejects invalid TTL values."""
    with pytest.raises(ValueError):
        CostTracker(ttl_hours=0)
    with pytest.raises(ValueError):
        CostTracker(ttl_hours=1000)


def test_record_successful_request():
    """Test recording a successful provider request."""
    tracker = CostTracker()
    record = tracker.record(
        project_id="test-project",
        provider="perplexity",
        provider_request_id="req-123",
        query_hash="abc123def456",
        success=True,
        estimated_cost_usd=0.001,
    )

    assert record.project_id == "test-project"
    assert record.provider == "perplexity"
    assert record.provider_request_id == "req-123"
    assert record.success is True
    assert record.cache_hit is False
    assert record.cost_status == CostStatus.ESTIMATED


def test_record_failed_request():
    """Test recording a failed request (no cost)."""
    tracker = CostTracker()
    record = tracker.record(
        project_id="test-project",
        provider="perplexity",
        provider_request_id="req-456",
        query_hash="xyz789",
        success=False,
    )

    assert record.success is False
    assert record.cost_status == CostStatus.FAILED
    assert record.estimated_cost_usd is None


def test_record_cache_hit():
    """Test recording a cache hit (not a provider call)."""
    tracker = CostTracker()
    record = tracker.record(
        project_id="test-project",
        provider="perplexity",
        provider_request_id=None,
        query_hash="cache123",
        success=True,
        cache_hit=True,
    )

    assert record.cache_hit is True
    assert record.cost_status == CostStatus.UNKNOWN
    assert record.provider_request_id is None


def test_project_summary():
    """Test retrieving summary for a project."""
    tracker = CostTracker()

    # Record multiple requests
    tracker.record(
        project_id="proj-a",
        provider="perplexity",
        provider_request_id="req-1",
        query_hash="q1",
        success=True,
        estimated_cost_usd=0.001,
    )
    tracker.record(
        project_id="proj-a",
        provider="perplexity",
        provider_request_id="req-2",
        query_hash="q2",
        success=True,
        estimated_cost_usd=0.001,
    )
    tracker.record(
        project_id="proj-a",
        provider="perplexity",
        provider_request_id=None,
        query_hash="q3",
        success=True,
        cache_hit=True,
    )
    tracker.record(
        project_id="proj-a",
        provider="perplexity",
        provider_request_id="req-4",
        query_hash="q4",
        success=False,
    )
    tracker.record(
        project_id="proj-b",
        provider="perplexity",
        provider_request_id="req-5",
        query_hash="q5",
        success=True,
        estimated_cost_usd=0.002,
    )

    # Get summary for proj-a
    summary_a = tracker.get_project_summary("proj-a")
    assert summary_a["project_id"] == "proj-a"
    assert summary_a["total_requests"] == 4
    assert summary_a["successful_requests"] == 3
    assert summary_a["failed_requests"] == 1
    assert summary_a["cache_hits"] == 1
    assert summary_a["provider_calls"] == 3
    assert summary_a["estimated_total_usd"] == 0.002  # Only 2 successful with cost

    # Get summary for proj-b
    summary_b = tracker.get_project_summary("proj-b")
    assert summary_b["total_requests"] == 1
    assert summary_b["estimated_total_usd"] == 0.002


def test_get_all_records():
    """Test retrieving all records."""
    tracker = CostTracker()
    tracker.record(
        project_id="proj-a",
        provider="perplexity",
        provider_request_id="req-1",
        query_hash="q1",
        success=True,
    )
    tracker.record(
        project_id="proj-b",
        provider="perplexity",
        provider_request_id="req-2",
        query_hash="q2",
        success=True,
    )

    records = tracker.get_all_records()
    assert len(records) == 2
    assert records[0].project_id == "proj-a"
    assert records[1].project_id == "proj-b"


def test_ttl_cleanup():
    """Test that expired records are cleaned up."""
    tracker = CostTracker(ttl_hours=1)

    # Record a request
    tracker.record(
        project_id="proj-a",
        provider="perplexity",
        provider_request_id="req-1",
        query_hash="q1",
        success=True,
    )

    # Verify it's there
    records = tracker.get_all_records()
    assert len(records) == 1

    # Manually expire by modifying internal state (simulate time passing)
    # This is hacky but necessary for testing without mocking time
    if tracker._records:
        old_record = tracker._records[0]
        expired_record = UsageRecord(
            timestamp=datetime.now(timezone.utc) - timedelta(hours=2),
            project_id=old_record.project_id,
            provider=old_record.provider,
            provider_request_id=old_record.provider_request_id,
            query_hash=old_record.query_hash,
            cost_status=old_record.cost_status,
            estimated_cost_usd=old_record.estimated_cost_usd,
            success=old_record.success,
            cache_hit=old_record.cache_hit,
        )
        tracker._records[0] = expired_record

    # Cleanup should remove it
    records = tracker.get_all_records()
    assert len(records) == 0
