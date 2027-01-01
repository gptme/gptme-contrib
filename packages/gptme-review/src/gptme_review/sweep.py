"""Portable sweep candidate selection, marker policy, and bounded dispatch.

Hosts own GitHub access, mergeability, outage probes, consensus-upgrade
repos, and reactions. This module decides which open PRs still need a
review, given an explicit reviewer identity. It has no brain checkout,
default agent login, or quota collector.

``dispatch_reviews`` schedules host callbacks with bounded concurrency. The
host owns admission policy, subprocess review execution, accounting, alerts,
self-merge and REVIEW-key budgets. ``python -m gptme_review.sweep --dry-run``
lists candidates through a thin ``gh`` host so a second agent can verify
identity and scope without copying brain scripts.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NamedTuple, Protocol

from gptme_review.core import (
    blocking_shortfall,
    check_status_is_green,
    is_review_only_blocker,
)
from gptme_review.logins import author_matches, bare_login
from gptme_review.marker_store import last_state_marker
from gptme_review.non_coverage import retry_due as non_coverage_retry_due
from gptme_review.round_cap import adjudication_spent

# Re-exported: one classifier for hosts that import it from either module.
from gptme_review.sweep_outcome import (
    classify_all_failed_run as classify_all_failed_run,
)

_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
_NAMESPACE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_DIFF_FILE_RE = re.compile(r"^\+\+\+ b/(.+)$")
# Consume JSON strings whole so their contents cannot terminate the marker.
_MARKER_JSON_RE = r'(\{(?:[^"]|"(?:\\.|[^"\\])*")*?\})'
_BENIGN_FILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(^|/)(uv|poetry|cargo|Cargo|yarn|pnpm|package-lock)\.lock(\.[a-z]+)?$"
    ),
    re.compile(r"(^|/)(package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml)$"),
    re.compile(r"(^|/)Gemfile\.lock$"),
    re.compile(r"(^|/)composer\.lock$"),
    re.compile(r"(^|/)CHANGELOG(\.[a-z]+)?$"),
    re.compile(r"(^|/)HISTORY(\.[a-z]+)?$"),
    re.compile(r"(^|/)RELEASES?(\.[a-z]+)?$"),
)

TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_REPO_OWNER_RE = re.compile(r"^https://github\.com/([^/]+)/[^/]+/")


@dataclass(frozen=True)
class TrustedAccount:
    """One person a host trusts by account, whatever GitHub calls their role.

    For a repo in a personal account GitHub has no read or triage role: to
    have an ``author_association`` the operator would need write access. So
    the host names them instead. Login and numeric id must both match, so a
    renamed or recreated account under the same login does not inherit it.
    *repo_owner* limits the entry to comments on that owner's repos (read
    from the comment's ``html_url``); ``None`` means everywhere.
    """

    login: str
    user_id: int
    repo_owner: str | None = None


#: No package default: a host names the people it trusts.
TRUSTED_ACCOUNTS: frozenset[TrustedAccount] = frozenset()


def is_trusted_author(
    comment: Mapping[str, object],
    trusted_associations: Collection[str] = TRUSTED_ASSOCIATIONS,
    trusted_accounts: Collection[TrustedAccount] = (),
) -> bool:
    """Whether *comment* comes from a trusted association or a trusted account.

    The one rule behind a review request, a rejecting reply and a disposition
    stamp. An account entry needs the login, the numeric id and the type
    ``User`` to match, so a bot or a lookalike does not count; a comment that
    lacks any of them is not trusted.
    """
    if str(comment.get("author_association") or "") in trusted_associations:
        return True
    if not trusted_accounts:
        return False
    user = comment.get("user")
    if not isinstance(user, Mapping) or user.get("type") != "User":
        return False
    login, user_id = user.get("login"), user.get("id")
    if not isinstance(login, str) or type(user_id) is not int:
        return False
    url = comment.get("html_url")
    owner_match = _REPO_OWNER_RE.match(url) if isinstance(url, str) else None
    for account in trusted_accounts:
        if account.user_id != user_id or account.login.casefold() != login.casefold():
            continue
        if account.repo_owner is None:
            return True
        if (
            owner_match
            and owner_match.group(1).casefold() == account.repo_owner.casefold()
        ):
            return True
    return False


REACTION_QUEUED = "eyes"
MAX_DEGRADED_CONSENSUS_ATTEMPTS = 2
# After the attempts above, one more consensus run on the same head once this
# much time has passed since the last one: a provider outage that took a pass
# down has usually ended by then, and without it a clean PR parks until a human
# reruns the review by hand.
DEGRADED_CONSENSUS_LATE_RETRY_AFTER = timedelta(hours=24)
DEFAULT_MIN_AGE_SECS = 180
SUBSCRIPTION_DEFERS_LIMIT = 3
_PATCH_PARSE_CAP = 200_000
_DUP_JACCARD_FLOOR = 0.3
_DUP_MIN_SHARED_HUNKS = 2
_DUP_MIN_SHARED_HUNKS_TIGHT = 1
_DUP_SMALLER_HUNK_CEILING = 2


@dataclass(frozen=True)
class DispatchAdmission:
    """A host's decision immediately before a review is submitted.

    No reason means admit. A reason stops the remaining queue unless ``defer``
    is true: an oversized PR can be skipped while smaller PRs still proceed.
    """

    reason: str | None = None
    defer: bool = False

    def __post_init__(self) -> None:
        if self.defer and not self.reason:
            raise ValueError("a deferred review needs an admission reason")


@dataclass(frozen=True)
class DispatchResult:
    """Scheduling accounting, not review success or merge evidence.

    ``attempted`` counts submitted callbacks. The host separately subtracts
    pre-spend deferrals/superseded heads and classifies review outcomes.
    Each input entry is either attempted, budget-skipped, size-deferred, or
    a duplicate. Duplicates are classified before admission, including in a
    stopped queue's tail; the first entry for each (repo, number) wins.
    """

    attempted: int
    budget_skipped: list[dict]
    size_deferred: list[dict]
    stop_reason: str | None
    duplicates: list[dict]


class DispatchHost(Protocol):
    """Explicit boundary between portable scheduling and host policy.

    ``admission`` and ``stop_reason`` run on the scheduler thread; ``run_review``
    runs on workers. Hosts synchronize mutable accounting shared by those
    callbacks. Admission owns timing/budget checks (including any first-review
    exception), and execution owns subprocess timeouts and publication hooks.
    """

    def admission(
        self, pr: dict, elapsed: float, already_started: bool
    ) -> DispatchAdmission: ...

    def run_review(self, pr: dict) -> None: ...

    def stop_reason(self) -> str | None: ...


def dispatch_reviews(
    selected: Sequence[dict],
    host: DispatchHost,
    *,
    workers: int = 1,
    started: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> DispatchResult:
    """Dispatch a selected queue with admission before *every* submission.

    ``started`` can include time already spent listing/admitting candidates.
    Observed stop signals prevent new submissions but drain existing workers.
    Breakers are polled before and after admission, not atomically with submit;
    strict spend reservations remain the host execution callback's job. Each
    (repo, number) is considered once per call, independent of worker timing:
    the first selected entry wins, even if it is deferred or its head is stale.
    Later sweeps may retry; the host still checks head freshness at execution.
    Unexpected callback exceptions propagate after the pool is joined; they
    are never converted into successful review outcomes.

    This function has no dry-run mode: a dry-run caller must only list its
    candidates, not call a dispatcher with side-effecting host callbacks.
    """
    if workers < 1:
        raise ValueError("workers must be at least 1")
    if started is None:
        started = clock()
    queue: list[dict] = []
    duplicates: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for pr in selected:
        key = (pr["repo"], pr["number"])
        if key in seen:
            duplicates.append(pr)
        else:
            seen.add(key)
            queue.append(pr)
    index = attempted = 0
    size_deferred: list[dict] = []
    stop_reason: str | None = None
    with ThreadPoolExecutor(max_workers=workers) as executor:
        in_progress: set[Future[None]] = set()
        while index < len(queue) or in_progress:
            while (
                stop_reason is None
                and index < len(queue)
                and len(in_progress) < workers
            ):
                stop_reason = host.stop_reason()
                if stop_reason is not None:
                    break
                pr = queue[index]
                admission = host.admission(pr, clock() - started, attempted > 0)
                if admission.reason is not None:
                    if admission.defer:
                        size_deferred.append(pr)
                        index += 1
                        continue
                    stop_reason = admission.reason
                    break
                # Admission may fetch budget state while another worker trips
                # the breaker. Do not launch on an already-observed stop.
                stop_reason = host.stop_reason()
                if stop_reason is not None:
                    break
                in_progress.add(executor.submit(host.run_review, pr))
                attempted += 1
                index += 1
            if not in_progress:
                break
            done, _ = wait(set(in_progress), return_when=FIRST_COMPLETED)
            for future in done:
                in_progress.remove(future)
                future.result()
    if stop_reason is None:
        stop_reason = host.stop_reason()
    return DispatchResult(
        attempted, queue[index:], size_deferred, stop_reason, duplicates
    )


class SweepIdentity(NamedTuple):
    """GitHub login the reviewer posts as, plus its marker namespace.

    ``login`` may be a GitHub App's REST spelling, ``slug[bot]``. Comparisons go
    through :mod:`gptme_review.logins`, which also accepts GraphQL's bare
    ``slug`` when the author is typed as a bot.

    A ``NamedTuple`` so importlib-loaded hosts can construct it without a
    ``sys.modules`` entry. Factory :func:`sweep_identity` validates values.
    """

    login: str
    marker_prefix: str

    def marker_re(self) -> re.Pattern[str]:
        return re.compile(
            rf"<!-- {re.escape(self.marker_prefix)} {_MARKER_JSON_RE} -->", re.DOTALL
        )

    def provisional_marker_re(self) -> re.Pattern[str]:
        return re.compile(
            rf"<!-- {re.escape(self.marker_prefix)}-publishing {_MARKER_JSON_RE} -->",
            re.DOTALL,
        )

    def trigger_re(self) -> re.Pattern[str]:
        # People mention an App by its bare slug, never ``@slug[bot]``.
        return re.compile(
            rf"(?im)^\s*@{re.escape(bare_login(self.login))}\s+review\s*$"
        )


def sweep_identity(login: str, marker_prefix: str) -> SweepIdentity:
    """Build an identity, failing closed on a malformed login or namespace."""
    if not _LOGIN_RE.match(bare_login(login)):
        raise ValueError(f"login={login!r} is not a GitHub login")
    if not _NAMESPACE_RE.match(marker_prefix):
        raise ValueError(f"marker_prefix={marker_prefix!r} must be a lowercase slug")
    return SweepIdentity(login=login, marker_prefix=marker_prefix)


@dataclass(frozen=True)
class SweepConfig:
    """Host-supplied scope. No package defaults for login, repos, or authors."""

    identity: SweepIdentity
    authors: tuple[str, ...] | None
    consensus_upgrade_repos: frozenset[str]
    min_age_secs: int = DEFAULT_MIN_AGE_SECS
    recall_boost_enabled: bool = False
    recall_boost_max_passes: int = 3
    subscription_defers_limit: int = SUBSCRIPTION_DEFERS_LIMIT
    trusted_associations: frozenset[str] = TRUSTED_ASSOCIATIONS
    #: People trusted by account on top of ``trusted_associations``.
    trusted_accounts: frozenset[TrustedAccount] = TRUSTED_ACCOUNTS
    #: Logins whose draft PRs are still reviewed (casefolded). Draft-first
    #: authors open PRs as drafts so heavy CI waits for ``ready_for_review``;
    #: their review has to run on the draft, before it is marked ready.
    draft_authors: frozenset[str] = frozenset()


class SweepHost(Protocol):
    """GitHub and policy inputs the candidate loop does not own.

    Optional (discovered via getattr, not required by this protocol):
    ``review_carries_to_head(repo, base_ref, marker_sha, head_sha) -> bool``
    proves a finished review still covers the current diff. Probe failures may
    return False; exceptions propagate without accepting unproven evidence.
    """

    def list_open_prs(self, repo: str) -> list[dict] | None:
        """Open PRs, or None when listing failed (distinct from empty)."""

    def pr_comments(self, repo: str, number: int) -> list[dict] | None:
        """Comments, or None on failure; unavailable state must not spend a review."""

    def pr_mergeability(self, repo: str, number: int) -> dict: ...

    def openrouter_unavailable(self) -> bool: ...

    def add_reaction(self, repo: str, comment_id: int, content: str) -> bool: ...

    def fetch_pr_files(self, repo: str, number: int) -> list[str]: ...

    def fetch_pr_patch(self, repo: str, number: int) -> str: ...

    def is_review_only_blocker(self, mergeability: Mapping[str, object]) -> bool: ...


def round_cap_decline_reason(mergeability: Mapping[str, object]) -> str:
    """Why a round-capped head was not adjudicated, for the sweep's log line."""
    if not mergeability:
        return "mergeability unavailable"
    reasons: list[str] = []
    mergeable = str(mergeability.get("mergeable") or "").upper()
    if mergeable != "MERGEABLE":
        reasons.append(f"mergeable={mergeable or 'missing'}")
    checks = mergeability.get("statusCheckRollup")
    if not isinstance(checks, list) or not checks:
        # An empty rollup is only a reason on its own: a head GitHub has not
        # finished computing also has no rollup yet.
        return "; ".join(reasons) or "no checks"
    not_green = [
        str(c.get("name") or c.get("context") or "?")
        for c in checks
        if isinstance(c, dict) and not check_status_is_green(c)
    ]
    if not_green:
        shown = ", ".join(not_green[:3])
        more = f" (+{len(not_green) - 3} more)" if len(not_green) > 3 else ""
        reasons.append(f"checks not green: {shown}{more}")
    if reasons:
        return "; ".join(reasons)
    return "not a review-only blocker"


