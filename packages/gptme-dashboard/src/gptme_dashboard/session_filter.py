"""Filters and covered period for the session endpoints."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any


def filter_records(
    records: list[dict[str, Any]],
    model: str | None,
    harness: str | None,
    outcome: str | None,
    normalize_model: Callable[[str], str | None] | None = None,
) -> list[dict[str, Any]]:
    """Apply model/harness/outcome filters to session dicts.

    The page offers the names from ``/api/sessions/stats``. There, a session
    without a model or harness counts as ``null`` (session store) or
    ``unknown`` (log scan), and the store groups models by their short name.
    """

    def matches(value: str | None, wanted: str) -> bool:
        if not value:
            return wanted.lower() in ("null", "unknown")
        return value.lower() == wanted.lower()

    if model:
        records = [
            r
            for r in records
            if matches(r.get("model"), model)
            or (
                normalize_model is not None
                and r.get("model")
                and matches(normalize_model(r["model"]), model)
            )
        ]
    if harness:
        records = [r for r in records if matches(r.get("harness"), harness)]
    if outcome:
        records = [r for r in records if (r.get("outcome") or "").lower() == outcome.lower()]
    return records


def session_period(days: int | None, records: list[Any], store: Any) -> dict[str, Any] | None:
    """The period that the store records loaded for ``days`` cover, or None for all."""
    if days is not None:
        return {"days": days if days > 0 else 30}
    if not store.archive_paths():
        return None
    times = []
    for record in records:
        try:
            time = datetime.fromisoformat(str(record.timestamp).replace("Z", "+00:00"))
        except ValueError:
            continue
        times.append(time if time.tzinfo else time.replace(tzinfo=timezone.utc))
    return {"oldest": min(times).isoformat() if times else None}
