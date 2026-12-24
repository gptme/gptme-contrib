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

from .record import normalize_model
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
    total_cost: float  # own + subagents
    by_model: dict[str, ModelCostStats] = field(default_factory=dict)
    by_day: dict[str, DayCostStats] = field(default_factory=dict)
    # Operator-recorded spend outside model calls (``annotate --extra-cost``).
    # Not part of ``total_cost``, so model spend stays comparable across runs.
    extra_cost: float = 0.0
    extra_by_key: dict[str, float] = field(default_factory=dict)
    # Split of ``total_cost``: the parent transcript's own spend versus spend
    # in subagent/child transcripts rolled into it (``subagent_summary``).
    own_cost: float = 0.0
    subagent_cost: float = 0.0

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

    return _price_usage(
        record.harness,
        record.model,
        input_tokens=record.input_tokens,
        output_tokens=record.output_tokens,
        cache_creation_tokens=record.cache_creation_tokens,
        cache_read_tokens=record.cache_read_tokens,
        token_count=record.token_count,
        cache_creation_1h_tokens=record.cache_creation_1h_tokens,
    )


def _price_usage(
    harness: str | None,
    model: str | None,
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    cache_creation_tokens: int | None,
    cache_read_tokens: int | None,
    token_count: int | None,
    cache_creation_1h_tokens: int | None,
) -> float | None:
    try:
        from gptme_usage.harness_models import estimate_session_cost
    except ImportError:
        return None

    global _PRICING_CONFIG
    if _PRICING_CONFIG is _UNSET:
        _PRICING_CONFIG = _load_pricing_config()
    config = cast("HarnessQuotaConfig | None", _PRICING_CONFIG)

    # Keep the legacy call shape for records without a write-duration split.
    hour_writes = cache_creation_1h_tokens
    if (
        hour_writes
        and "cache_creation_1h_tokens" not in inspect.signature(estimate_session_cost).parameters
    ):
        # Older gptme-usage cannot price this split. Leave the estimate unknown.
        return None
    result = estimate_session_cost(
        harness or "unknown",
        model or "unknown",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_read_tokens=cache_read_tokens,
        token_count=token_count,
        config=config,
        **({"cache_creation_1h_tokens": hour_writes} if hour_writes else {}),
    )
    return float(result) if result is not None else None


def _subagent_usage_by_model(record: "SessionRecord") -> dict[str, object] | None:
    """Return the per-model child usage split, or None when it is absent."""
    summary = record.subagent_summary or {}
    usage_by_model = summary.get("subagent_usage_by_model")
    if isinstance(usage_by_model, dict) and usage_by_model:
        return usage_by_model
    return None


def price_subagent_usage_by_model(record: "SessionRecord") -> dict[str, float] | None:
    """Price each model in ``subagent_usage_by_model``, ignoring ``cost_usd``.

    Returns ``None`` when there is no per-model split or any child model
    cannot be priced. A partial sum would silently understate fan-out sessions.
    """
    usage_by_model = _subagent_usage_by_model(record)
    if usage_by_model is None:
        return None
    priced: dict[str, float] = {}
    for model, usage in usage_by_model.items():
        if not isinstance(usage, dict):
            return None
        price = _price_usage(
            record.harness,
            None if model == "unknown" else model,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cache_creation_tokens=usage.get("cache_creation_tokens"),
            cache_read_tokens=usage.get("cache_read_tokens"),
            token_count=usage.get("token_count"),
            cache_creation_1h_tokens=usage.get("cache_creation_1h_tokens"),
        )
        if price is None:
            return None
        priced[model] = priced.get(model, 0.0) + price
    return priced


def price_subagent_usage(record: "SessionRecord") -> float | None:
    """Price ``subagent_usage_by_model`` from token usage, ignoring ``cost_usd``.

    ``estimate_subagent_cost`` returns ``0.0`` when a harness-reported total
    already includes children, so it is the wrong key for ranking fan-out
    spend. This function always prices the split.

    Returns ``None`` when there is no per-model split or any child model
    cannot be priced. A partial sum would silently understate fan-out sessions.
    """
    priced = price_subagent_usage_by_model(record)
    if priced is None:
        return None
    return sum(priced.values())


def subagent_cost_sort_key(record: "SessionRecord") -> float:
    """Descending-sort key for ``query --sort subagent_cost``.

    Priced child spend is the dollar amount. A present-but-unpriceable split
    sorts first (``inf``) so unknown fan-out is not buried. No split (no
    children, or a pre-change summary) sorts as ``0.0``, not as unknown.
    """
    priced = price_subagent_usage(record)
    if priced is not None:
        return priced
    if _subagent_usage_by_model(record) is not None:
        return float("inf")
    return 0.0


def estimate_subagent_cost(record: "SessionRecord") -> float | None:
    """Estimate the spend of a session's subagents from ``subagent_usage_by_model``.

    Returns ``0.0`` when the record has a harness-reported ``cost_usd`` (that
    total already includes children, so adding them again would double-count)
    and ``None`` when there is no per-model usage to price. Any child usage
    that cannot be priced makes the whole estimate ``None``: a partial sum
    would silently understate fan-out sessions.
    """
    if record.cost_usd is not None:
        return 0.0
    return price_subagent_usage(record)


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
    own_total = 0.0
    subagent_total = 0.0
    priced_count = 0
    extra_by_key: dict[str, float] = defaultdict(float)
    for execution_extras in extras:
        for key, amount in execution_extras.items():
            extra_by_key[key] += amount

    for record in records:
        own = estimate_record_cost(record)
        if own is None:
            continue
        sub = estimate_subagent_cost(record)
        if sub is None:
            # Missing split (no children / pre-change summary) or present-but
            # unpriceable children: keep own. Do not partial-sum children, and
            # do not drop the parent's already-priced own cost.
            sub = 0.0
        cost = own + sub
        model_key = record.model_normalized or record.model or "unknown"
        day_key = record.timestamp[:10] if record.timestamp else "unknown"

        own_total += own
        subagent_total += sub
        total_cost += cost
        priced_count += 1
        by_model[model_key].count += 1
        by_day[day_key].count += 1
        by_day[day_key].total_cost += cost
        if record.cost_usd is not None:
            # Harness total already includes children; do not re-attribute.
            by_model[model_key].total_cost += cost
        else:
            by_model[model_key].total_cost += own
            for child_model, child_cost in (price_subagent_usage_by_model(record) or {}).items():
                child_key = normalize_model(child_model) or child_model
                by_model[child_key].total_cost += child_cost

    return CostSummary(
        session_count=len(records),
        priced_count=priced_count,
        total_cost=total_cost,
        by_model=dict(by_model),
        by_day=dict(sorted(by_day.items())),
        extra_cost=sum(extra_by_key.values()),
        extra_by_key=dict(sorted(extra_by_key.items())),
        own_cost=own_total,
        subagent_cost=subagent_total,
    )


def format_cost_summary(summary: CostSummary, daily: bool = False, by_model: bool = False) -> str:
    """Format a CostSummary for human-readable output."""
    lines: list[str] = []

    lines.append("# Session Cost Summary")
    lines.append("")
    lines.append(f"Sessions: {summary.session_count} total, {summary.priced_count} with cost data")
    lines.append(f"Total cost: ${summary.total_cost:.4f}")
    if summary.subagent_cost:
        lines.append(f"  own:        ${summary.own_cost:.4f}")
        lines.append(f"  subagents:  ${summary.subagent_cost:.4f}")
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
