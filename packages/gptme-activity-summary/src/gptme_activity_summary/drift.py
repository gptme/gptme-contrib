"""Compare explicit intentions with daily AW category totals, without inference.

This produces candidate questions, not notifications or productivity verdicts.
A caller owns delivery, feedback and suppression across invocations.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import yaml

from .aw_data import AWActivity


@dataclass(frozen=True)
class Intent:
    """An explicit minimum share, with UTC dates matching observation buckets.

    ``declared_on`` is the UTC declaration date (excluded from observations);
    ``through`` is the inclusive final UTC date. Callers convert local times.
    """

    id: str
    statement: str
    category: tuple[str, ...]
    declared_on: date
    through: date
    min_share: float

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError("Intent id must be non-empty text")
        if not isinstance(self.statement, str) or not self.statement.strip():
            raise ValueError("Intent statement must be non-empty text")
        if (
            not isinstance(self.category, tuple)
            or not self.category
            or any(not isinstance(part, str) or not part.strip() for part in self.category)
        ):
            raise ValueError("Intent category must be a non-empty path of strings")
        if type(self.declared_on) is not date or type(self.through) is not date:
            raise ValueError("Intent dates must be calendar dates")
        if self.through < self.declared_on:
            raise ValueError("Intent through must be on or after declared_on")
        if (
            isinstance(self.min_share, bool)
            or not isinstance(self.min_share, (int, float))
            or not math.isfinite(self.min_share)
            or not 0 < self.min_share <= 1
        ):
            raise ValueError("Intent min_share must be a finite fraction in (0, 1]")


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        result: dict = {}
        for key, value in self.construct_pairs(node, deep=deep):
            if key in result:
                raise ValueError(f"Duplicate YAML key: {key!r}")
            result[key] = value
        return result


def load_intents(path: Path) -> list[Intent]:
    """Read version-1 YAML with UTC dates; reject unknown fields and duplicate ids."""
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
        if not isinstance(data, dict) or set(data) != {"version", "intents"}:
            raise ValueError("Expected version and intents keys")
        if type(data["version"]) is not int or data["version"] != 1:
            raise ValueError("Unsupported intent ledger version")
        if not isinstance(data["intents"], list):
            raise ValueError("intents must be a list")
        intents = []
        for row in data["intents"]:
            if not isinstance(row, dict) or not isinstance(row.get("category"), list):
                raise ValueError("Each intent needs a category path list")
            row = {**row, "category": tuple(row["category"])}
            for key in ("declared_on", "through"):
                if isinstance(row.get(key), str):
                    row[key] = date.fromisoformat(row[key])
            intents.append(Intent(**row))
        if len({item.id for item in intents}) != len(intents):
            raise ValueError("Intent ids must be unique")
        return intents
    except (TypeError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid intent ledger: {exc}") from exc


@dataclass(frozen=True)
class DriftEvidence:
    day: date
    matched_seconds: float
    total_seconds: float
    observed_share: float
    dominant_category: str
    category_source: str


@dataclass(frozen=True)
class DriftFinding:
    intent_id: str
    statement: str
    declared_on: date
    through: date
    target_share: float
    category: tuple[str, ...]
    hostname: str
    time_basis: str
    evidence: tuple[DriftEvidence, ...]
    question: str


@dataclass
class DriftReport:
    findings: list[DriftFinding] = field(default_factory=list)
    abstentions: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "findings" if self.findings else "abstained" if self.abstentions else "silent"


def _coverage_problem(days: list[AWActivity], today: date) -> str | None:
    if len(days) < 3:
        return "At least three complete consecutive UTC days are required"
    if days[-1].end_date >= today or (today - days[-1].end_date).days > 2:
        return "Latest day is incomplete, future or stale (more than two days old)"
    if len({d.hostname for d in days}) != 1 or not days[0].hostname:
        return "Observations must come from one identified host"
    if len({d.time_basis for d in days}) != 1:
        return "Cannot mix window time and agent-session time"
    for i, day in enumerate(days):
        if day.start_date != day.end_date or (
            i and day.start_date != days[i - 1].start_date + timedelta(days=1)
        ):
            return "Duplicate, missing or non-daily observations"
        if not day.available or not day.category_source:
            return f"{day.start_date}: category data unavailable"
        if day.time_basis == "window" and not day.afk_filtered:
            return f"{day.start_date}: window time has no AFK filtering"
        if day.time_basis == "agent-session" and day.warnings:
            return f"{day.start_date}: incomplete source coverage: {'; '.join(day.warnings)}"
        if any(
            re.match(r"^\d+ category rule\(s\) skipped", warning) for warning in day.warnings
        ) or any(text in day.category_source for text in ("unreachable", "invalid AW_SERVER")):
            return f"{day.start_date}: category rules are incomplete or unavailable"
        if any(
            not math.isfinite(c.duration)
            or c.duration < 0
            or not c.category
            or any(not isinstance(part, str) or not part.strip() for part in c.category)
            for c in day.categories
        ):
            return f"{day.start_date}: invalid category totals"
        total = sum(c.duration for c in day.categories)
        if not math.isfinite(total) or total < 3600:
            return f"{day.start_date}: sparse data (less than one recorded hour)"
        unknown = sum(c.duration for c in day.categories if c.top_level == "Uncategorized")
        if unknown / total > 0.2:
            return f"{day.start_date}: more than 20% of recorded time is uncategorized"
    return None


def detect_drift(
    intents: list[Intent],
    observations: list[AWActivity],
    *,
    today: date,
    limit: int = 2,
) -> DriftReport:
    """Find sustained shortfalls on every eligible day (at least three).

    Uses category totals as the denominator, from the same aggregation as the
    numerator. Matches whole path components, including descendants. The ledger
    order is the user's priority order; output is deterministic and capped at 3.
    Missing coverage is an abstention, never proof that an intention was ignored.
    Current days are excluded so an unfinished day cannot create a shortfall.
    """
    if type(limit) is not int or not 1 <= limit <= 3:
        raise ValueError("limit must be between 1 and 3")
    days = sorted(observations, key=lambda day: day.start_date)
    if not days:
        return DriftReport(abstentions=["No daily observations"])
    report = DriftReport()
    for intent in intents:
        # Expired/future intents cannot judge a different period. Replanning uses
        # a new id and closes the old horizon, preserving the original statement.
        if intent.declared_on > days[-1].end_date or intent.through < days[-1].end_date:
            continue
        # Days *after* declaration only: the declaration day is usually partial,
        # and its hours before the statement must not be scored against it.
        eligible = [d for d in days if intent.declared_on < d.start_date <= intent.through]
        problem = _coverage_problem(eligible, today)
        if problem:
            report.abstentions.append(f"{intent.id}: {problem}")
            continue
        if eligible[0].time_basis == "agent-session" and len(intent.category) != 1:
            report.abstentions.append(
                f"{intent.id}: agent-session intentions require a single-component category label"
            )
            continue
        loaded_vocabularies = [
            day.known_categories for day in eligible if day.known_categories is not None
        ]
        if not loaded_vocabularies:
            report.abstentions.append(f"{intent.id}: source category vocabulary is unavailable")
            continue
        vocabulary = {path for paths in loaded_vocabularies for path in paths}
        if not any(path[: len(intent.category)] == intent.category for path in vocabulary):
            report.abstentions.append(f"{intent.id}: unknown category in source vocabulary")
            continue
        evidence = []
        for day in eligible:
            total = sum(c.duration for c in day.categories)
            matched = sum(
                c.duration
                for c in day.categories
                if tuple(c.category[: len(intent.category)]) == intent.category
            )
            evidence.append(
                DriftEvidence(
                    day=day.start_date,
                    matched_seconds=matched,
                    total_seconds=total,
                    observed_share=matched / total,
                    dominant_category=max(day.categories, key=lambda c: c.duration).name,
                    category_source=day.category_source or "",
                )
            )
        if not all(e.observed_share < intent.min_share for e in evidence):
            continue
        report.findings.append(
            DriftFinding(
                intent_id=intent.id,
                statement=intent.statement,
                declared_on=intent.declared_on,
                through=intent.through,
                target_share=intent.min_share,
                category=intent.category,
                hostname=eligible[0].hostname or "",
                time_basis=eligible[0].time_basis,
                evidence=tuple(evidence),
                question=(
                    f'You stated "{intent.statement}" on {intent.declared_on}, targeting '
                    f'{intent.min_share:.0%} for {" > ".join(intent.category)}. '
                    f'Recorded share was below that target on all {len(evidence)} days '
                    f'({eligible[0].start_date} to {eligible[-1].end_date}). '
                    'Does that still fit, or would you like to re-plan?'
                ),
            )
        )
        if len(report.findings) == limit:
            break
    return report
