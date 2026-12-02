"""Helpers for reading a PR's ``statusCheckRollup``."""

from __future__ import annotations

from typing import Any

# Go serialises an unset ``time.Time`` as its zero value, and ``gh`` passes that
# through verbatim. A CheckRun that never started (still queued, or cancelled
# before its first job ran) carries this instead of a real timestamp. Comparing
# it as a string would sort it *before* every real run, which is wrong in both
# directions, so it is never used as a timestamp.
_UNSET_TIME_PREFIXES = ("0001-01-01", "1970-01-01")


def _real_time(value: Any) -> str:
    """Return an ISO timestamp, or ``""`` for unset/zero values."""
    text = str(value or "")
    if text.startswith(_UNSET_TIME_PREFIXES):
        return ""
    return text


def _recency(check: dict[str, Any]) -> tuple[int, str]:
    """Sort key ordering a check's run against others in the same context.

    Prefer ``startedAt``; fall back to ``completedAt`` so a run cancelled before
    it started (start unset, completion real) still sorts by when it happened
    rather than before everything. A run with no usable timestamp at all is
    treated as the *newest*: it has not started yet, so it must not be outranked
    by an older completed run — the caller then sees its pending status and
    fails closed.
    """
    for field in ("startedAt", "started_at", "completedAt", "completed_at"):
        stamp = _real_time(check.get(field))
        if stamp:
            return (0, stamp)
    return (1, "")


def latest_checks(status_checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse repeated check contexts to the run GitHub evaluates.

    A re-triggered workflow leaves the superseded run's checks on the same
    head. Branch protection evaluates only the most recent check run per
    ``(workflow, name)`` context, so an older ``CANCELLED`` that a later run
    replaced must not keep CI red — otherwise a PR whose CI was re-run at the
    same head (base-branch change, a second ``pull_request`` event) can never
    become eligible. Grouping by workflow keeps two workflows that share a job
    name (e.g. ``Detect changes``) as separate contexts.

    Entries without a name/context (legacy StatusContexts) are returned
    untouched. Entries with a name always collapse, including ones that never
    started: see :func:`_recency` for why that is the fail-closed choice.
    """
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    passthrough: list[dict[str, Any]] = []
    for check in status_checks:
        if not isinstance(check, dict):
            passthrough.append(check)
            continue
        name = check.get("name") or check.get("context")
        if not name:
            passthrough.append(check)
            continue
        key = (str(check.get("workflowName") or ""), str(name))
        previous = latest.get(key)
        if previous is None or _recency(check) > _recency(previous):
            latest[key] = check
    return passthrough + list(latest.values())
