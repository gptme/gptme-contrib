"""Recurrence rules: what a ``recur:`` value means and when the next cycle starts.

An interval ("7d", "12h") counts from completion. A schedule ("yearly 12-27", or a
cron expression) keeps to the calendar, however late a cycle is closed.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from importlib.util import find_spec

# Five fields, or six with seconds first. Only the last three, for the day, may have letters.
_CRON_SHAPE = re.compile(r"([\d*/,-]+\s+){2,3}\S+\s+\S+\s+\S+")
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

RECUR_HELP = (
    "Use 7d, 24h, weekly or monthly to count from completion; 'weekly mon', 'monthly 5', "
    "'monthly last', 'yearly 12-27' or a cron expression like '0 9 * * 1' for fixed days"
)


def parse_recur_interval(recur: str) -> timedelta | None:
    """Parse a recur: field value into a timedelta (or None for unsupported formats).

    Supported formats:
    - "Nd"  / "Nh" — N days / N hours
    - "weekly" — 7 days
    - "monthly" — 30 days (calendar-approximate)
    - schedules (see schedule_to_cron) have no fixed length and return None
    """
    if not recur:
        return None
    recur = recur.strip().lower()
    if recur == "weekly":
        return timedelta(days=7)
    if recur == "monthly":
        return timedelta(days=30)
    # Five digits is 273 years in days. More could pass the last date Python has.
    m = re.fullmatch(r"(\d{1,5})d", recur)
    if m:
        return timedelta(days=int(m.group(1)))
    m = re.fullmatch(r"(\d{1,5})h", recur)
    if m:
        return timedelta(hours=int(m.group(1)))
    return None  # a schedule or unrecognised: caller decides


def schedule_to_cron(recur: str) -> str | None:
    """Cron expression for a schedule, or None when ``recur`` is not one.

    A schedule names its own days, so a cycle closed late or snoozed does not move it:
    - "weekly mon"
    - "monthly 5" (1 to 28) or "monthly last"
    - "yearly 12-27"
    - a cron expression, for everything else
    """
    match recur.strip().lower().split():
        case ["weekly", day] if day in _WEEKDAYS:
            return f"0 0 * * {day}"
        case ["monthly", "last"]:
            return "0 0 L * *"
        # Cron skips the months that lack a 29th to 31st, so those are refused.
        case ["monthly", day] if re.fullmatch(r"0?[1-9]|1\d|2[0-8]", day):
            return f"0 0 {int(day)} * *"
        case ["yearly", day] if re.fullmatch(r"\d{1,2}-\d{1,2}", day):
            month, day_of_month = map(int, day.split("-"))
            try:
                date(2001, month, day_of_month)  # not a leap year: refuses 02-29
            except ValueError:
                return None
            return f"0 0 {day_of_month} {month} *"
    return recur.strip() if is_cron_recur_expression(recur) else None


def is_cron_recur_expression(recur: str) -> bool:
    """Return True for a cron expression that matches some date."""
    if not recur or not _CRON_SHAPE.fullmatch(recur.strip()):
        return False
    try:
        return _next_cron_time(recur.strip(), datetime(2000, 1, 1)) is not None
    except ImportError:
        return True  # Loading tasks must work without cronsim; only closing this one fails.


def recur_was_checked(recur: object) -> bool:
    """False for a cron expression that counts as valid only because cronsim is missing."""
    if not recur or not _CRON_SHAPE.fullmatch(str(recur).strip()):
        return True
    return find_spec("cronsim") is not None


def is_valid_recur_value(recur: str) -> bool:
    """Return True when gptodo can compute the next cycle of ``recur``."""
    if not recur:
        return False
    return parse_recur_interval(recur) is not None or schedule_to_cron(recur) is not None


def resets_on_done(recur: object) -> bool:
    """Whether marking a task with this ``recur`` done resets it to waiting.

    The one predicate for both the reset in ``mutate_task`` and the done gates
    that exempt a resetting task. With a malformed recur the task stays in done
    and is gated like any other.
    """
    return bool(recur) and is_valid_recur_value(str(recur))


def _next_cron_time(cron: str, after: datetime) -> datetime | None:
    """First time ``cron`` fires after ``after``; None if it is malformed or never does."""
    # Imported on use: hooks and scripts that run gptodo from source list their own
    # packages, and without cronsim only closing a task with a schedule should fail.
    from cronsim import CronSim, CronSimError

    try:
        fires: datetime = next(CronSim(cron, after))
    except (CronSimError, StopIteration):
        return None
    return fires


def _next_on_schedule(
    current_wait: date | datetime | None, cron: str, now: datetime
) -> date | datetime:
    """First time ``cron`` fires, in local time, after both ``now`` and ``current_wait``.

    A plain date in ``current_wait`` is that whole day. It is also the result for a rule
    that only fires at midnight.
    """

    def local(moment: datetime) -> datetime:
        return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment

    after = local(now)
    if isinstance(current_wait, datetime):
        after = max(after, local(current_wait))
    elif current_wait is not None:
        after = max(after, datetime.combine(current_wait, time.max))
    fires = _next_cron_time(cron, after)
    if fires is None:
        raise ValueError(f"{cron!r} never fires after {after}")
    only_at_midnight = not "".join(cron.split()[:-3]).strip("0")  # the fields before the day
    return fires.date() if only_at_midnight else fires.astimezone()


def advance_wait(
    current_wait: date | datetime | None, recur: str, *, now: datetime | None = None
) -> date | datetime:
    """Compute the next wait: value after completing a recurring task.

    A schedule gives the first time it fires after completion, so missed cycles are
    skipped. See schedule_to_cron().

    An interval counts from completion. Its behaviour depends on the wait type and
    the interval:
    - Sub-day intervals (e.g. "12h", "6h"): always return a datetime with exact
      precision, regardless of current_wait type. date-only can't represent sub-day.
    - Day+ intervals with a datetime current_wait: return datetime, preserving precision.
    - Day+ intervals with a date or None current_wait: return date (simpler, no TZ issues).
    - Lapsed tasks (current_wait in the past) re-schedule from now, not the stale date.
    """
    cron = schedule_to_cron(recur)
    if cron is not None:
        return _next_on_schedule(current_wait, cron, now or datetime.now())

    interval = parse_recur_interval(recur)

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
    # Sub-day interval: date arithmetic silently drops hours; return datetime instead
    if interval.days == 0:
        return now + interval
    date_base = max(current_wait or today, today)
    return date_base + timedelta(days=interval.days)
