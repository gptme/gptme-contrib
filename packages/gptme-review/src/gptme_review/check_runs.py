"""Helpers for reading a PR's ``statusCheckRollup``."""

from __future__ import annotations

import re
from typing import Any

# Go serialises an unset ``time.Time`` as its zero value, and ``gh`` passes that
# through verbatim. A CheckRun that never started (still queued, or cancelled
# before its first job ran) carries this instead of a real timestamp.
_UNSET_TIME_PREFIXES = ("0001-01-01", "1970-01-01")

# ``detailsUrl`` for a GitHub Actions check run ends in ``/job/<id>``; job ids
# are allocated in creation order, so they order two runs of one context even
# when their timestamps overlap (a re-trigger can start the new job before
# GitHub finishes cancelling the old one).
_JOB_ID_RE = re.compile(r"/job/(\d+)")
_RUN_ID_RE = re.compile(r"/runs/(\d+)")


def _real_time(value: Any) -> str:
    """Return an ISO timestamp, or ``""`` for unset/zero values."""
    text = str(value or "")
    if text.startswith(_UNSET_TIME_PREFIXES):
        return ""
    return text


def _time_key(check: dict[str, Any]) -> str:
    """Latest usable lifecycle instant for a check, or ``""`` when none."""
    for field in ("startedAt", "started_at", "completedAt", "completed_at"):
        stamp = _real_time(check.get(field))
        if stamp:
            return stamp
    return ""


def _run_id(check: dict[str, Any]) -> int | None:
    """Creation-ordered id for a check run, when the rollup exposes one."""
    for field in ("databaseId", "database_id"):
        value = check.get(field)
        if isinstance(value, int) and value > 0:
            return value
    url = str(check.get("detailsUrl") or check.get("details_url") or "")
    match = _JOB_ID_RE.search(url) or _RUN_ID_RE.search(url)
    return int(match.group(1)) if match else None


def _is_newer(candidate: dict[str, Any], current: dict[str, Any]) -> bool:
    """Whether ``candidate`` is the run GitHub would evaluate for its context.

    Run ids decide when both entries have one: they are allocated in creation
    order, so they do not confuse one run's start with another run's completion
    (a re-trigger can start the new job before the old queued job is cancelled).
    Without ids, fall back to timestamps, and treat an entry with no usable
    timestamp as the newest — a run that has not started yet must not be
    outranked by an older completed run, so the caller sees it and fails closed.
    """
    candidate_id = _run_id(candidate)
    current_id = _run_id(current)
    if candidate_id is not None and current_id is not None:
        return candidate_id > current_id
    candidate_time = _time_key(candidate)
    current_time = _time_key(current)
    if not candidate_time:
        return True
    if not current_time:
        return False
    return candidate_time > current_time


def latest_checks(status_checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse repeated check contexts to the run GitHub evaluates.

    A re-triggered workflow leaves the superseded run's checks on the same
    head. Branch protection evaluates only the most recent check run per
    ``(workflow, name)`` context, so an older ``CANCELLED`` that a later run
    replaced must not keep CI red — otherwise a PR whose CI was re-run at the
    same head (base-branch change, a second ``pull_request`` event) can never
    become eligible. Grouping by workflow keeps two workflows that share a job
    name (e.g. ``Detect changes``) as separate contexts.

    Only ``CheckRun`` entries (identified by ``name``) are collapsed; legacy
    ``StatusContext`` entries carry a ``context`` instead and are returned
    untouched, so a commit status can never shadow a same-named check run. A
    check run that never started still collapses: see :func:`_is_newer` for why
    treating it as newest is the fail-closed choice.
    """
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    passthrough: list[dict[str, Any]] = []
    for check in status_checks:
        if not isinstance(check, dict):
            passthrough.append(check)
            continue
        name = check.get("name")
        if not name:
            passthrough.append(check)
            continue
        key = (str(check.get("workflowName") or ""), str(name))
        previous = latest.get(key)
        if previous is None or _is_newer(check, previous):
            latest[key] = check
    return passthrough + list(latest.values())
