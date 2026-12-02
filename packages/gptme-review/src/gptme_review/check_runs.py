"""Helpers for reading a PR's ``statusCheckRollup``."""

from __future__ import annotations

from typing import Any


def latest_checks(status_checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse repeated check contexts to the run GitHub evaluates.

    A re-triggered workflow leaves the superseded run's checks on the same
    head. Branch protection evaluates only the most recent check run per
    ``(workflow, name)`` context, so an older ``CANCELLED`` that a later run
    replaced must not keep CI red — otherwise a PR whose CI was re-run at the
    same head (base-branch change, a second ``pull_request`` event) can never
    become eligible. Grouping by workflow keeps two workflows that share a job
    name (e.g. ``Detect changes``) as separate contexts.

    Entries without a name/context or a ``startedAt`` (legacy StatusContexts)
    are returned untouched.
    """
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    passthrough: list[dict[str, Any]] = []
    for check in status_checks:
        if not isinstance(check, dict):
            passthrough.append(check)
            continue
        name = check.get("name") or check.get("context")
        started = str(check.get("startedAt") or check.get("started_at") or "")
        if not name or not started:
            passthrough.append(check)
            continue
        key = (str(check.get("workflowName") or ""), str(name))
        previous = latest.get(key)
        previous_started = (
            str(previous.get("startedAt") or previous.get("started_at") or "")
            if previous is not None
            else ""
        )
        if previous is None or started > previous_started:
            latest[key] = check
    return passthrough + list(latest.values())