def parse_ts(value: str) -> datetime | None:
    """Parse host timestamps, interpreting offset-free values as UTC."""
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, AttributeError, TypeError):
        return None
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def _is_reviewer_comment(
    comment: Mapping[str, object], identity: SweepIdentity
) -> bool:
    """Marker namespaces are public; only the configured author owns state."""
    return author_matches(comment.get("user"), identity.login)


def _newest_comments(
    comments: Sequence[Mapping[str, object]],
) -> list[Mapping[str, object]]:
    """Match the publisher's most-recently-updated marker authority."""
    return sorted(
        comments,
        key=lambda comment: parse_ts(
            str(comment.get("updated_at") or comment.get("created_at") or "")
        )
        or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )


def marker_payload(
    comments: Sequence[Mapping[str, object]], identity: SweepIdentity
) -> tuple[dict, dict | None]:
    """``(parsed marker JSON, the comment carrying it)`` — ``({}, None)`` if absent."""
    for comment in _newest_comments(comments):
        if not _is_reviewer_comment(comment, identity):
            continue
        found = last_state_marker(
            str(comment.get("body") or ""), identity.marker_prefix
        )
        if found and not found[0]:
            return found[1] or {}, dict(comment)
    return {}, None


def marker_state(
    comments: Sequence[Mapping[str, object]], identity: SweepIdentity
) -> tuple[str | None, str | None]:
    """``(reviewed head SHA, explicit requests served through timestamp)``."""
    for comment in _newest_comments(comments):
        if not _is_reviewer_comment(comment, identity):
            continue
        found = last_state_marker(
            str(comment.get("body") or ""), identity.marker_prefix
        )
        if found:
            state = found[1]
            if state is None:
                return None, None
            sha = str(state.get("sha") or "") or None
            served = state.get("served_through")
            if isinstance(served, str) and served:
                return sha, served
            if state.get("publishing_sha"):
                return sha, None
            updated = comment.get("updated_at")
            return sha, str(updated) if isinstance(updated, str) else None
    return None, None


