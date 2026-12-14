"""Daily category totals for an explicitly selected agent workspace.

Uses AW's shared transforms; overlapping sessions retain their own duration.
Only category totals leave this adapter, never model, task or session contents.
"""

from datetime import date, timedelta
import math

from aw_core import Event
from aw_transform import filter_period_intersect, merge_events_by_keys

from .aw_data import AWActivity, CategoryUsage, _build_timeperiod, _get_client, _select_bucket


def fetch_agent_activity(
    day: date, *, hostname: str, workspace: str, vocabulary_days: int = 0
) -> AWActivity:
    """Sum clipped session-seconds, not wall-clock time or human active time."""
    activity = AWActivity(
        start_date=day,
        end_date=day,
        hostname=hostname,
        time_basis="agent-session",
    )
    client = _get_client()
    if client is None:
        return activity
    try:
        buckets = client.get_buckets()
        bucket = _select_bucket(
            buckets, hostname, "app.agent.session", "agent session", activity.warnings
        )
        if bucket is None:
            return activity
        start, end = _build_timeperiod(day, day)
        events = client.get_events(bucket, start=start, end=end, limit=-1)
        period = Event(timestamp=start, duration=end - start, data={})
        clipped = []
        missing_workspace = False
        for event in events:
            if event.data.get("workspace") != workspace:
                if not event.data.get("workspace") and event.duration.total_seconds() > 0:
                    missing_workspace = True
                continue
            seconds = event.duration.total_seconds()
            if not math.isfinite(seconds) or seconds < 0:
                activity.warnings.append("Invalid agent-session duration")
                return activity
            # Clip separately: the two-list intersection transform assumes each
            # list is non-overlapping, while parallel sessions overlap by design.
            for clipped_event in filter_period_intersect([event], [period]):
                category = event.data.get("category")
                category = category.strip() if isinstance(category, str) else ""
                if category in {"", "unknown", "unclassified"}:
                    category = "Uncategorized"
                clipped.append(
                    Event(
                        timestamp=clipped_event.timestamp,
                        duration=clipped_event.duration,
                        data={"category": category},
                    )
                )
        if missing_workspace:
            activity.warnings.append("Session workspace missing; scope coverage is incomplete")
        totals = merge_events_by_keys(clipped, ["category"])
        activity.categories = [
            CategoryUsage([event.data["category"]], event.duration.total_seconds())
            for event in totals
        ]
        activity.total_active_seconds = sum(c.duration for c in activity.categories)
        activity.category_source = "agent category field (summed session time)"
        if vocabulary_days:
            vocabulary_start, _ = _build_timeperiod(day - timedelta(days=vocabulary_days - 1), day)
            history = client.get_events(bucket, start=vocabulary_start, end=end, limit=-1)
            activity.known_categories = sorted(
                {
                    (category.strip(),)
                    for event in history
                    if event.data.get("workspace") == workspace
                    and isinstance(category := event.data.get("category"), str)
                    and category.strip() not in {"", "unknown", "unclassified", "Uncategorized"}
                }
            )
        activity.available = True
    except Exception:
        activity.warnings.append("Agent-session source could not be read")
    return activity
