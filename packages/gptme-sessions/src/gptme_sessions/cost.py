"""Session cost reporting, estimation, and analysis.

Token-based estimates require ``gptme-usage`` (optional dependency):
    pip install gptme-sessions[cost]
"""

from __future__ import annotations

import inspect
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from .session_identity import id_format
from .session_rows import report_rows

if TYPE_CHECKING:
    from .record import SessionRecord
    from gptme_usage.harness_models import HarnessQuotaConfig


@dataclass
class ModelCostStats:
    count: int = 0
    total_cost: float = 0.0

    @property
    def avg_cost(self) -> float:
        return self.total_cost / self.count if self.count else 0.0


@dataclass
class DayCostStats:
    count: int = 0
    total_cost: float = 0.0


@dataclass
class CostSummary:
    """Aggregated cost statistics over a set of session records."""

    session_count: int
    priced_count: int  # records where cost could be estimated
    total_cost: float
    by_model: dict[str, ModelCostStats] = field(default_factory=dict)
    by_day: dict[str, DayCostStats] = field(default_factory=dict)
    # Operator-recorded spend outside model calls (``annotate --extra-cost``).
    # Not part of ``total_cost``, so model spend stays comparable across runs.
    extra_cost: float = 0.0
    extra_by_key: dict[str, float] = field(default_factory=dict)

    @property
    def avg_cost(self) -> float:
        return self.total_cost / self.priced_count if self.priced_count else 0.0


def _load_pricing_config() -> "HarnessQuotaConfig | None":
    """Load the pricing config once, returning the HarnessQuotaConfig or None."""
    try:
        from gptme_usage.harness_models import load_quota_config

        return load_quota_config()
    except Exception:
        return None


_UNSET = object()
_PRICING_CONFIG: object = _UNSET


def estimate_record_cost(record: "SessionRecord") -> float | None:
    """Return reported USD cost, or estimate it from usage when absent.

    A harness-reported ``cost_usd`` is authoritative, including a real zero.
    Otherwise returns None if gptme-usage is not installed, pricing is unknown,
    or the record lacks token data.
    """
    if record.cost_usd is not None:
        return float(record.cost_usd)

    try:
        from gptme_usage.harness_models import estimate_session_cost
    except ImportError:
        return None

    global _PRICING_CONFIG
    if _PRICING_CONFIG is _UNSET:
        _PRICING_CONFIG = _load_pricing_config()
    config = cast("HarnessQuotaConfig | None", _PRICING_CONFIG)

    harness = record.harness or "unknown"
    model = record.model or "unknown"

    # Keep the legacy call shape for records without a write-duration split.
    hour_writes = record.cache_creation_1h_tokens
    if (
        hour_writes
        and "cache_creation_1h_tokens" not in inspect.signature(estimate_session_cost).parameters
    ):
        # Older gptme-usage cannot price this split. Leave the estimate unknown.
        return None
    result = estimate_session_cost(
        harness,
        model,
        input_tokens=record.input_tokens,
        output_tokens=record.output_tokens,
        cache_creation_tokens=record.cache_creation_tokens,
        cache_read_tokens=record.cache_read_tokens,
        token_count=record.token_count,
        config=config,
        **({"cache_creation_1h_tokens": hour_writes} if hour_writes else {}),
    )
    return float(result) if result is not None else None


def parse_extra_costs(items: Iterable[str]) -> dict[str, float]:
    """Parse ``KEY=USD`` items (later keys win); raise ValueError on a bad item."""
    parsed: dict[str, float] = {}
    for item in items:
        key, sep, raw_amount = item.partition("=")
        key = key.strip()
        try:
            amount = float(raw_amount)
        except ValueError:
            amount = math.nan
        if not sep or not key or not math.isfinite(amount) or amount < 0:
            raise ValueError(f"expected KEY=USD with a finite, non-negative amount, got {item!r}")
        parsed[key] = amount
    return parsed


def _execution_extra_costs(
    all_records: list[SessionRecord], kept: list[SessionRecord]
) -> list[dict[str, float]]:
    """Extra spend per reported execution, including spend on its ``dedup`` duplicates.

    ``report_rows`` hides rows tagged ``duplicate_of``, but an operator may
    have annotated the duplicate instead of the keeper. Its keys are credited
    to the kept execution unless the keeper already records the same key.
    """
    per_execution = [dict(r.extra_costs or {}) for r in kept]
    index = {r.session_id.lower(): i for i, r in enumerate(kept)}
    # Like report_rows, a repeated UUID/8-hex id keeps only its last snapshot.
    latest: dict[str, SessionRecord] = {}
    for r in all_records:
        if id_format(r.session_id) in ("uuid", "hex8"):
            latest[r.session_id.lower()] = r
    snapshots = [
        r
        for r in all_records
        if id_format(r.session_id) not in ("uuid", "hex8") or latest[r.session_id.lower()] is r
    ]
    parent = {
        r.session_id.lower(): str(r._legacy_fields.get("duplicate_of") or "").lower()
        for r in snapshots
    }

    def resolve(session_id: str) -> int | None:
        # A later ``dedup`` run can re-tag a keeper, leaving B -> A -> C.
        seen: set[str] = set()
        current = parent.get(session_id.lower(), "")
        while current and current not in seen:
            if current in index:
                return index[current]
            seen.add(current)
            current = parent.get(current, "")
        return None

    for record in snapshots:
        keeper = resolve(record.session_id)
        if record.extra_costs and keeper is not None:
            for key, amount in record.extra_costs.items():
                per_execution[keeper].setdefault(key, amount)
    return per_execution