def pending_review_request(
    comments: Sequence[Mapping[str, object]],
    marker_served_through: str | None,
    identity: SweepIdentity,
    *,
    trusted_associations: frozenset[str] = TRUSTED_ASSOCIATIONS,
    trusted_accounts: Collection[TrustedAccount] = (),
) -> dict | None:
    """Newest unserved ``@<login> review`` from a trusted author."""
    newest: dict | None = None
    newest_at: datetime | None = None
    served_at = parse_ts(marker_served_through) if marker_served_through else None
    trigger_re = identity.trigger_re()
    marker_re = identity.marker_re()
    for comment in comments:
        body = str(comment.get("body") or "")
        if not trigger_re.search(body):
            continue
        if _is_reviewer_comment(comment, identity) and marker_re.search(body):
            continue
        if not is_trusted_author(comment, trusted_associations, trusted_accounts):
            continue
        created_at = parse_ts(str(comment.get("created_at") or ""))
        if served_at is not None and created_at is not None and created_at <= served_at:
            continue
        # Compare instants, not strings: "+02:00" and "Z" stamps don't sort
        # lexically. An unparseable stamp still counts as a request but never
        # displaces a dated one.
        if newest is None or (
            created_at is not None and (newest_at is None or created_at > newest_at)
        ):
            newest, newest_at = dict(comment), created_at
    return newest


