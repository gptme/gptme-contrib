"""Helpers for reading a PR's ``statusCheckRollup``."""

from __future__ import annotations

import re
from typing import Any, Callable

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


def _run_id(check: dict[str, Any]) -> tuple[str, int] | None:
    """Creation-ordered ``(kind, id)`` for a check run, when the rollup has one.

    Job ids, workflow-run ids and ``databaseId`` come from different sequences,
    so :func:`_selection_key` compares ids only within one kind.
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
    own — a queued rerun can also be cancelled by hand — so
    :func:`_drop_superseded_cancels` only lets it lose when its cancellation
    instant precedes a sibling's completion.
    """
    status = str(check.get("status") or "").upper()
    conclusion = str(check.get("conclusion") or "").upper()
    if status != "COMPLETED" or conclusion != "CANCELLED":
        return False
    return not _field_time(check, "startedAt", "started_at")


def _comparable_ids(entries: list[dict[str, Any]]) -> list[int] | None:
    """Creation-ordered ids of ``entries``, when every one has an id of one kind.

    Ids of different kinds (job / workflow run / ``databaseId``) come from
    different sequences, so they are only comparable when all share a kind.
    """
    ids = [_run_id(entry) for entry in entries]
    if any(rid is None for rid in ids):
        return None
    if len({rid[0] for rid in ids if rid}) != 1:
        return None
    return [rid[1] for rid in ids if rid]