def analyze_costs(
    records: Iterable["SessionRecord"],
    days: int | None = None,
) -> CostSummary:
    """Analyze costs across a list of session records.

    Each execution is counted once: see :func:`gptme_sessions.session_rows.execution_rows`.

    Args:
        records: Session records to analyze.
        days: If set, only include records from the last N days.

    Returns:
        CostSummary with total cost, by-model breakdown, and by-day breakdown.
    """
    # Estimates use the original worker's normalized fields.
    all_records = list(records)
    rows = report_rows(all_records, since_days=days)
    records = [row["_record"] for row in rows]
    extras = _execution_extra_costs(all_records, records)

    by_model: dict[str, ModelCostStats] = defaultdict(ModelCostStats)
    by_day: dict[str, DayCostStats] = defaultdict(DayCostStats)
    total_cost = 0.0
    priced_count = 0
    extra_by_key: dict[str, float] = defaultdict(float)
    for execution_extras in extras:
        for key, amount in execution_extras.items():
            extra_by_key[key] += amount

    for record in records:
        cost = estimate_record_cost(record)
        model_key = record.model_normalized or record.model or "unknown"
        day_key = record.timestamp[:10] if record.timestamp else "unknown"

        if cost is not None:
            total_cost += cost
            priced_count += 1
            by_model[model_key].count += 1
            by_model[model_key].total_cost += cost
            by_day[day_key].count += 1
            by_day[day_key].total_cost += cost

    return CostSummary(
        session_count=len(records),
        priced_count=priced_count,
        total_cost=total_cost,
        by_model=dict(by_model),
        by_day=dict(sorted(by_day.items())),
        extra_cost=sum(extra_by_key.values()),
        extra_by_key=dict(sorted(extra_by_key.items())),
    )


def format_cost_summary(summary: CostSummary, daily: bool = False, by_model: bool = False) -> str:
    """Format a CostSummary for human-readable output."""
    lines: list[str] = []

    lines.append("# Session Cost Summary")
    lines.append("")
    lines.append(f"Sessions: {summary.session_count} total, {summary.priced_count} with cost data")
    lines.append(f"Total cost: ${summary.total_cost:.4f}")
    if summary.priced_count:
        lines.append(f"Avg cost:   ${summary.avg_cost:.4f}")
    if summary.extra_by_key:
        parts = ", ".join(f"{k} ${v:.4f}" for k, v in summary.extra_by_key.items())
        lines.append(f"Extra spend: ${summary.extra_cost:.4f} ({parts})")
        lines.append(f"Total incl. extra: ${summary.total_cost + summary.extra_cost:.4f}")

    if by_model and summary.by_model:
        lines.append("")
        lines.append("## By Model")
        lines.append("")
        lines.append(f"{'Model':<30} {'Sessions':>8} {'Total':>10} {'Avg':>10}")
        lines.append("-" * 62)
        for model, mstats in sorted(
            summary.by_model.items(), key=lambda x: x[1].total_cost, reverse=True
        ):
            lines.append(
                f"{model:<30} {mstats.count:>8} ${mstats.total_cost:>9.4f} ${mstats.avg_cost:>9.4f}"
            )

    if daily and summary.by_day:
        lines.append("")
        lines.append("## By Day")
        lines.append("")
        lines.append(f"{'Date':<12} {'Sessions':>8} {'Total':>10}")
        lines.append("-" * 32)
        for day, dstats in summary.by_day.items():
            lines.append(f"{day:<12} {dstats.count:>8} ${dstats.total_cost:>9.4f}")

    return "\n".join(lines)


def is_estimated_cost(record: "SessionRecord") -> bool:
    """True when the stored cost is what the estimator yields for the stored tokens.

    Records carry no cost provenance, so a match is the only evidence that the
    value was derived; anything else (incl. a real 0.0 or an annotated value) is
    treated as observed. Pi/agy always report their own cost.
    """
    stored = record.cost_usd
    if not stored or "cost_usd" in record.annotated_fields or record.harness in {"pi", "agy"}:
        return False
    record.cost_usd = None
    try:
        estimate = estimate_record_cost(record)
    finally:
        record.cost_usd = stored
    return estimate is not None and math.isclose(estimate, stored)


def reprice_estimated_cost(record: "SessionRecord", usage: dict) -> bool:
    """Re-estimate a derived cost after the token totals changed; True if it moved.

    Call only when :func:`is_estimated_cost` held before the totals changed.
    A source that reports ``cost`` is authoritative and is left alone.
    """
    if "cost" in usage:
        return False
    stale, record.cost_usd = record.cost_usd, None
    fresh = estimate_record_cost(record)
    record.cost_usd = stale if fresh is None else fresh
    return record.cost_usd != stale