def marker_findings_non_blocking(marker: Mapping[str, object]) -> bool:
    """Whether every finding in the marker is settled, read from the marker alone.

    A finding is settled by a ``dispositions`` entry with a ``reason``, or by an
    explicit ``non_blocking: true`` P2 demotion. P0/P1 never inherit the demotion
    exemption. A disposition entry is written only from a stamped reply
    (``<ns>-disposition {...}``). A non-demoted thread replied to and resolved
    by hand, with no stamp, does satisfy the self-merge gate's live thread rule.
    This predicate still counts it as outstanding, so an unchanged head is not
    picked for a same-head evidence upgrade (gptme/gptme-contrib#2961). That is
    deliberate:

    * a bare reply has no reason: "will fix later" and "false positive" look the
      same, and ``dispositions`` is read downstream as an explicit settlement;
    * a same-head upgrade is a second paid pass on unchanged code, so only
      evidence someone recorded on purpose should select a PR for one;
    * the sweep reads issue comments only; it does not fetch review threads for
      every open PR on every pass.

    To make a hand-resolved finding count, have the host stamp a disposition
    reply into the marker, or ask for a review explicitly. This package ships no
    stamping command (Bob's deployment uses its own ``ai-review-dispose.py``,
    which is not in this repo). A changed head or a trusted review request is
    selected either way.
    """
    findings = marker.get("findings")
    if not isinstance(findings, list):
        return False
    if any(not isinstance(finding, dict) for finding in findings):
        return False
    dispositions = marker.get("dispositions")
    if not isinstance(dispositions, dict):
        dispositions = {}

    def _disposition(fp: object) -> str | None:
        entry = dispositions.get(fp) if isinstance(fp, str) else None
        if isinstance(entry, dict):
            reason = entry.get("reason")
            return str(reason) if reason else None
        return None

    return not blocking_shortfall(
        [
            {
                "fp": finding.get("fp"),
                "severity": finding.get("severity"),
                "isResolved": False,
                "replied": False,
                "superseded": False,
                "disposition": _disposition(finding.get("fp")),
                "non_blocking": finding.get("non_blocking") is True,
            }
            for finding in findings
        ],
        block_p2=True,
    )


def had_findings(marker: Mapping[str, object]) -> bool:
    score = marker.get("score")
    if isinstance(score, int) and score < 5:
        return True
    history = marker.get("history")
    if isinstance(history, list) and history:
        last = history[-1]
        if isinstance(last, dict):
            try:
                return int(last.get("findings") or 0) > 0
            except (TypeError, ValueError):
                return False
    return False


def recall_boost_passes(marker: Mapping[str, object], max_passes: int) -> int:
    history = marker.get("history")
    rounds = len(history) if isinstance(history, list) and history else 1
    cap = max(1, max_passes)
    if rounds < 2:
        return 1
    if rounds < 4:
        return min(2, cap)
    return cap


def _single_pass_is_complete_evidence(marker: Mapping[str, object]) -> bool:
    """Whether a marker's single-pass review is already merge evidence.

    Mirrors the merge gate's ``_consensus_shortfall`` for one pass: the pass and
    every one of its jobs answered, at the requested agreement threshold, is
    evidence (gptme/gptme-contrib#2457), so a second pass would only be spent to
    satisfy a count. A record that is missing the job or agreement fields cannot
    be read as complete. Outage coverage is published as "not merge evidence" and
    is excluded even though its counts are complete.
    """
    consensus = marker.get("consensus")
    if marker.get("outage_single_pass") or not isinstance(consensus, dict):
        return False

    def _int(key: str) -> int | None:
        value = consensus.get(key)
        return value if type(value) is int else None

    requested, answered = _int("requested"), _int("answered")
    jobs_requested, jobs_answered = _int("jobs_requested"), _int("jobs_answered")
    applied, asked = _int("min_agreement"), _int("min_agreement_requested")
    if requested is None or answered is None:
        return False
    if jobs_requested is None or jobs_answered is None:
        return False
    if applied is None or asked is None:
        return False
    return (
        requested == answered == 1
        and 0 < jobs_requested == jobs_answered
        and applied == asked == 1
    )


