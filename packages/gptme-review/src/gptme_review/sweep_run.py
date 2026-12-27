"""One end-to-end sweep for a peer host: select, dispatch, review, classify.

Writer-port slice 4. ``run_sweep`` composes the shared pieces a host already
uses one by one: :func:`gptme_review.sweep.select_candidates`,
:func:`gptme_review.sweep.dispatch_reviews` and the outcome classifiers in
:mod:`gptme_review.sweep_outcome`. Each selected PR is reviewed by a
subprocess, ``python -m gptme_review.review OWNER/REPO N`` by default, so a
peer agent with its own identity and OpenRouter key can run a sweep without
any brain script.

Outcomes are classified from the reviewer's exit status and output, never from
run-ledger rows. A sharded review's per-shard ``llm_review_call`` skips
``log_run`` when a shard ``label`` is set, so the ledger does not hold one row
per review and cannot be used to count successes.

Out of scope (host policy; Bob's ``ai-review-sweep.py`` keeps them): REVIEW-key
budget preflight, OpenRouter outage and subscription routing, fallback engines,
alerts, reactions on success and self-merge.

    AI_REVIEW_REVIEWER_LOGIN=TimeToLearnAlice AI_REVIEW_MARKER_NAMESPACE=alice \\
        python -m gptme_review.sweep_run --repos ErikBjare/alice --authors any --post

Without ``--post`` the sweep is a dry run: each review runs with ``--dry-run``
and nothing is published. ``--failure-state`` is read so the preview quarantines
and backs off exactly as a real sweep would, but it is never written.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from gptme_review.core import is_deterministic_content_failure
from gptme_review.sweep import (
    DEFAULT_MIN_AGE_SECS,
    DispatchAdmission,
    GhCliHost,
    SweepConfig,
    SweepHost,
    _split_csv,
    dispatch_reviews,
    select_candidates,
    sweep_identity,
)
from gptme_review.sweep_outcome import (
    classify_all_failed_run,
    clear_failure,
    failure_reason,
    is_capacity_limited_review,
    is_deferred_review,
    is_quota_limited_review,
    is_superseded_review,
    is_too_large_review,
    is_unreadable_review,
    quarantined_head,
    quota_breaker_tripped,
    record_failure,
    run_process_group,
)

LOGIN_ENV = "AI_REVIEW_REVIEWER_LOGIN"
NAMESPACE_ENV = "AI_REVIEW_MARKER_NAMESPACE"
DEFAULT_REVIEW_TIMEOUT = 900.0
DEFAULT_DEADLINE_SECS = 3300.0
#: Seconds the reviewer's own deadline ends before the sweep's hard kill, so a
#: slow review winds down cleanly instead of dying mid-publish.
RUN_TIMEOUT_GRACE_SECS = 120.0

#: All-failed classes that do not make the sweep exit non-zero. Each is a
#: transient or per-PR condition that clears on its own (one failed PR, an
#: oversized diff, quota exhaustion, a consensus-capacity refusal, or a mix of
#: those), matching the production sweep. Only ``systemic`` is a broken reviewer.
_NON_SYSTEMIC = frozenset(
    {"singleton", "pr_local", "rate_limited", "capacity", "transient_mix"}
)

Runner = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def default_reviewer_cmd() -> tuple[str, ...]:
    return (sys.executable, "-m", "gptme_review.review")


@dataclass(frozen=True)
class SweepRunConfig:
    """What to sweep and how to run each review. No identity defaults."""

    sweep: SweepConfig
    repos: tuple[str, ...]
    reviewer_cmd: tuple[str, ...] = field(default_factory=default_reviewer_cmd)
    reviewer_args: tuple[str, ...] = ()
    workers: int = 1
    max_reviews: int | None = None
    review_timeout: float = DEFAULT_REVIEW_TIMEOUT
    deadline_secs: float = DEFAULT_DEADLINE_SECS


@dataclass
class SweepRunReport:
    """Accounting for one sweep. ``attempted`` includes deferred and superseded runs."""

    listing_failures: list[str] = field(default_factory=list)
    selected: int = 0
    quarantined: list[str] = field(default_factory=list)
    attempted: int = 0
    succeeded: int = 0
    deferred: int = 0
    unreadable: int = 0
    superseded: int = 0
    failures: list[dict] = field(default_factory=list)
    stop_reason: str | None = None
    all_failed_class: str | None = None
    repos: int = 0

    @property
    def exit_code(self) -> int:
        if self.repos and len(self.listing_failures) == self.repos:
            return 1
        if self.all_failed_class and self.all_failed_class not in _NON_SYSTEMIC:
            return 1
        return 0


class _Executor:
    """``DispatchHost`` that runs the reviewer subprocess and tallies outcomes."""

    def __init__(
        self,
        config: SweepRunConfig,
        report: SweepRunReport,
        failure_state: MutableMapping[str, object] | None,
        runner: Runner,
        now: datetime,
    ) -> None:
        self.config = config
        self.report = report
        self.failure_state = failure_state
        self.runner = runner
        self.now = now
        self.lock = threading.Lock()
        self.consecutive_quota = 0
        self.rate_limited = 0
        self.too_large = 0
        self.capacity = 0

    def admission(
        self, pr: dict, elapsed: float, already_started: bool
    ) -> DispatchAdmission:
        # The first review always starts; later ones need a full review's
        # worth of time left before the deadline.
        if already_started and (
            elapsed + self.config.review_timeout > self.config.deadline_secs
        ):
            return DispatchAdmission(reason="deadline")
        return DispatchAdmission()

    def stop_reason(self) -> str | None:
        with self.lock:
            if quota_breaker_tripped(self.consecutive_quota, self.report.succeeded):
                return "quota"
        return None

    def run_review(self, pr: dict) -> None:
        cmd = [
            *self.config.reviewer_cmd,
            pr["repo"],
            str(pr["number"]),
            *self.config.reviewer_args,
        ]
        # The reviewer keeps its own whole-review deadline (default 1800s). Left
        # alone, the hard kill below would land mid-review, possibly mid-publish.
        # Only the default reviewer is known to accept the flag.
        if self.config.reviewer_cmd == default_reviewer_cmd() and not any(
            a == "--run-timeout" or a.startswith("--run-timeout=")
            for a in self.config.reviewer_args
        ):
            budget = max(self.config.review_timeout - RUN_TIMEOUT_GRACE_SECS, 1.0)
            # An operator-configured shorter deadline still wins: the flag would
            # otherwise override the reviewer's env default and raise it.
            try:
                budget = min(budget, float(os.environ["AI_REVIEW_RUN_TIMEOUT_S"]))
            except (KeyError, ValueError):
                pass
            cmd += ["--run-timeout", f"{budget:g}"]
        try:
            proc = self.runner(cmd, self.config.review_timeout)
            rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            rc, stdout, stderr = None, "", "reviewer timed out"
        with self.lock:
            self._record(pr, rc, stdout or "", stderr or "")

    def _record(self, pr: dict, rc: int | None, stdout: str, stderr: str) -> None:
        report = self.report
        if rc == 0:
            report.succeeded += 1
            self.consecutive_quota = 0
            if self.failure_state is not None:
                clear_failure(self.failure_state, pr)
            return
        if is_deferred_review(rc, stderr):
            report.deferred += 1
            report.unreadable += is_unreadable_review(stderr)
            return
        if is_superseded_review(stderr):
            report.superseded += 1
            return
        # Classify from the reviewer's marker lines on stderr. Everything else on
        # either stream may be model-derived text: a PR that discusses rate
        # limiting must not trip the breaker, and one that quotes the superseded
        # message must not hide its own failure.
        reason = failure_reason(rc, stdout, stderr)
        limited = is_quota_limited_review(stderr)
        too_large = is_too_large_review(stderr)
        capacity = is_capacity_limited_review(stderr)
        self.consecutive_quota = self.consecutive_quota + 1 if limited else 0
        self.rate_limited += limited
        self.too_large += too_large
        self.capacity += capacity
        report.failures.append(
            {
                "repo": pr["repo"],
                "number": pr["number"],
                "head": pr.get("headRefOid"),
                "returncode": rc,
                "reason": reason,
                "rate_limited": limited,
                "too_large": too_large,
                "capacity": capacity,
            }
        )
        # Strike the head only when the failure belongs to this diff. A quota
        # or provider outage would otherwise quarantine every healthy head.
        if self.failure_state is not None and (
            too_large or is_deterministic_content_failure(reason)
        ):
            record_failure(self.failure_state, pr, self.now)


def run_sweep(
    config: SweepRunConfig,
    host: SweepHost,
    *,
    now: datetime | None = None,
    failure_state: MutableMapping[str, object] | None = None,
    runner: Runner = run_process_group,
    clock: Callable[[], float] = time.monotonic,
) -> SweepRunReport:
    """Select, review and classify one sweep across ``config.repos``.

    ``failure_state`` is the host's per-head failure mapping (see
    :func:`gptme_review.sweep_outcome.record_failure`); struck-out heads are
    skipped and the mapping is updated in place. Persisting it is the caller's
    job. Without it, every head is retried each sweep. A PR with a trusted
    review request (``requested_by``) is reviewed even when quarantined.
    """
    started = clock()
    now = now or datetime.now(UTC)
    report = SweepRunReport(repos=len(config.repos))
    pending: list[dict] = []
    for repo in config.repos:
        found = select_candidates(repo, config.sweep, host, now)
        if found is None:
            report.listing_failures.append(repo)
            continue
        for pr in found:
            if pr.get("unreviewable"):
                continue
            # An explicit "@login review" request overrides quarantine.
            if (
                failure_state is not None
                and not pr.get("requested_by")
                and quarantined_head(pr, failure_state, now)
            ):
                report.quarantined.append(f"{pr['repo']}#{pr['number']}")
                continue
            pending.append(pr)
    if config.max_reviews is not None:
        pending = pending[: config.max_reviews]
    report.selected = len(pending)
    if not pending:
        return report
    executor = _Executor(config, report, failure_state, runner, now)
    result = dispatch_reviews(
        pending, executor, workers=config.workers, started=started, clock=clock
    )
    report.attempted = result.attempted
    report.stop_reason = result.stop_reason
    # Deferred and superseded runs spent nothing; they are not attempts that
    # can fail, so they stay out of the all-failed denominator.
    spent = report.attempted - report.deferred - report.superseded
    report.all_failed_class = classify_all_failed_run(
        attempted=spent,
        failures=len(report.failures),
        rate_limit_failures=executor.rate_limited,
        too_large_failures=executor.too_large,
        capacity_failures=executor.capacity,
    )
    # Unreadable defers plus failures mean no readable outcome. A singleton or
    # transient failure must not silence an otherwise all-unreadable sweep.
    # Keep a systemic classification; successes and ordinary defers stay quiet.
    if (
        report.all_failed_class in (None, *_NON_SYSTEMIC)
        and report.unreadable
        and report.unreadable + len(report.failures) == report.attempted
    ):
        report.all_failed_class = "unreadable"
    return report


def _load_state(path: Path | None) -> dict[str, object] | None:
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        # JSONDecodeError and UnicodeDecodeError are both ValueErrors. A
        # truncated file must not stop every later sweep: start from empty
        # backoff state instead (it only throttles retries; losing it costs
        # one extra attempt per quarantined head).
        print(f"warning: ignoring unreadable {path}: {exc}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path, state: dict[str, object]) -> None:
    """Write via temp file + rename so a killed run cannot truncate the state."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--repos", nargs="+", required=True)
    parser.add_argument(
        "--authors",
        nargs="+",
        default=None,
        help="Only these PR authors; omit or pass 'any' to disable the filter",
    )
    parser.add_argument("--consensus-upgrade-repos", default="")
    parser.add_argument("--min-age-secs", type=int, default=DEFAULT_MIN_AGE_SECS)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--max-reviews", type=int, default=None)
    parser.add_argument("--review-timeout", type=float, default=DEFAULT_REVIEW_TIMEOUT)
    parser.add_argument("--deadline-secs", type=float, default=DEFAULT_DEADLINE_SECS)
    parser.add_argument(
        "--failure-state",
        type=Path,
        default=None,
        help="JSON file of per-head failures; enables backoff/quarantine",
    )
    parser.add_argument(
        "--post",
        action="store_true",
        help="Publish the reviews. Without it the sweep is a dry run: every "
        "reviewer gets --dry-run and nothing is posted; --failure-state is "
        "read for quarantine/backoff but never written",
    )
    args = parser.parse_args(argv)
    login = os.environ.get(LOGIN_ENV, "").strip()
    namespace = os.environ.get(NAMESPACE_ENV, "").strip()
    if not login or not namespace:
        print(
            f"error: set {LOGIN_ENV} and {NAMESPACE_ENV}; "
            "there is no default reviewer identity",
            file=sys.stderr,
        )
        return 2
    try:
        identity = sweep_identity(login, namespace)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    authors = None if args.authors in (None, ["any"]) else tuple(args.authors)
    config = SweepRunConfig(
        sweep=SweepConfig(
            identity=identity,
            authors=authors,
            consensus_upgrade_repos=frozenset(_split_csv(args.consensus_upgrade_repos)),
            min_age_secs=args.min_age_secs,
        ),
        repos=tuple(args.repos),
        reviewer_args=() if args.post else ("--dry-run",),
        workers=args.workers,
        max_reviews=args.max_reviews,
        review_timeout=args.review_timeout,
        deadline_secs=args.deadline_secs,
    )
    if not args.post:
        print("dry run: nothing is posted; pass --post to publish", file=sys.stderr)
    # A dry run reads the failure state so its selection, quarantine and summary
    # match a real sweep, but never writes it: its outcomes are not real reviews.
    state = _load_state(args.failure_state)
    try:
        report = run_sweep(config, GhCliHost(), failure_state=state)
    finally:
        # Strikes and clears recorded before an unexpected runner exception must
        # still be persisted, or the next sweep re-reviews heads that should be
        # quarantined or backed off.
        if args.post and args.failure_state is not None and state is not None:
            _save_state(args.failure_state, state)
    if report.listing_failures:
        print(f"LISTING FAILED: {', '.join(report.listing_failures)}", file=sys.stderr)
    for failure in report.failures:
        print(
            f"FAILED {failure['repo']}#{failure['number']}: {failure['reason']}",
            file=sys.stderr,
        )
    print(
        f"selected={report.selected} attempted={report.attempted} "
        f"succeeded={report.succeeded} deferred={report.deferred} "
        f"superseded={report.superseded} failed={len(report.failures)} "
        f"quarantined={len(report.quarantined)} stop={report.stop_reason or '-'} "
        f"all_failed={report.all_failed_class or '-'}"
    )
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