def _drop_superseded_cancels(
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop runs cancelled while queued that a sibling run superseded.

    A re-triggered workflow cancels the superseded run's queued jobs, so a run
    with ``CANCELLED``, ``COMPLETED`` and no ``startedAt`` is the usual shape of
    the *older* run in a context. It is not sufficient on its own — a queued
    rerun can also be cancelled by hand, and branch protection then evaluates
    that cancelled rerun — so the caller must prove a sibling is newer, and
    otherwise keeps it and fails closed:

    - When every run exposes a comparable creation-ordered id, it is superseded
      exactly when a sibling has a higher id. A hand-cancelled rerun is the
      newest id, so it stays however its cancellation instant compares with the
      sibling's completion.
    - Otherwise it is superseded only when a sibling *started after* it was
      cancelled. A sibling that was already running when the cancellation
      landed cannot be told apart from the run a hand cancel left behind, so
      that shape is kept.

    Deciding this per context instead of pairwise keeps the outcome independent
    of ``statusCheckRollup`` order, which a pairwise comparator cannot do (a
    cancellation instant and a start instant are different keys, so the
    relation can cycle).
    """
    ids = _comparable_ids(entries)
    kept: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if _is_superseded_cancel(entry):
            if ids is not None:
                if any(other > ids[index] for other in ids):
                    continue
            else:
                cancel_at = _field_time(entry, "completedAt", "completed_at")
                starts = [
                    _field_time(other, "startedAt", "started_at")
                    for other in entries
                    if other is not entry
                ]
                if cancel_at and any(start and start > cancel_at for start in starts):
                    continue
        kept.append(entry)
    return kept


# A run with no usable instant (queued, never started) must not be outranked by
# an older completed run, so the caller sees it and fails closed.
_NO_INSTANT = "9999-12-31T23:59:59Z"


def _creation_key(check: dict[str, Any]) -> str:
    """Best available creation instant: start, else completion, else ``+inf``.

    A start instant is preferred so a later start always wins, even when the
    older run completed later. A run that never started only has its completion
    (the cancellation instant) as a bound, which is exactly what decides a
    hand-cancelled queued rerun.
    """
    stamp = _field_time(check, "startedAt", "started_at")
    if stamp:
        return stamp
    return _field_time(check, "completedAt", "completed_at") or _NO_INSTANT


def _tie_break(check: dict[str, Any]) -> int:
    """Deterministic tie-break: on an equal instant, report the non-pass."""
    return 0 if str(check.get("conclusion") or "").upper() == "SUCCESS" else 1


def _selection_key(
    entries: list[dict[str, Any]],
) -> Callable[[dict[str, Any]], tuple[Any, ...]]:
    """A total order over one context's runs, matching GitHub's evaluation.

    Creation-ordered run ids decide when every run exposes one of the same kind:
    they do not confuse one run's start with another run's completion (a
    re-trigger can start the new job before the old queued job is cancelled).
    Otherwise timestamps decide, and every entry is compared on the same key, so
    the relation is transitive and the result cannot depend on rollup order.
    """
    if _comparable_ids(entries) is not None:
        return lambda entry: (
            (_run_id(entry) or ("", 0))[1],
            _tie_break(entry),
        )
    return lambda entry: (_creation_key(entry), _tie_break(entry))


_SKIPS = {"SKIPPED", "NEUTRAL"}


def _is_skip(check: dict[str, Any]) -> bool:
    """A completed run that was skipped or reported neutral: no verdict."""
    return str(check.get("conclusion") or "").upper() in _SKIPS


def _is_cancelled(check: dict[str, Any]) -> bool:
    """A run that ended ``CANCELLED``: aborted, so not a verdict either."""
    return str(check.get("conclusion") or "").upper() == "CANCELLED"


def _workflow_run(check: dict[str, Any]) -> int | None:
    """The workflow run a check belongs to; GitHub hands these ids out in order."""
    match = _RUN_ID_RE.search(
        str(check.get("detailsUrl") or check.get("details_url") or "")
    )
    return int(match.group(1)) if match else None


_EXPRESSION_RE = re.compile(r"\$\{\{.*?\}\}")


def _matrix_job_names(raw_name: str) -> re.Pattern[str] | None:
    """What a matrix job is called once ``Test (${{ matrix.shard }}/4)`` is filled in.

    A name without an expression can be a matrix job too: GitHub then adds the values
    itself, and ``Test`` becomes ``Test (3.12, linux)``. ``None`` for a name that is
    nothing but an expression: any job of the workflow would fit that.
    """
    parts = _EXPRESSION_RE.split(raw_name)
    if len(parts) == 1:
        return re.compile(re.escape(raw_name) + r" \(.+\)")
    if not any(char.isalpha() for part in parts for char in part):
        return None
    return re.compile(".+".join(re.escape(part) for part in parts))


def _fixed_text(raw_name: str) -> tuple[int, bool]:
    """How much of a filled-in name a raw one spells out, to pick the best fit.

    A default name is followed by `` (…)``, which counts. When ``Test`` and
    ``Test (${{ matrix.py }})`` fit equally well, the one that says so is meant.
    """
    explicit = "${{" in raw_name
    text = _EXPRESSION_RE.sub("", raw_name) if explicit else f"{raw_name} ()"
    return len(text), explicit


def _started_matrix_jobs(raw_names: set[str], names: set[str]) -> set[str]:
    """Which of these raw matrix names have a job among ``names``.

    A job can fit two of them: ``Test (3.12, extras)`` fits ``Test (${{ matrix.py }})``
    and ``Test (${{ matrix.py }}, extras)``. The one with more fixed text is meant.
    """
    started: set[str] = set()
    for name in names:
        fits = [
            raw
            for raw in raw_names
            if (pattern := _matrix_job_names(raw)) and pattern.fullmatch(name)
        ]
        if fits and "${{" not in name:
            started.add(max(fits, key=_fixed_text))
    return started


def _drop_replaced_matrix_shells(
    checks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop cancelled matrix jobs that never got a name, once a newer run has them.

    A matrix job is called ``Test (1/4)`` only when its run gets that far. A run
    cancelled earlier leaves the raw ``Test (${{ matrix.shard }}/4)`` on the head. No
    later run can replace that context, because its own jobs have real names, so the
    head would stay red for good. ``gh pr ready`` does this to every PR whose draft run
    was still waiting (gptme/gptme#7163). A matrix job without a ``name:`` has the same
    problem: it is plain ``Test`` until its run gets that far, and ``Test (3.12)`` after.

    It stops counting only when a newer run of the same workflow has the jobs that it
    stood for: they are then judged by themselves. Until they exist (they can wait for
    another job first) it is kept and fails closed. A cancelled run lists every job it
    would have had, so a job that is in both runs is not one of them, even if its name
    would fit (``Test setup`` for ``Test ${{ matrix.python }}``).
    """
    jobs: dict[tuple[str, int], set[str]] = {}
    for check in checks:
        run = _workflow_run(check)
        if run is not None:
            workflow = str(check.get("workflowName") or "")
            jobs.setdefault((workflow, run), set()).add(str(check["name"]))

    def replaced(check: dict[str, Any]) -> bool:
        run = _workflow_run(check)
        if run is None or not _is_cancelled(check):
            return False
        workflow = str(check.get("workflowName") or "")
        own = jobs[workflow, run]
        name = str(check["name"])
        if "${{" not in name:
            # ``test`` beside ``test (a)`` in one run is a job of its own, not a matrix
            # that never got its names: a newer ``test (b)`` says nothing about it.
            default = _matrix_job_names(name)
            filled_in = {other for other in own if "${{" not in other}
            if default and any(default.fullmatch(other) for other in filled_in):
                return False
        return any(
            check["name"] in _started_matrix_jobs(own, there - own)
            for (other, newer), there in jobs.items()
            if other == workflow and newer > run
        )

    return [check for check in checks if not replaced(check)]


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
    check run that never started still collapses: see :func:`_creation_key` for
    why treating it as newest is the fail-closed choice.

    Selection is order-independent. A pairwise fold that kept an older run
    whenever a newer one could not stand in for it made the verdict depend on
    the order of ``statusCheckRollup``: once a newer non-passing run failed to
    replace an older failure, that older run became the comparison point for
    the rest, so an intermediate ``SUCCESS`` could win and hide the newest
    failure. A pairwise comparator cannot fix that either, because a
    cancellation instant and a start instant are different keys and the
    relation can cycle. Runs are therefore reduced with one total key per
    context (:func:`_selection_key`), and the newest run is reported as-is,
    except for a newest ``SKIPPED``/``NEUTRAL`` run: that carries no verdict of
    its own, so the newest verdict-bearing run is reported instead — a skip
    cannot launder an older failure, while an intervening ``SUCCESS`` still
    counts, but a ``CANCELLED`` run newer than that verdict is reported instead.
    A newest ``CANCELLED`` run is kept and fails closed. The one exception is a matrix
    job without a real name: see :func:`_drop_replaced_matrix_shells`.
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    passthrough: list[dict[str, Any]] = []
    named: list[dict[str, Any]] = []
    for check in status_checks:
        if isinstance(check, dict) and check.get("name"):
            named.append(check)
        else:
            passthrough.append(check)
    for check in _drop_replaced_matrix_shells(named):
        key = (str(check.get("workflowName") or ""), str(check["name"]))
        groups.setdefault(key, []).append(check)
    latest: list[dict[str, Any]] = []
    for entries in groups.values():
        entries = _drop_superseded_cancels(entries)
        selection = _selection_key(entries)
        chosen = max(entries, key=selection)
        if _is_skip(chosen):
            # A skip/neutral run carries no verdict of its own. Report the
            # newest run that does, so an older failure stays visible and the
            # result never depends on iteration order.
            verdicts = [
                entry
                for entry in entries
                if not _is_skip(entry) and not _is_cancelled(entry)
            ]
            if verdicts:
                chosen = max(verdicts, key=selection)
                # A cancellation newer than that verdict is not laundered by
                # the skip either: it aborted a run the skip did not replace
                # with a verdict, so report it and fail closed. (A cancel with
                # no older verdict behind it still yields to the skip.)
                newer_cancels = [
                    entry
                    for entry in entries
                    if _is_cancelled(entry) and selection(entry) > selection(chosen)
                ]
                if newer_cancels:
                    chosen = max(newer_cancels, key=selection)
        latest.append(chosen)
    return passthrough + latest