def needs_consensus_upgrade(
    marker: Mapping[str, object],
    head_sha: str,
    *,
    allow_non_blocking_findings: bool = False,
    current_diff_matches: bool = False,
    now: datetime | None = None,
) -> bool:
    """Whether a current first pass needs merge-gate evidence.

    A complete single pass is already the evidence the merge gate accepts, so it
    is not upgraded. A record that is missing, malformed or degraded still is —
    a second pass there is the cheapest way to get the missing evidence.
    ``current_diff_matches`` lets a host-proven carry satisfy freshness without
    another API call. It does not alter the marker-SHA-scoped history budget.

    A consensus run that lost passes is retried ``MAX_DEGRADED_CONSENSUS_ATTEMPTS``
    times, then once more when ``now`` is at least
    ``DEGRADED_CONSENSUS_LATE_RETRY_AFTER`` past the latest of those runs. The
    late retry needs a readable ``at`` on that history row, so a record without
    one stays exhausted, and it is not offered on a carried head.
    """
    marker_sha = str(marker.get("sha") or "")
    if not marker_sha or not (head_sha.startswith(marker_sha) or current_diff_matches):
        return False
    if marker.get("score") != 5 or marker.get("findings"):
        if not allow_non_blocking_findings:
            return False
        if not marker.get("findings") or not marker_findings_non_blocking(marker):
            return False
    consensus = marker.get("consensus")
    if not isinstance(consensus, dict):
        return True
    requested = consensus.get("requested")
    if not isinstance(requested, int):
        return True
    history = marker.get("history")
    history_rows = history if isinstance(history, list) else []
    if requested < 2:
        if _single_pass_is_complete_evidence(marker):
            return False
        rounds_on_head = sum(
            1
            for entry in history_rows
            if isinstance(entry, dict) and entry.get("sha") == marker_sha
        )
        return rounds_on_head <= MAX_DEGRADED_CONSENSUS_ATTEMPTS
    answered = consensus.get("answered")
    if not isinstance(answered, int) or answered >= requested:
        return False
    if not consensus.get("failures"):
        return False
    attempts: list[Mapping[str, object]] = []
    for entry in history_rows:
        if not isinstance(entry, dict) or entry.get("sha") != marker_sha:
            continue
        passes = entry.get("passes")
        if isinstance(passes, int) and passes >= 2:
            attempts.append(entry)
    if max(1, len(attempts)) < MAX_DEGRADED_CONSENSUS_ATTEMPTS:
        return True
    if now is None or len(attempts) != MAX_DEGRADED_CONSENSUS_ATTEMPTS:
        return False
    if not head_sha.startswith(marker_sha):
        # A carried head's next run is stamped with the *new* head, which starts
        # a fresh budget, so the retry would not be bounded to once per head.
        return False
    last_at = _history_at(attempts[-1])
    return last_at is not None and now - last_at >= DEGRADED_CONSENSUS_LATE_RETRY_AFTER


def _history_at(entry: Mapping[str, object]) -> datetime | None:
    """The ``at`` stamp ``review_main`` writes (``%Y-%m-%d %H:%M UTC``)."""
    value = entry.get("at")
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M UTC").replace(tzinfo=UTC)
    except ValueError:
        return None


def self_merge_eligible_from_marker(marker: Mapping[str, object]) -> bool:
    if not marker:
        return False
    if not marker_findings_non_blocking(marker):
        return False
    consensus = marker.get("consensus")
    if not isinstance(consensus, dict):
        return False
    if _single_pass_is_complete_evidence(marker):
        return True
    requested = consensus.get("requested")
    answered = consensus.get("answered")
    min_agreement = consensus.get("min_agreement")
    min_agreement_requested = consensus.get("min_agreement_requested", min_agreement)
    if not isinstance(requested, int) or not isinstance(answered, int):
        return False
    if requested < 2 or answered < requested:
        return False
    if not isinstance(min_agreement, int) or min_agreement < 2:
        return False
    if (
        isinstance(min_agreement_requested, int)
        and min_agreement_requested >= 2
        and min_agreement < min_agreement_requested
    ):
        return False
    return True


def is_benign_file(path: str) -> bool:
    if any(pat.search(path) for pat in _BENIGN_FILE_PATTERNS):
        return True
    if "/" not in path and "." not in path:
        return True
    return False


def hunks_from_patch(patch: str) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    current_file: str | None = None
    for line in patch.splitlines():
        if line.startswith("diff --git ") or line == "+++ /dev/null":
            current_file = None
            continue
        match = _DIFF_FILE_RE.match(line)
        if match:
            current_file = match.group(1)
            out.setdefault(current_file, set())
            continue
        if current_file is None:
            continue
        match = _HUNK_RE.match(line)
        if not match:
            continue
        try:
            start = int(match.group(1))
        except ValueError:
            continue
        out[current_file].add(start)
    return out


def is_likely_duplicate(
    files_a: set[str],
    hunks_a: dict[str, set[int]],
    files_b: set[str],
    hunks_b: dict[str, set[int]],
) -> bool:
    shared_files = files_a & files_b
    non_benign_shared = {path for path in shared_files if not is_benign_file(path)}
    if not non_benign_shared:
        return False
    shared_hunks = 0
    union_hunks = 0
    for path in non_benign_shared:
        ha = hunks_a.get(path, set())
        hb = hunks_b.get(path, set())
        shared_hunks += len(ha & hb)
        union_hunks += len(ha | hb)
    if union_hunks == 0 or shared_hunks == 0:
        return False
    jaccard = shared_hunks / union_hunks
    total_a = sum(len(v) for v in hunks_a.values())
    total_b = sum(len(v) for v in hunks_b.values())
    smaller_hunks = min(total_a, total_b)
    larger_hunks = max(total_a, total_b)
    if shared_hunks >= _DUP_MIN_SHARED_HUNKS and jaccard >= _DUP_JACCARD_FLOOR:
        return True
    if (
        shared_hunks >= _DUP_MIN_SHARED_HUNKS_TIGHT
        and jaccard >= _DUP_JACCARD_FLOOR
        and smaller_hunks <= _DUP_SMALLER_HUNK_CEILING
        and larger_hunks <= _DUP_SMALLER_HUNK_CEILING
    ):
        return True
    return False


