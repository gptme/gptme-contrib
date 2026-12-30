"""Once-per-account-week infeasibility escalation (fleet capacity planner phase 5).

An account is *infeasible* when the burn still needed to reach its linear
``end_target`` by the weekly reset exceeds what its consumers can physically
deliver.  At that point no amount of routing closes the gap, so the last-resort
consumer (the highest-rank one) escalates **once** per ``(account, reset_at)``
instead of re-deriving the same conclusion every sweep.

This module holds only the decision, the dedup key and the mail rendering --
pure functions, no I/O beyond the small marker-file helpers.  The caller owns
transport (``gptmail``) and the timer.

Design: ``knowledge/technical-designs/fleet-capacity-planner.md`` section 4.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

#: Weekly window, in hours. Matches ``WEEK_HOURS`` in the pacing math.
WEEK_HOURS = 7 * 24

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass(frozen=True)
class AccountWeek:
    """One account's pacing state at one point in its weekly window."""

    account: str
    reset_at: datetime
    used: float
    end_target: float
    needed_burn_per_hour: float
    achievable_burn_per_hour: float
    hours_left: float
    projected_stale: float = 0.0
    consumers: tuple[str, ...] = ()
    #: Who the account belongs to, when they also run sessions on it.
    owner: str = ""

    @property
    def gap(self) -> float:
        """Fraction of the week still to burn before the reset."""
        return max(0.0, self.end_target - self.used)

    @property
    def shortfall_per_hour(self) -> float:
        return max(0.0, self.needed_burn_per_hour - self.achievable_burn_per_hour)


def is_infeasible(needed_burn_per_hour: float, achievable_burn_per_hour: float) -> bool:
    """True when the required burn exceeds what consumers can deliver.

    Equality is *feasible*: a consumer running exactly at its measured full
    tilt still closes the gap, so escalating would be noise.
    """
    if needed_burn_per_hour <= 0.0:
        return False
    return needed_burn_per_hour > achievable_burn_per_hour


def _utc(reset_at: datetime) -> datetime:
    reset = reset_at
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=timezone.utc)
    return reset.astimezone(timezone.utc)


def _hour_bucket(reset_at: datetime) -> datetime:
    """Snap a scraped reset instant to the nearest hour.

    The instant is read from the provider's usage view and drifts by up to a
    minute between reads (2026-12-01: 15:59:59.839Z then 15:58:59.662Z).
    Rounding to the *nearest* hour keeps reads within half an hour of each
    other on one key. Flooring would not: the real reset is usually a round
    hour, so a read just before it (15:59:59) and one just after (16:00:01)
    would floor to different buckets and re-mail anyway.
    """
    reset = _utc(reset_at)
    if reset.minute >= 30:
        return reset.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return reset.replace(minute=0, second=0, microsecond=0)


def dedup_key(account: str, reset_at: datetime) -> str:
    """Stable identity for one infeasible account-week.

    Timezone-independent: the reset instant is normalized to UTC and snapped
    to the nearest hour, so two readers of the same reset collide as intended
    while a new week never does (weekly resets are days apart).

    The sanitized account name is only a readable prefix: sanitization is not
    injective (``team/a`` and ``team a`` both become ``team-a``), and two
    accounts sharing a reset instant would then share a marker, so the second
    one would never be escalated. A short hash of the raw account name keeps
    the key distinct without losing readability.
    """
    reset = _hour_bucket(reset_at)
    digest = hashlib.sha256(account.encode("utf-8")).hexdigest()[:8]
    return f"{_UNSAFE.sub('-', account)}.{digest}.{reset.strftime('%Y%m%dT%H')}Z"


def marker_path(state_dir: Path, account: str, reset_at: datetime) -> Path:
    """Marker file recording that this account-week was already escalated."""
    return Path(state_dir) / f"infeasible-mail.{dedup_key(account, reset_at)}.json"


def _marker_reset_at(path: Path) -> datetime | None:
    """Parse the reset instant out of a marker filename, if it carries one.

    Handles both the current hour-bucket form (``...T15Z``) and the legacy
    minute-precision form (``...T1558Z``) written before the hour bucket
    existed.
    """
    token = path.stem.split(".")[-1]
    # Hour form first: strptime reads "T15Z" as 01:05 under "%H%M".
    for fmt in ("%Y%m%dT%HZ", "%Y%m%dT%H%MZ"):
        try:
            return datetime.strptime(token, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def already_escalated(state_dir: Path, account: str, reset_at: datetime) -> bool:
    """True when this account-week already has a marker.

    A key-format change must not re-mail an account-week that was already
    escalated, so any marker for the same account whose reset instant is
    within two hours of this one counts. Reads of one reset instant differ by
    at most a minute; the next weekly reset is ~7 days away.
    """
    if marker_path(state_dir, account, reset_at).exists():
        return True
    digest = hashlib.sha256(account.encode("utf-8")).hexdigest()[:8]
    prefix = f"infeasible-mail.{_UNSAFE.sub('-', account)}.{digest}."
    bucket = _hour_bucket(reset_at)
    for candidate in Path(state_dir).glob(f"{prefix}*.json"):
        marked = _marker_reset_at(candidate)
        if marked is not None and abs(marked - bucket) < timedelta(hours=2):
            return True
    return False


def pending_escalations(rows: list[AccountWeek], state_dir: Path) -> list[AccountWeek]:
    """Infeasible account-weeks that have not been mailed yet."""
    return [
        row
        for row in rows
        if is_infeasible(row.needed_burn_per_hour, row.achievable_burn_per_hour)
        and not already_escalated(state_dir, row.account, row.reset_at)
    ]


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _per_hour(value: float) -> str:
    return f"{value * 100:.2f}%/h"


def render_mail(row: AccountWeek) -> tuple[str, str]:
    """Subject and body of the escalation mail for one account-week."""
    reset = row.reset_at
    if reset.tzinfo is None:
        reset = reset.replace(tzinfo=timezone.utc)
    reset_utc = reset.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%MZ")
    subject = (
        f"Claude account '{row.account}' cannot reach its weekly target "
        f"({_pct(row.used)} used, {_per_hour(row.shortfall_per_hour)} short)"
    )
    names = list(dict.fromkeys(filter(None, (row.owner, *row.consumers))))
    consumers = ", ".join(names) or "none recorded"
    options = [
        f"accept {_pct(row.projected_stale)} going stale this week",
        "move the account to a host that has work",
    ]
    if not (row.owner and set(row.consumers) - {row.owner}):
        options.insert(0, "add a consumer to this account")
    body = "\n".join(
        [
            f"Account: {row.account}",
            f"Reset:   {reset_utc} ({row.hours_left:.1f}h left)",
            "",
            f"Used:            {_pct(row.used)}",
            f"Linear target:   {_pct(row.end_target)}",
            f"Gap:             {_pct(row.gap)} of the week",
            f"Needed:          {_per_hour(row.needed_burn_per_hour)}",
            f"Achievable:      {_per_hour(row.achievable_burn_per_hour)}",
            f"Shortfall:       {_per_hour(row.shortfall_per_hour)}",
            f"Projected stale: {_pct(row.projected_stale)} at reset",
            f"Consumers asked: {consumers}",
            "",
            "Every consumer is already at full width for this account, so no",
            "routing change closes the gap. One concrete ask, pick one:",
            "",
            *(f"  {n}. {option}" for n, option in enumerate(options, 1)),
            "",
            "Sent once per account-week; this mail will not repeat before the reset.",
        ]
    )
    return subject, body
