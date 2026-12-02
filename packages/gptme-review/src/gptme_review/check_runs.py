"""Helpers for reading a PR's ``statusCheckRollup``."""

from __future__ import annotations

from typing import Any

# Go serialises an unset ``time.Time`` as its zero value, and ``gh`` passes that
# through verbatim for a CheckRun that has not started yet (QUEUED/PENDING).
# Comparing it as a timestamp would sort it *before* every real run, so an
# older completed entry would win the context and hide the queued rerun — a
# fail-open. Treat both the zero value and the Unix epoch as "no start time".
_UNSET_START_PREFIXES = ("0001-01-01", "1970-01-01")


def _started_at(check: dict[str, Any]) -> str:
    """Return the check's start time, or ``""`` when it has not started."""
    started = str(check.get("startedAt") or check.get("started_at") or "")
    if started.startswith(_UNSET_START_PREFIXES):
        return ""
    return started


def latest_checks(status_checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse repeated check contexts to the run GitHub evaluates.

    A re-triggered workflow leaves the superseded run's checks on the same
    head. Branch protection evaluates only the most recent check run per
    ``(workflow, name)`` context, so an older ``CANCELLED`` that a later run
    replaced must not keep CI red — otherwise a PR whose CI was re-run at the
    same head (base-branch change, a second ``pull_request`` event) can never
    become eligible. Grouping by workflow keeps two workflows that share a job
    name (e.g. ``Detect changes``) as separate contexts.

    Entries without a name/context or a start time (legacy StatusContexts, and
    check runs that have not started yet) are returned untouched. A queued run
    therefore stays visible to the caller's status/conclusion checks and fails
    closed instead of being outranked by an older completed run.
    """
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    passthrough: list[dict[str, Any]] = []
    for check in status_checks:
        if not isinstance(check, dict):
            passthrough.append(check)
            continue
        name = check.get("name") or check.get("context")
        started = _started_at(check)
        if not name or not started:
            passthrough.append(check)
            continue
        key = (str(check.get("workflowName") or ""), str(name))
        previous = latest.get(key)
        previous_started = _started_at(previous) if previous is not None else ""
        if previous is None or started > previous_started:
            latest[key] = check
    return passthrough + list(latest.values())