def detect_duplicate_pairs(
    entries: list[dict], repo: str, host: SweepHost
) -> list[dict]:
    if len(entries) < 2:
        return entries
    files_by_number: dict[int, set[str]] = {}
    for entry in entries:
        files = set(host.fetch_pr_files(repo, int(entry["number"])))
        if files:
            files_by_number[int(entry["number"])] = files
    by_number = {int(e["number"]): e for e in entries}
    candidate_pairs: list[tuple[int, int]] = []
    numbers = list(files_by_number.keys())
    for i, a in enumerate(numbers):
        for b in numbers[i + 1 :]:
            if files_by_number[a] & files_by_number[b]:
                candidate_pairs.append((a, b))
    if not candidate_pairs:
        return entries
    hunks_by_number: dict[int, dict[str, set[int]]] = {}
    for number in {n for pair in candidate_pairs for n in pair}:
        patch = host.fetch_pr_patch(repo, number)
        # Missing/binary-only patches supply no overlap evidence. Never invent
        # a shared hunk from file names alone.
        hunks_by_number[number] = hunks_from_patch(patch)
    for a, b in candidate_pairs:
        if is_likely_duplicate(
            files_by_number[a],
            hunks_by_number[a],
            files_by_number[b],
            hunks_by_number[b],
        ):
            older_num, newer_num = (a, b) if a < b else (b, a)
            newer = by_number[newer_num]
            older = by_number[older_num]
            if "likely_duplicate_of" in newer:
                continue
            newer["likely_duplicate_of"] = older_num
            newer["likely_duplicate_repo"] = older["repo"]
            newer["likely_duplicate_title"] = older.get("title", "") or ""
    return entries


