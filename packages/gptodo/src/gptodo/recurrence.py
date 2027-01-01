"""Recurrence rules: what a ``recur:`` value means and when the next cycle starts."""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta

# Calendar words repeat on a schedule; "Nd"/"Nh" count from completion. The
# timedelta is the nominal length only: advance_wait() steps real calendar dates.
_CALENDAR_RECUR = {
    "weekly": timedelta(days=7),
    "monthly": timedelta(days=30),
    "yearly": timedelta(days=365),
}


def parse_recur_interval(recur: str) -> timedelta | None:
    """Parse a recur: field value into a timedelta (or None for unsupported formats).

    Supported formats:
    - "Nd"  / "Nh" — N days / N hours
    - "weekly", "monthly", "yearly" — nominal length (7, 30, 365 days); the next
      date follows the calendar, see advance_wait()
    - cron expressions are accepted as a string but return None (not yet computed here)
    """
    if not recur:
        return None
    recur = recur.strip().lower()
    if recur in _CALENDAR_RECUR:
        return _CALENDAR_RECUR[recur]
    m = re.fullmatch(r"(\d+)d", recur)
    if m:
        return timedelta(days=int(m.group(1)))
    m = re.fullmatch(r"(\d+)h", recur)
    if m:
        return timedelta(hours=int(m.group(1)))
    return None  # cron or unrecognised — caller decides


def resets_on_done(recur: object) -> bool:
    """Whether marking a task with this ``recur`` done resets it to waiting.

    The one predicate for both the reset in ``mutate_task`` and the done gates
    that exempt a resetting task. A cron or malformed recur parses to None, so
    the task stays in done and is gated like any other.
    """
    return bool(recur) and parse_recur_interval(str(recur)) is not None


def is_cron_recur_expression(recur: str) -> bool:
    """Return True for cron-like recur: strings we accept but do not yet compute.

    We intentionally keep this permissive: any 5- or 6-field whitespace-separated
    spec counts as cron-like so validation matches the documented contract.
    """
    if not recur:
        return False
    parts = recur.strip().split()
    return len(parts) in (5, 6) and all(parts)


def is_valid_recur_value(recur: str) -> bool:
    """Return True when recur: is either directly supported or cron-like."""
    if not recur:
        return False
    return parse_recur_interval(recur) is not None or is_cron_recur_expression(recur)


def _next_on_schedule(anchor: date, recur: str, closed: date) -> date:
    """First day of a calendar recurrence that is later than ``anchor`` and ``closed``.

    Every candidate is counted from ``anchor``, so a cycle closed late keeps its
    weekday or day of month, and missed cycles are skipped rather than queued up.
    A day that a month lacks falls on that month's last day.
    """
    step = 1
    while True:
        if recur == "weekly":
            candidate = anchor + timedelta(days=7 * step)
        else:
            months = anchor.month - 1 + step * (12 if recur == "yearly" else 1)
            year, month = anchor.year + months // 12, months % 12 + 1
            last_day = calendar.monthrange(year, month)[1]
            candidate = anchor.replace(year=year, month=month, day=min(anchor.day, last_day))
        if candidate > closed:
            return candidate
        step += 1


def advance_wait(
    current_wait: date | datetime | None, recur: str, *, now: datetime | None = None
) -> date | datetime:
    """Compute the next wait: value after completing a recurring task.

    Calendar words ("weekly", "monthly", "yearly") follow the schedule set by
    current_wait, however late the cycle was closed: the next date keeps its
    weekday, day of month or date. Without a current_wait the schedule starts today.

    Intervals ("Nd", "Nh") count from completion. Their behaviour depends on the
    wait type and the interval:
    - Sub-day intervals (e.g. "12h", "6h"): always return a datetime with exact
      precision, regardless of current_wait type. date-only can't represent sub-day.
    - Day+ intervals with a datetime current_wait: return datetime, preserving precision.
    - Day+ intervals with a date or None current_wait: return date (simpler, no TZ issues).
    - Lapsed tasks (current_wait in the past) re-schedule from now, not the stale date.
    """
    interval = parse_recur_interval(recur)
    word = recur.strip().lower()

    if isinstance(current_wait, datetime):
        # Match tz-awareness to avoid TypeError when current_wait is tz-aware
        if now is None:
            now = datetime.now(tz=current_wait.tzinfo)
        elif current_wait.tzinfo is None:
            # Naive wait datetimes use local wall-clock time throughout gptodo.
            # Convert an injected aware instant before dropping tzinfo so a UTC
            # clock does not shift sub-day recurrence gates on non-UTC hosts.
            now = now.astimezone().replace(tzinfo=None)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=current_wait.tzinfo)
        else:
            now = now.astimezone(current_wait.tzinfo)
        if word in _CALENDAR_RECUR:
            # Whole days, as for a date-only wait: closing an overdue cycle must
            # not bring the task back later the same day.
            day = _next_on_schedule(current_wait.date(), word, now.date())
            return datetime.combine(day, current_wait.timetz())
        base = now if current_wait < now else current_wait
        return (now + timedelta(days=7)) if interval is None else (base + interval)

    # Date-only or None path
    if now is None:
        now = datetime.now()
        today = date.today()
    else:
        # Legacy date-only recurrence uses local naive datetime for sub-day
        # waits. Preserve that encoding while sharing the supplied instant.
        if now.tzinfo is not None:
            now = now.astimezone().replace(tzinfo=None)
        today = now.date()
    if interval is None:
        return today + timedelta(days=7)
    if word in _CALENDAR_RECUR:
        return _next_on_schedule(current_wait or today, word, today)
    # Sub-day interval: date arithmetic silently drops hours; return datetime instead
    if interval.days == 0:
        return now + interval
    date_base = max(current_wait or today, today)
    return date_base + timedelta(days=interval.days)
