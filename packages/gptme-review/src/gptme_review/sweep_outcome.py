"""Portable classification of one sweep review attempt's outcome.

``gptme_review.sweep.dispatch_reviews`` schedules host callbacks; each callback
runs the reviewer CLI and has to decide what the result means. This module holds
those decisions so a second sweep host (another agent with its own identity and
key) classifies failures the same way:

* quota/limiter exhaustion versus a broken reviewer, and the early-stop breaker;
* provider-level failures that should route away from the primary transport;
* superseded heads and deferrals, which are not failures at all;
* an all-failed run's alert class;
* per-head failure backoff and quarantine over a host-owned state mapping;
* a process-group runner so a timed-out review cannot leave a model session
  spending quota after the sweep has abandoned it.

Hosts own state storage, alerting, accounting and fallback policy. Nothing here
reads files, environment variables or an agent identity.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
from collections.abc import Mapping, MutableMapping, Sequence
from datetime import datetime, timedelta

from gptme_review.core import is_model_refusal, single_line  # noqa: F401
from gptme_review.shard import DEFERRED_SENTINEL, EXIT_DEFERRED

#: Quota exhaustion is transient infrastructure state, not a broken reviewer.
QUOTA_LIMIT_MARKERS = (
    "rate limit",
    "site-policy",
    "scraping github",
    "key limit exceeded",
    "daily limit",
    # OpenRouter's account-wide cap is worded differently from its per-key cap:
    # "Workspace daily budget of $10.00 exceeded" (HTTP 403). Without this the
    # openrouter_workspace_budget refusal reads as a systemic reviewer collapse
    # and the sweep unit exits 1 for a quota event that resets on a clock.
    "workspace daily budget",
    "openrouter_workspace_budget",
    "insufficient credits",
    "insufficient balance",
    "openrouter_credits",
    # Claude subscription exhaustion is worded as a *limit*, not a rate:
    # "You've hit your weekly limit · resets Dec 1, 6pm (UTC)" and
    # "You've hit your session limit · resets 9pm (UTC)". Neither contains
    # "rate limit", so before these markers a fully-quota-exhausted
    # subscription panel classified every review as a systemic failure and the
    # sweep unit exited 1 for 42h until the clock reset (2026-11-30).
    "weekly limit",
    "session limit",
    # Codex on a ChatGPT subscription: "You've hit your usage limit. ... try
    # again at Dec 21st, 2026 10:09 PM."
    "usage limit",
)

#: Prose markers alone lose this race: providers word exhaustion their own way
#: and OpenRouter passes upstream messages through verbatim. The status code does
#: not vary: 402 (payment required) and 429 (too many requests) are billing or
#: quota by definition, never a broken reviewer.
_QUOTA_HTTP_STATUS_RE = re.compile(r"\bhttp[ _-]?(?:402|429)\b")

#: Failures that identify the primary transport rather than a particular PR. A
#: concurrent sweep can have several successful jobs while one request hangs;
#: requiring every selected PR to fail would make a fallback dead exactly when
#: bounded concurrency masks a provider outage with partial success.
PRIMARY_PROVIDER_FAILURE_MARKERS = (
    "openrouter did not respond",
    "openrouter timed out",
    "openrouter http",
    "openrouter request failed:",
)

#: Consecutive quota-limited failures that mean the limiter itself is tripped.
#: Two in a row can be two providers being independently unlucky; three with
#: zero successes cannot.
QUOTA_BREAKER_CONSECUTIVE = 3

#: The reviewer names the OpenRouter provider in its empty-content error:
#: ``The provider ('Io Net') returned no answer``.
_FAILED_PROVIDER_RE = re.compile(r"provider \('([^']+)'\)")

#: The reviewer refuses to publish when the PR head moves mid-review. That is the
#: reviewer working correctly; the next sweep reviews the new head. This is the
#: prose of that refusal, matched as a substring by :func:`is_superseded_head`;
#: new hosts match :data:`SUPERSEDED_MARKER` via :func:`is_superseded_review`.
SUPERSEDED_HEAD_MARKER = "while this review was running"

#: The per-PR reviewer prints this line when a head is permanently unreviewable
#: because its diff is too large. Match this dedicated marker instead of scanning
#: arbitrary output for ``too_large``: a traceback, a logged prompt or the review
#: text of a PR that touches this code must not strike a healthy head.
TOO_LARGE_MARKER = "gptme-review: unreviewable too_large"

#: Printed the same way, for the same reason, where the failure is raised: the
#: head moved, quota ran out, or routing found too few reviewer families.
SUPERSEDED_MARKER = "gptme-review: superseded head"
QUOTA_MARKER = "gptme-review: quota limited"
CAPACITY_MARKER = "gptme-review: capacity shortfall"
#: A deferral because the PR itself could not be read. ``gh_json`` returns None
#: for quota, a 404, an auth failure or a broken ``gh`` alike, so a sweep whose
#: every attempt defers this way is a broken read path, not a quiet queue.
UNREADABLE_MARKER = "gptme-review: unreadable pr"

#: Model output quoted (as a ``repr``) inside a reviewer error. A response that
#: discusses rate limits but fails to parse is not a quota failure.
_BALANCED_EXCERPT_RE = re.compile(
    r"""(?:\b(?:head|tail)=|output unparseable: )(?P<q>['"])(?:\\.|(?!(?P=q)).)*(?P=q)""",
    re.DOTALL,
)

#: The same, for an excerpt whose closing quote was lost to message truncation.
#: Bounded at a clause separator or a newline: an unclosed excerpt must not
#: swallow a sibling provider's real cause in an aggregated error
#: (``"... 'x; b: ... rate limit exceeded"``). The balanced form runs first, so
#: a quoted ``;`` inside a complete excerpt is never mistaken for that boundary.
_UNCLOSED_EXCERPT_RE = re.compile(
    r"""(?:\b(?:head|tail)=|output unparseable: )(?P<q>['"])(?:\\.|(?!(?P=q)).)*?(?=;|\n|\Z)""",
    re.DOTALL,
)

#: How long a failed head is deprioritized, and how many failures on one head
#: quarantine it until the backoff lapses.
DEFAULT_FAILURE_BACKOFF = timedelta(hours=6)
DEFAULT_QUARANTINE_STRIKES = 3


def is_quota_limited(text: str) -> bool:
    lowered = (text or "").lower()
    if _QUOTA_HTTP_STATUS_RE.search(lowered):
        return True
    return any(marker in lowered for marker in QUOTA_LIMIT_MARKERS)


def is_primary_provider_failure(failure: Mapping[str, object]) -> bool:
    """Should this failure route the next attempt away from the primary engine?

    A refusal is the model or provider declining, not a property of the diff, so
    it counts too. Oversized PRs and non-``llm`` engines never do.
    """
    if failure.get("engine") != "llm" or failure.get("too_large"):
        return False
    reason = str(failure.get("reason") or "").lower()
    return (
        bool(failure.get("rate_limited"))
        or is_model_refusal(reason)
        or any(marker in reason for marker in PRIMARY_PROVIDER_FAILURE_MARKERS)
    )


def quota_breaker_tripped(consecutive_quota_failures: int, successes: int) -> bool:
    """Stop the sweep early? Only when nothing at all has gone through.

    A single success proves the path works, so later quota failures are
    per-PR/per-provider noise and the run should keep going.
    """
    return successes == 0 and consecutive_quota_failures >= QUOTA_BREAKER_CONSECUTIVE


def is_superseded_head(stderr_text: str) -> bool:
    """Substring form, for hosts that predate :func:`is_superseded_review`."""
    return SUPERSEDED_HEAD_MARKER in (stderr_text or "")


def _has_marker_line(stderr_text: str, marker: str) -> bool:
    # A whole line, not a substring: review_main echoes model-derived text
    # (misquoted findings, suppressed bodies) on stderr, and a finding that
    # quotes a marker must not change how the run is classified.
    return any(line.strip() == marker for line in (stderr_text or "").splitlines())


def is_too_large_review(stderr_text: str) -> bool:
    """Did the reviewer refuse this diff as permanently too large?"""
    return _has_marker_line(stderr_text, TOO_LARGE_MARKER)


def is_superseded_review(stderr_text: str) -> bool:
    """Did the reviewer refuse to publish because the head moved?"""
    return _has_marker_line(stderr_text, SUPERSEDED_MARKER)


def is_quota_limited_review(stderr_text: str) -> bool:
    """Did the reviewer report that quota or a rate limit stopped it?"""
    return _has_marker_line(stderr_text, QUOTA_MARKER)


def is_unreadable_review(stderr_text: str) -> bool:
    """Did the reviewer defer because it could not read the PR at all?"""
    return _has_marker_line(stderr_text, UNREADABLE_MARKER)


def is_capacity_limited_review(stderr_text: str) -> bool:
    """Did the reviewer report too few independent reviewer families?"""
    return _has_marker_line(stderr_text, CAPACITY_MARKER)


def print_error(message: str) -> None:
    """Print a fatal reviewer error to stderr, preceded by its marker lines.

    Only for error text: prose classification is safe here, where the message is
    known to be the failure, and nowhere downstream. Markers come first because
    :func:`failure_reason` reports the last stderr line.
    """
    prose = _BALANCED_EXCERPT_RE.sub("", message)
    prose = _UNCLOSED_EXCERPT_RE.sub("", prose)
    if is_quota_limited(prose):
        print(QUOTA_MARKER, file=sys.stderr)
    if is_subscription_capacity_shortfall(prose):
        print(CAPACITY_MARKER, file=sys.stderr)
    print(single_line(message), file=sys.stderr)


def failed_provider(stderr_text: str) -> str | None:
    m = _FAILED_PROVIDER_RE.search(stderr_text or "")
    return m.group(1) if m else None


def failure_reason(
    returncode: int | None, stdout: str | None, stderr: str | None
) -> str:
    """Why the reviewer failed, without ever losing the exit status.

    A bare ``no output`` collapses an OOM SIGKILL, a service stop and a clean
    non-zero exit into one shape; the signal name keeps them distinguishable.
    """
    # Whitespace-only stderr must not hide the cause printed on stdout.
    text = (stderr or "").strip() or (stdout or "").strip()
    tail = text.splitlines()
    last = tail[-1] if tail else None
    if returncode is not None and returncode < 0:
        try:
            name = signal.Signals(-returncode).name
        except ValueError:
            name = f"signal {-returncode}"
        # Progress lines on stdout are not the cause of a kill; keep the signal.
        if last:
            return f"killed by {name} (exit {returncode}): {last}"
        return f"killed by {name} (exit {returncode}) with no output"
    if last:
        return last
    return f"exited {returncode} with no output"


def is_deferred_review(returncode: int | None, stderr: str | None) -> bool:
    """The reviewer declined to start (budget/wall clock); nothing was spent."""
    return returncode == EXIT_DEFERRED and DEFERRED_SENTINEL in (stderr or "")


def is_subscription_capacity_shortfall(text: str) -> bool:
    """The consensus routing contract refused the request before any spend.

    Matches the refusal ``gptme_review.routing`` raises when too few independent
    reviewer families are admitted.
    """
    lowered = (text or "").lower()
    return "independent reviewer" in lowered and "are available" in lowered


def classify_all_failed_run(
    *,
    attempted: int,
    failures: int,
    rate_limit_failures: int,
    too_large_failures: int,
    capacity_failures: int = 0,
) -> str | None:
    """Classify an all-failed sweep for alerting and exit policy.

    Returns ``None`` unless every attempted review failed. A singleton miss is
    noisy but not systemic; reserve ``systemic`` for multi-review collapse that
    no known transient class explains. A collapse explained only by a mix of
    known classes that includes a capacity refusal is ``transient_mix``.
    """
    if not attempted or failures != attempted:
        return None
    if attempted == 1:
        return "singleton"
    if rate_limit_failures == attempted:
        return "rate_limited"
    if too_large_failures == attempted or (
        rate_limit_failures + too_large_failures == attempted
    ):
        return "pr_local"
    if capacity_failures == attempted:
        return "capacity"
    if rate_limit_failures + too_large_failures + capacity_failures == attempted:
        return "transient_mix"
    return "systemic"


def failure_key(pr: Mapping[str, object]) -> str:
    return f"{pr['repo']}#{pr['number']}"


def _current_head_row(
    pr: Mapping[str, object], state: Mapping[str, object]
) -> Mapping[str, object] | None:
    row = state.get(failure_key(pr))
    if not isinstance(row, Mapping) or row.get("head") != pr.get("headRefOid"):
        return None
    return row


def recently_failed(
    pr: Mapping[str, object],
    state: Mapping[str, object],
    now: datetime,
    *,
    backoff: timedelta = DEFAULT_FAILURE_BACKOFF,
) -> bool:
    """True when this PR's current head failed a review within ``backoff``."""
    row = _current_head_row(pr, state)
    if row is None:
        return False
    try:
        return now - datetime.fromisoformat(str(row.get("at"))) < backoff
    except (TypeError, ValueError):
        return False


def failure_count(pr: Mapping[str, object], state: Mapping[str, object]) -> int:
    """How many times this PR's current head has failed; 0 if the head changed."""
    row = _current_head_row(pr, state)
    if row is None:
        return 0
    try:
        count = row.get("count") or 0
        return int(count)  # type: ignore[call-overload,no-any-return]
    except (TypeError, ValueError):
        return 0


def quarantined_head(
    pr: Mapping[str, object],
    state: Mapping[str, object],
    now: datetime,
    *,
    backoff: timedelta = DEFAULT_FAILURE_BACKOFF,
    strikes: int = DEFAULT_QUARANTINE_STRIKES,
) -> bool:
    """True when this head has struck out and the backoff has not lapsed.

    A human review request overriding quarantine is host policy, so this stays a
    pure ``(pr, state, now)`` check.
    """
    return recently_failed(pr, state, now, backoff=backoff) and (
        failure_count(pr, state) >= strikes
    )


def record_failure(
    state: MutableMapping[str, object], pr: Mapping[str, object], now: datetime
) -> None:
    """Count one more failure on the PR's current head; a new head restarts at 1."""
    key = failure_key(pr)
    prev = state.get(key)
    prev_row = prev if isinstance(prev, Mapping) else {}
    head = pr.get("headRefOid")
    count = failure_count(pr, state) + 1 if prev_row.get("head") == head else 1
    state[key] = {"head": head, "at": now.isoformat(), "count": count}


def clear_failure(state: MutableMapping[str, object], pr: Mapping[str, object]) -> bool:
    """Forget the PR's failure row. Returns whether anything was removed."""
    return state.pop(failure_key(pr), None) is not None


def run_process_group(
    cmd: Sequence[str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run a reviewer in its own process group and kill the whole group on timeout.

    Agent-engine reviews spawn a model session. Killing only the direct child
    leaves that descendant spending quota after the sweep has abandoned it.
    ``TimeoutExpired`` is re-raised with the captured output attached.
    """
    with subprocess.Popen(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # the group finished between timeout and cleanup
            stdout, stderr = proc.communicate()
            # TimeoutExpired stores bytes even when the process uses text mode.
            exc.output, exc.stderr = stdout.encode(), stderr.encode()
            raise
        return subprocess.CompletedProcess(list(cmd), proc.returncode, stdout, stderr)