def select_candidates(
    repo: str,
    config: SweepConfig,
    host: SweepHost,
    now: datetime,
    *,
    dry_run: bool = False,
    subscription_defers: Mapping[str, Mapping[str, object]] | None = None,
) -> list[dict] | None:
    """Open PRs in ``repo`` that still need a review, or None if listing failed.

    Hosts may supply ``review_carries_to_head(repo, base_ref, marker_sha,
    head_sha)`` to recognize unchanged diffs after rebases. Only finished marker
    evidence is eligible; hosts without this optional method stay exact-head.
    Execution freshness and subscription/history budgets remain head-bound.
    """
    prs = host.list_open_prs(repo)
    if not isinstance(prs, list):
        return None

    identity = config.identity
    authors = (
        {author.casefold() for author in config.authors}
        if config.authors is not None
        else None
    )
    out: list[dict] = []
    draft_authors = {login.casefold() for login in config.draft_authors}
    for pr in prs:
        if pr.get("isDraft"):
            login = str((pr.get("author") or {}).get("login") or "")
            if login.casefold() not in draft_authors:
                continue
        head = str(pr.get("headRefOid") or "")
        if not head:
            continue
        if subscription_defers is not None:
            pr_key = f"{repo}#{pr['number']}"
            entry = subscription_defers.get(pr_key) or {}
            count_raw = entry.get("count")
            count = count_raw if isinstance(count_raw, int) else 0
            if entry.get("head") == head and count >= config.subscription_defers_limit:
                continue

        comments = host.pr_comments(repo, int(pr["number"]))
        if comments is None:
            continue
        seen, marker_served_through = marker_state(comments, identity)
        marker, marker_comment = marker_payload(comments, identity)
        same_diff = bool(seen and head.startswith(seen))
        review_carried = False
        carries = getattr(host, "review_carries_to_head", None)
        marker_sha = str(marker.get("sha") or "")
        base_ref = str(pr.get("baseRefName") or "")
        if (
            not same_diff
            and callable(carries)
            and base_ref
            and marker_sha
            and seen == marker_sha
            and "publishing_sha" not in marker
        ):
            # marker_payload skips provisional markers. Do not carry an older
            # finished result while a newer publication is still in progress,
            # even when both markers name the same SHA.
            latest_marker_comment = next(
                (
                    comment
                    for comment in _newest_comments(comments)
                    if _is_reviewer_comment(comment, identity)
                    and (
                        identity.marker_re().search(str(comment.get("body") or ""))
                        or identity.provisional_marker_re().search(
                            str(comment.get("body") or "")
                        )
                    )
                ),
                None,
            )
            if latest_marker_comment == marker_comment:
                review_carried = bool(carries(repo, base_ref, marker_sha, head))
                same_diff = review_carried
        requested = pending_review_request(
            comments,
            marker_served_through,
            identity,
            trusted_associations=config.trusted_associations,
            trusted_accounts=config.trusted_accounts,
        )

        if (
            marker.get("outage_single_pass")
            and same_diff
            and requested is None
            and host.openrouter_unavailable()
        ):
            continue

        review_can_upgrade = marker.get("engine") in {"llm", "agent", "subscription"}
        if authors is not None:
            login = ((pr.get("author") or {}).get("login")) or ""
            if login.casefold() not in authors and requested is None:
                continue
        updated = parse_ts(str(pr.get("updatedAt") or ""))
        if (
            updated
            and (now - updated).total_seconds() < config.min_age_secs
            and requested is None
        ):
            continue

        upgrade_allowed = (
            repo in config.consensus_upgrade_repos
            and requested is None
            and review_can_upgrade
        )
        consensus_upgrade = upgrade_allowed and needs_consensus_upgrade(
            marker, head, current_diff_matches=review_carried, now=now
        )
        if (
            upgrade_allowed
            and not consensus_upgrade
            and needs_consensus_upgrade(
                marker,
                head,
                allow_non_blocking_findings=True,
                current_diff_matches=review_carried,
                now=now,
            )
        ):
            consensus_upgrade = host.is_review_only_blocker(
                host.pr_mergeability(repo, int(pr["number"]))
            )
        needs_non_blocking_upgrade = (
            not upgrade_allowed
            and review_can_upgrade
            and bool(marker.get("findings"))
            and needs_consensus_upgrade(
                marker,
                head,
                allow_non_blocking_findings=True,
                current_diff_matches=review_carried,
                now=now,
            )
        )
        if (
            same_diff
            and requested is None
            and not consensus_upgrade
            and not needs_non_blocking_upgrade
        ):
            continue
        item = {"repo": repo, **pr}
        item["same_head_upgrade"] = bool(needs_non_blocking_upgrade and same_diff)
        if requested is not None:
            item["requested_by"] = ((requested.get("user") or {}).get("login")) or "?"
        if consensus_upgrade:
            item["consensus_upgrade"] = True
        item["is_fix_iteration"] = bool(seen and not same_diff and had_findings(marker))
        if (
            config.recall_boost_enabled
            and item["is_fix_iteration"]
            and requested is None
            and not consensus_upgrade
            and marker.get("engine") == "llm"
        ):
            boost = recall_boost_passes(marker, config.recall_boost_max_passes)
            if boost > 1:
                item["recall_boost"] = boost
        item["reviewed_sha"] = seen
        item["never_attempted"] = marker_comment is None
        item["all_findings_non_blocking"] = (
            marker_comment is not None and marker_findings_non_blocking(marker)
        )
        unreviewable = marker.get("unreviewable")
        if (
            isinstance(unreviewable, dict)
            and requested is None
            and not non_coverage_retry_due(unreviewable)
            and (u_sha := str(unreviewable.get("sha") or ""))
            and (
                head.startswith(u_sha)
                or (review_carried and marker_sha.startswith(u_sha))
            )
        ):
            # A round-capped head with green CI gets ONE adjudication review per
            # blocking streak instead of waiting for a maintainer: review_main
            # lifts the cap on the same condition. Other unreviewable reasons
            # stay quarantined, and so does a streak that already had its one.
            declined: str | None = None
            if unreviewable.get("reason") == "review_round_cap":
                if adjudication_spent(marker.get("history") or [], head):
                    declined = "adjudication already spent in this streak"
                else:
                    mergeability = host.pr_mergeability(repo, int(pr["number"]))
                    if host.is_review_only_blocker(mergeability):
                        item["round_cap_adjudication"] = True
                    else:
                        declined = round_cap_decline_reason(mergeability)
            if not item.get("round_cap_adjudication"):
                item["unreviewable"] = unreviewable
                if declined:
                    # Say why the cap was kept: a silent decline cannot tell a
                    # red check from GitHub's lazy ``mergeable: UNKNOWN``.
                    item["round_cap_declined"] = declined
        item["marker_comment_id"] = (marker_comment or {}).get("id")
        item["request_comment_id"] = (requested or {}).get("id")
        if not dry_run:
            if item["marker_comment_id"] and item["is_fix_iteration"]:
                host.add_reaction(repo, int(item["marker_comment_id"]), REACTION_QUEUED)
            if item["request_comment_id"]:
                host.add_reaction(
                    repo, int(item["request_comment_id"]), REACTION_QUEUED
                )
        out.append(item)

    detect_duplicate_pairs(out, repo, host)
    return out


def _gh_json(args: list[str], timeout: int = 60) -> object | None:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed: object = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    return parsed


def _gh_paginated_list(args: list[str], timeout: int = 60) -> list[dict] | None:
    parsed = _gh_json([*args, "--paginate", "--slurp"], timeout=timeout)
    if not isinstance(parsed, list):
        return None
    if all(isinstance(page, list) for page in parsed):
        items: list[object] = [item for page in parsed for item in page]
    else:
        items = list(parsed)
    return [item for item in items if isinstance(item, dict)]


