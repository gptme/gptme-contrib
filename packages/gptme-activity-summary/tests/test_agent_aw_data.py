"""Agent time keeps concurrency, date clipping and workspace scope explicit."""

from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

from aw_core import Event
import pytest

from gptme_activity_summary import agent_aw_data

DAY = date(2026, 12, 6)
START = datetime(2026, 12, 6, tzinfo=timezone.utc)
BUCKETS = {"sessions": {"type": "app.agent.session", "hostname": "synthetic"}}


def event(category="code", workspace="fixture", *, start=START, seconds=3600):
    return Event(
        timestamp=start,
        duration=timedelta(seconds=seconds),
        data={"category": category, "workspace": workspace},
    )


def test_scope_clip_sum_and_preserve_parallel_sessions(monkeypatch):
    client = Mock()
    client.get_buckets.return_value = BUCKETS
    client.get_events.return_value = [
        event(start=START - timedelta(hours=1), seconds=7200),
        event(start=START + timedelta(hours=23), seconds=7200),
        event("research", seconds=1800),
        event("code", workspace="other", seconds=10000),
        event(None, seconds=300),
        event("", seconds=300),
    ]
    monkeypatch.setattr(agent_aw_data, "_get_client", lambda: client)
    activity = agent_aw_data.fetch_agent_activity(DAY, hostname="synthetic", workspace="fixture")
    assert activity.available
    assert activity.time_basis == "agent-session"
    assert activity.total_active_seconds == 9600
    assert {c.name: c.duration for c in activity.categories} == {
        "code": 7200,
        "research": 1800,
        "Uncategorized": 600,
    }
    client.get_events.assert_called_once_with(
        "sessions",
        start=START,
        end=START + timedelta(days=1),
        limit=-1,
    )


def test_parallel_sessions_that_all_cross_day_end_are_all_counted(monkeypatch):
    client = Mock()
    client.get_buckets.return_value = BUCKETS
    client.get_events.return_value = [
        event(start=START + timedelta(hours=23), seconds=7200),
        event(start=START + timedelta(hours=23, minutes=30), seconds=7200),
    ]
    monkeypatch.setattr(agent_aw_data, "_get_client", lambda: client)
    activity = agent_aw_data.fetch_agent_activity(DAY, hostname="synthetic", workspace="fixture")
    assert activity.total_active_seconds == 5400


@pytest.mark.parametrize("buckets", [{}, {**BUCKETS, "other": BUCKETS["sessions"]}])
def test_missing_or_ambiguous_source_is_unavailable(monkeypatch, buckets):
    client = Mock()
    client.get_buckets.return_value = buckets
    monkeypatch.setattr(agent_aw_data, "_get_client", lambda: client)
    activity = agent_aw_data.fetch_agent_activity(DAY, hostname="synthetic", workspace="fixture")
    assert not activity.available
    assert activity.warnings
    client.get_events.assert_not_called()


def test_unreachable_and_missing_workspace_are_not_clean_observations(monkeypatch):
    client = Mock()
    client.get_buckets.side_effect = OSError("offline")
    monkeypatch.setattr(agent_aw_data, "_get_client", lambda: client)
    activity = agent_aw_data.fetch_agent_activity(DAY, hostname="synthetic", workspace="fixture")
    assert not activity.available
    client.get_buckets.side_effect = None
    client.get_buckets.return_value = BUCKETS
    client.get_events.return_value = [event(), event(workspace=None)]
    activity = agent_aw_data.fetch_agent_activity(DAY, hostname="synthetic", workspace="fixture")
    assert activity.warnings


def test_many_unscoped_sessions_produce_one_coverage_warning(monkeypatch):
    client = Mock()
    client.get_buckets.return_value = BUCKETS
    client.get_events.return_value = [event(), *[event(workspace=None) for _ in range(500)]]
    monkeypatch.setattr(agent_aw_data, "_get_client", lambda: client)
    activity = agent_aw_data.fetch_agent_activity(DAY, hostname="synthetic", workspace="fixture")
    assert activity.total_active_seconds == 3600
    assert len(activity.warnings) == 1
    assert "workspace missing" in activity.warnings[0]


def test_vocabulary_lookback_is_workspace_scoped_and_not_daily_time(monkeypatch):
    client = Mock()
    client.get_buckets.return_value = BUCKETS
    client.get_events.side_effect = [
        [event("maintenance")],
        [event("code"), event("research"), event("foreign", workspace="other"), event(None)],
    ]
    monkeypatch.setattr(agent_aw_data, "_get_client", lambda: client)
    activity = agent_aw_data.fetch_agent_activity(
        DAY, hostname="synthetic", workspace="fixture", vocabulary_days=30
    )
    assert activity.available
    assert activity.known_categories == [("code",), ("research",)]
    assert activity.total_active_seconds == 3600
    assert [category.name for category in activity.categories] == ["maintenance"]
    assert client.get_events.call_args.kwargs == {
        "start": START - timedelta(days=29),
        "end": START + timedelta(days=1),
        "limit": -1,
    }


def test_failed_vocabulary_read_does_not_claim_known_categories(monkeypatch):
    client = Mock()
    client.get_buckets.return_value = BUCKETS
    client.get_events.side_effect = [[event()], RuntimeError("unavailable")]
    monkeypatch.setattr(agent_aw_data, "_get_client", lambda: client)
    activity = agent_aw_data.fetch_agent_activity(
        DAY, hostname="synthetic", workspace="fixture", vocabulary_days=30
    )
    assert not activity.available
    assert activity.known_categories is None
