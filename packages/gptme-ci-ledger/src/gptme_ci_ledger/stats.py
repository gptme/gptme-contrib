"""How a list of measurements is summed up in the report."""

from __future__ import annotations

import statistics


def distribution(values: list[float]) -> dict[str, float | None]:
    """Count, mean and percentiles. No values give None, never a zero."""
    if not values:
        return {k: None for k in ("mean", "p25", "p50", "p90", "p99")} | {"count": 0}
    ordered = sorted(values)

    def percentile(q: float) -> float:
        place = (len(ordered) - 1) * q
        low = int(place)
        high = min(low + 1, len(ordered) - 1)
        return ordered[low] + (ordered[high] - ordered[low]) * (place - low)

    return {
        "count": len(ordered),
        "mean": statistics.fmean(ordered),
        "p25": percentile(0.25),
        "p50": percentile(0.5),
        "p90": percentile(0.9),
        "p99": percentile(0.99),
    }