class GhCliHost:
    """Default host for the dry-run CLI: live ``gh``, no alerts or self-merge."""

    def list_open_prs(self, repo: str) -> list[dict] | None:
        owner, name = repo.split("/", 1)
        pages = _gh_json(
            [
                "api",
                "graphql",
                "--paginate",
                "--slurp",
                "-f",
                "query=query($owner: String!, $name: String!, $endCursor: String) {"
                " repository(owner: $owner, name: $name) {"
                " pullRequests(states: OPEN, first: 100, after: $endCursor) {"
                " nodes { number headRefOid baseRefName isDraft updatedAt title author { login }"
                " additions deletions changedFiles }"
                " pageInfo { hasNextPage endCursor } } } }",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
            ]
        )
        if not isinstance(pages, list) or not pages:
            return None
        prs: list[dict] = []
        for page in pages:
            # Never turn a partial/failed GraphQL listing into an empty sweep.
            if not isinstance(page, dict) or page.get("errors"):
                return None
            try:
                nodes = page["data"]["repository"]["pullRequests"]["nodes"]
            except (KeyError, TypeError):
                return None
            if not isinstance(nodes, list) or any(
                not isinstance(node, dict) for node in nodes
            ):
                return None
            prs.extend(nodes)
        return prs

    def pr_comments(self, repo: str, number: int) -> list[dict] | None:
        return _gh_paginated_list(
            ["api", f"repos/{repo}/issues/{number}/comments"], timeout=60
        )

    def pr_mergeability(self, repo: str, number: int) -> dict:
        payload = _gh_json(
            [
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "mergeable,statusCheckRollup",
            ],
            timeout=30,
        )
        return payload if isinstance(payload, dict) else {}

    def openrouter_unavailable(self) -> bool:
        return False

    def add_reaction(self, repo: str, comment_id: int, content: str) -> bool:
        try:
            proc = subprocess.run(
                [
                    "gh",
                    "api",
                    "-X",
                    "POST",
                    f"repos/{repo}/issues/comments/{comment_id}/reactions",
                    "-f",
                    f"content={content}",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=45,
            )
        except subprocess.TimeoutExpired:
            return False
        return proc.returncode == 0

    def fetch_pr_files(self, repo: str, number: int) -> list[str]:
        payload = _gh_paginated_list(
            ["api", f"repos/{repo}/pulls/{number}/files?per_page=100"], timeout=30
        )
        if not isinstance(payload, list):
            return []
        return [
            str(item.get("filename"))
            for item in payload
            if isinstance(item, dict) and isinstance(item.get("filename"), str)
        ]

    def fetch_pr_patch(self, repo: str, number: int) -> str:
        try:
            proc = subprocess.run(
                ["gh", "pr", "diff", str(number), "--repo", repo],
                capture_output=True,
                text=True,
                check=False,
                timeout=45,
            )
        except subprocess.TimeoutExpired:
            return ""
        if proc.returncode != 0:
            return ""
        return str(proc.stdout)[:_PATCH_PARSE_CAP]

    def is_review_only_blocker(self, mergeability: Mapping[str, object]) -> bool:
        return is_review_only_blocker(mergeability)


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(item for item in re.split(r"[\s,]+", raw.strip()) if item)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--login",
        required=True,
        help="GitHub login this reviewer posts as (no package default)",
    )
    parser.add_argument(
        "--marker-namespace",
        required=True,
        help="Marker slug unique to this reviewer (lowercase)",
    )
    parser.add_argument("--repos", nargs="+", required=True)
    parser.add_argument(
        "--authors",
        nargs="+",
        default=None,
        help="Only these PR authors; omit or pass 'any' to disable the filter",
    )
    parser.add_argument(
        "--draft-authors",
        nargs="+",
        default=[],
        help="Review drafts by these logins too (default: skip all drafts)",
    )
    parser.add_argument(
        "--consensus-upgrade-repos",
        default="",
        help="Comma/whitespace list of repos allowed a same-head consensus upgrade",
    )
    parser.add_argument("--min-age-secs", type=int, default=DEFAULT_MIN_AGE_SECS)
    reaction_mode = parser.add_mutually_exclusive_group()
    reaction_mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="List candidates without reactions (default: on for this CLI)",
    )
    reaction_mode.add_argument(
        "--live-reactions",
        dest="dry_run",
        action="store_false",
        help="Allow queued-reaction writes; dry-run stays the default",
    )
    args = parser.parse_args(argv)
    identity = sweep_identity(args.login, args.marker_namespace)
    authors: tuple[str, ...] | None
    if args.authors is None or args.authors == ["any"]:
        authors = None
    else:
        authors = tuple(args.authors)
    config = SweepConfig(
        identity=identity,
        authors=authors,
        draft_authors=frozenset(args.draft_authors),
        consensus_upgrade_repos=frozenset(_split_csv(args.consensus_upgrade_repos)),
        min_age_secs=args.min_age_secs,
    )
    host = GhCliHost()
    now = datetime.now(UTC)
    dry_run = args.dry_run
    pending: list[dict] = []
    listing_failures: list[str] = []
    for repo in args.repos:
        found = select_candidates(repo, config, host, now, dry_run=dry_run)
        if found is None:
            listing_failures.append(repo)
            continue
        pending.extend(found)
    if listing_failures:
        print(
            f"LISTING FAILED for {len(listing_failures)}/{len(args.repos)} "
            f"repo(s): {', '.join(listing_failures)}",
            file=sys.stderr,
        )
    if len(listing_failures) == len(args.repos):
        return 1
    if not pending:
        print("no dispatchable PRs")
        return 0
    for pr in pending:
        flags = []
        if pr.get("requested_by"):
            flags.append(f"requested_by={pr['requested_by']}")
        if pr.get("consensus_upgrade"):
            flags.append("consensus_upgrade")
        if pr.get("never_attempted"):
            flags.append("never_attempted")
        if pr.get("unreviewable"):
            flags.append("unreviewable")
        if pr.get("round_cap_declined"):
            flags.append(f"adjudication declined: {pr['round_cap_declined']}")
        extra = f" ({', '.join(flags)})" if flags else ""
        print(f"{pr['repo']}#{pr['number']} {pr.get('headRefOid', '')[:12]}{extra}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
