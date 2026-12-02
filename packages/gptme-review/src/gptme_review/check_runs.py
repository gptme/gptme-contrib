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


def _run_id(check: dict[str, Any]) -> tuple[str, int] | None:
    """Creation-ordered ``(kind, id)`` for a check run, when the rollup has one.

    Job ids, workflow-run ids and ``databaseId`` come from different sequences,
    so :func:`_is_newer` compares an id only against one of the same kind.
    """
    for field in ("databaseId", "database_id"):
        value = check.get(field)
        if isinstance(value, int) and value > 0:
            return ("database", value)
    url = str(check.get("detailsUrl") or check.get("details_url") or "")
    match = _JOB_ID_RE.search(url)
    if match:
        return ("job", int(match.group(1)))
    match = _RUN_ID_RE.search(url)
    return ("run", int(match.group(1))) if match else None


def _field_time(check: dict[str, Any], *fields: str) -> str:
    """A real timestamp from the first populated field, else ``""``."""
    for field in fields:
        stamp = _real_time(check.get(field))
        if stamp:
            return stamp
    return ""


def _is_superseded_cancel(check: dict[str, Any]) -> bool:
    """A run that completed as ``CANCELLED`` without ever starting.

    A re-triggered workflow cancels the superseded run's queued jobs, so this is
    the usual shape of the *older* run in a context. It is not sufficient on its
    own — a queued rerun can also be cancelled by hand — so :func:`_is_newer`
    only lets it lose when its cancellation instant precedes its sibling's
    completion.
    """
    status = str(check.get("status") or "").upper()
    conclusion = str(check.get("conclusion") or "").upper()
    if status != "COMPLETED" or conclusion != "CANCELLED":
        return False
    return not _field_time(check, "startedAt", "started_at")


def _is_newer(candidate: dict[str, Any], current: dict[str, Any]) -> bool:
    """Whether ``candidate`` is the run GitHub would evaluate for its context.

    Run ids decide when both entries have one: they are allocated in creation
    order, so they do not confuse one run's start with another run's completion
    (a re-trigger can start the new job before the old queued job is cancelled).

    Without ids, timestamps are only compared like for like — a start instant is
    never weighed against another run's completion instant, which is what made a
    superseded ``CANCELLED`` look newest. When one entry is a run cancelled while
    still queued, its cancellation instant decides: GitHub cancels a superseded
    queued job before the newer run finishes, so a cancellation that lands after
    its sibling's completion means nothing superseded it (a manual cancel of a
    queued rerun) and it is the newest run — the caller then fails closed.
    Failing that, an entry with no usable timestamp at all is treated as newest:
    a run that has not started yet must not be outranked by an older completed
    run, so the caller sees it and fails closed.
    """
    candidate_id = _run_id(candidate)
    current_id = _run_id(current)
    if (
        candidate_id is not None
        and current_id is not None
        and candidate_id[0] == current_id[0]
    ):
        return candidate_id[1] > current_id[1]
    candidate_superseded = _is_superseded_cancel(candidate)
    current_superseded = _is_superseded_cancel(current)
    if candidate_superseded != current_superseded:
        cancelled = candidate if candidate_superseded else current
        other = current if candidate_superseded else candidate
        cancel_at = _field_time(cancelled, "completedAt", "completed_at")
        other_at = _field_time(other, "completedAt", "completed_at")
        if cancel_at and other_at and cancel_at > other_at:
            # Cancelled after the sibling finished: no newer run superseded it.
            return candidate_superseded
        return current_superseded
    for candidate_fields, current_fields in (
        (("startedAt", "started_at"), ("startedAt", "started_at")),
        (("completedAt", "completed_at"), ("completedAt", "completed_at")),
    ):
        candidate_time = _field_time(candidate, *candidate_fields)
        current_time = _field_time(current, *current_fields)
        if candidate_time and current_time:
            return candidate_time > current_time
    candidate_time = _time_key(candidate)
    current_time = _time_key(current)
    if not candidate_time:
        return True
    if not current_time:
        return False
    return candidate_time > current_time


_SKIPS = {"SKIPPED", "NEUTRAL"}


def _is_skip(check: dict[str, Any]) -> bool:
    """A completed run that was skipped or reported neutral: no verdict."""
    return str(check.get("conclusion") or "").upper() in _SKIPS


def _is_cancelled(check: dict[str, Any]) -> bool:
    """A run that ended ``CANCELLED``: aborted, so not a verdict either."""
    return str(check.get("conclusion") or "").upper() == "CANCELLED"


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

    Selection is order-independent. A pairwise fold that kept an older run
    whenever a newer one could not stand in for it made the verdict depend on
    the order of ``statusCheckRollup``: once a newer non-passing run failed to
    replace an older failure, that older run became the comparison point for
    the rest, so an intermediate ``SUCCESS`` could win and hide the newest
    failure. The newest run per context is therefore chosen first and reported
    as-is, except for a newest ``SKIPPED``/``NEUTRAL`` run: that carries no
    verdict of its own, so the newest verdict-bearing run is reported instead —
    a skip cannot launder an older failure, while an intervening ``SUCCESS``
    still counts. A newest ``CANCELLED`` run is kept and fails closed.
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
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
        groups.setdefault(key, []).append(check)
    latest: list[dict[str, Any]] = []
    for entries in groups.values():
        newest = entries[0]
        for entry in entries[1:]:
            if _is_newer(entry, newest):
                newest = entry
        chosen = newest
        if _is_skip(newest):
            # A skip/neutral run carries no verdict of its own. Report the
            # newest run that does, so the result never depends on iteration
            # order and an older failure stays visible.
            for entry in entries:
                if entry is newest or _is_skip(entry) or _is_cancelled(entry):
                    continue
                if chosen is newest or _is_newer(entry, chosen):
                    chosen = entry
        latest.append(chosen)
    return passthrough + latest
