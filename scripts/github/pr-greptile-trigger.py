#!/usr/bin/env python3
"""PR Greptile Review Trigger — batch-trigger safe Greptile review requests.

Scans open PRs authored by the authenticated user, identifies which ones are
actionable (`needs-re-review`), and routes triggers through greptile-helper.sh.
Designed to pre-populate re-reviews without reintroducing review-spam regressions.

Only triggers re-reviews on repos where Greptile is likely installed. Initial
reviews are auto-triggered by Greptile when a PR is opened — this script handles
re-reviews after new commits land on a previously-reviewed PR, plus a bounded
fallback: an unreviewed PR older than ``GREPTILE_INITIAL_GRACE_MINS`` (default
45) gets the helper's single initial-review request, so a repo-wide auto-review
outage does not leave PRs unreviewed indefinitely.

Usage:
    python3 scripts/github/pr-greptile-trigger.py              # Dry-run (show what would trigger)
    python3 scripts/github/pr-greptile-trigger.py --execute     # Actually trigger re-reviews
    python3 scripts/github/pr-greptile-trigger.py --status      # Show Greptile review status
    python3 scripts/github/pr-greptile-trigger.py --repo gptme/gptme  # Filter to one repo

Environment:
    GREPTILE_REPOS  Comma-separated list of repos to scan. Overrides the built-in
                    defaults when set. Example:
                    GREPTILE_REPOS=gptme/gptme,gptme/gptme-contrib python3 ...

Exit codes:
    0  All helper requests handled without error (including safe skips), or nothing to do.
    1  Partial failure — at least one helper request succeeded, at least one failed.
    2  Total failure — all helper requests failed, or unrecoverable error
       (auth failure, helper unavailable).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Default repos where Greptile is likely installed (gptme ecosystem).
# Override with GREPTILE_REPOS env var or --repo CLI flag.
DEFAULT_GREPTILE_REPOS = [
    "gptme/gptme",
    "gptme/gptme-contrib",
    "gptme/gptme-agent-template",
    "gptme/gptme-cloud",
]

# `needs-re-review` is the primary actionable state; `stale` is kept because it
# represents a stuck re-review cycle that may need a safe retry.
#
# Critically, `none` is NOT actionable. Treating `none` as actionable risks
# reintroducing manual initial-review triggers if the helper ever regresses or a
# legacy caller returns `none` for an unreviewed PR. Initial reviews must remain
# auto-triggered by Greptile.
ACTIONABLE_STATES = {"stale", "needs-re-review"}

# `awaiting-initial-review` becomes actionable only after this grace window.
# Greptile auto-reviews new PRs in 1-9 min; greptile-helper.sh posts exactly one
# initial-review request after its own GREPTILE_INITIAL_GRACE_MINS (default 45).
# Before this, the caller must stay hands-off or it races the vendor.
#
# Why this exists: the helper's fallback (PR #1385) is only reachable from the
# self-merge path or a manual invocation. This batch caller previously skipped
# every unreviewed PR forever, so a repo-wide auto-review outage left PRs
# unreviewed until a human noticed (2026-11-21: 4 PRs sat 17h in
# gptme/gptme-contrib while the darkness check fired for 20 hours).
_initial_grace = os.environ.get("GREPTILE_INITIAL_GRACE_MINS", "45")
# Match the helper's non-negative ASCII-integer setting, including its fallback.
if not (_initial_grace.isascii() and _initial_grace.isdigit()):
    _initial_grace = "45"
INITIAL_REVIEW_GRACE_MINUTES = int(_initial_grace)

SAFE_HELPER = Path(__file__).with_name("greptile-helper.sh")


@dataclass
class PRInfo:
    repo: str
    number: int
    title: str
    url: str
    review_state: str
    created_at: str | None = None


def _parse_created_at(created_at: str | None) -> datetime | None:
    """Parse a GitHub ISO-8601 timestamp, returning None if unusable."""
    if not created_at:
        return None
    try:
        return datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return None


def _pr_age_minutes(pr: PRInfo, now: datetime | None = None) -> float | None:
    """Age of a PR in minutes, or None when the timestamp is missing/unparseable."""
    created = _parse_created_at(pr.created_at)
    if created is None:
        return None
    now = now or datetime.now(timezone.utc)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (now - created).total_seconds() / 60.0


def is_actionable(pr: PRInfo, now: datetime | None = None) -> bool:
    """Whether this caller should trigger Greptile for *pr*.

    Re-reviews are always actionable. An initial review is actionable only once
    the PR has outlived the grace window, because the helper posts at most one
    initial-review request and the caller must not race Greptile's auto-review.

    A PR with no parseable ``created_at`` is NOT actionable: fail safe against
    spam rather than guessing that an unreviewed PR is old.
    """
    if pr.review_state in ACTIONABLE_STATES:
        return True
    if pr.review_state != "awaiting-initial-review":
        return False
    age = _pr_age_minutes(pr, now)
    return age is not None and age >= INITIAL_REVIEW_GRACE_MINUTES


def run_gh(args: list[str], timeout: int = 30) -> str:
    """Run a gh CLI command and return stdout."""
    try:
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            if result.stderr:
                print(f"[gh error] {result.stderr.strip()}", file=sys.stderr)
            return ""
        return result.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return ""


def get_gh_user() -> str:
    """Get the authenticated GitHub username."""
    return run_gh(["api", "user", "-q", ".login"]) or ""


def fetch_prs(repo: str, author: str) -> list[dict[str, Any]] | None:
    """Fetch open PRs for a repo authored by *author*.

    Returns:
        list  — PRs found (may be empty if the repo truly has none open)
        None  — hard failure (gh not authenticated, timed out, gh CLI missing)
    """
    raw = run_gh(
        [
            "pr",
            "list",
            "--repo",
            repo,
            "--author",
            author,
            "--state",
            "open",
            "--json",
            "number,title,url,createdAt",
        ]
    )
    if not raw:
        print(
            f"[warn] Failed to fetch PRs for {repo}: gh returned empty output"
            " (possible auth failure, timeout, or gh CLI not installed)",
            file=sys.stderr,
        )
        return None
    try:
        prs: list[dict[str, Any]] = json.loads(raw)
        for p in prs:
            p["repo"] = repo
        return prs
    except json.JSONDecodeError as e:
        print(
            f"[warn] Failed to parse JSON from `gh pr list` for {repo}: {e}",
            file=sys.stderr,
        )
        return None


def _helper_cmd(
    command: str, repo: str, pr_number: int
) -> subprocess.CompletedProcess[str] | None:
    """Run greptile-helper.sh.

    Returns None on timeout so a single hung helper invocation doesn't abort the
    whole batch.
    """
    try:
        return subprocess.run(
            ["bash", str(SAFE_HELPER), command, repo, str(pr_number)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None


def review_state_for_pr(repo: str, pr_number: int) -> str:
    """Return the helper's review state for a PR."""
    if not SAFE_HELPER.exists():
        return "error"
    result = _helper_cmd("status", repo, pr_number)
    if result is None or result.returncode != 0:
        return "error"
    return result.stdout.strip() or "error"


def trigger_greptile(repo: str, pr_number: int) -> tuple[bool, str]:
    """Request a review; True means the helper handled it, possibly by safely skipping."""
    if not SAFE_HELPER.exists():
        return False, "helper-missing"
    result = _helper_cmd("trigger", repo, pr_number)
    if result is None:
        return False, "helper-timeout"
    output = result.stdout.strip()
    return result.returncode == 0, output


def resolve_repos(repo_arg: str | None) -> list[str]:
    """Return the list of repos to scan, in priority order."""
    if repo_arg:
        return [repo_arg]
    env_repos = os.environ.get("GREPTILE_REPOS", "").strip()
    if env_repos:
        return [r.strip() for r in env_repos.split(",") if r.strip()]
    return list(DEFAULT_GREPTILE_REPOS)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually trigger re-reviews (default is dry-run)",
    )
    parser.add_argument(
        "--status", action="store_true", help="Show Greptile review status for all PRs"
    )
    parser.add_argument("--repo", help="Filter to a specific repo (owner/name)")
    parser.add_argument(
        "--author",
        help="GitHub username to filter PRs by (default: authenticated user)",
    )
    return parser


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return _build_parser().parse_args(argv)


def _run(args: argparse.Namespace) -> int:
    author = args.author or get_gh_user()
    if not author:
        print(
            "Error: could not determine GitHub user. Is gh CLI authenticated?",
            file=sys.stderr,
        )
        return 2

    repos = resolve_repos(args.repo)

    # Fetch all open PRs
    all_prs: list[PRInfo] = []
    fetch_errors = 0
    for repo in repos:
        prs = fetch_prs(repo, author)
        if prs is None:  # hard fetch failure (auth, timeout, missing gh)
            fetch_errors += 1
            continue
        for raw_pr in prs:
            review_state = review_state_for_pr(repo, int(raw_pr["number"]))
            all_prs.append(
                PRInfo(
                    repo=repo,
                    number=int(raw_pr["number"]),
                    title=str(raw_pr["title"]),
                    url=str(raw_pr["url"]),
                    review_state=review_state,
                    created_at=raw_pr.get("createdAt"),
                )
            )

    if not all_prs:
        if fetch_errors == len(repos):
            print(
                "Error: could not fetch PRs from any configured repo "
                "(gh auth failure, timeout, or gh CLI not installed).",
                file=sys.stderr,
            )
            return 2
        elif fetch_errors > 0:
            print(
                f"Error: could not fetch PRs from {fetch_errors}/{len(repos)} repos; "
                "no PRs found in the remaining repos — some PRs may have been missed.",
                file=sys.stderr,
            )
            return 2
        print("No open PRs found in Greptile-enabled repos.")
        return 0

    if fetch_errors > 0:
        print(
            f"[warn] Could not fetch PRs from {fetch_errors}/{len(repos)} repo(s); "
            "some PRs may have been missed (see above warnings).",
            file=sys.stderr,
        )

    # Categorize
    now = datetime.now(timezone.utc)
    reviewed = [p for p in all_prs if p.review_state == "already-reviewed"]
    actionable = [p for p in all_prs if is_actionable(p, now)]
    in_progress = [p for p in all_prs if p.review_state == "in-progress"]
    awaiting = [
        p
        for p in all_prs
        if p.review_state == "awaiting-initial-review" and not is_actionable(p, now)
    ]
    none_state = [p for p in all_prs if p.review_state == "none"]
    # The helper's trigger caps are spent: nothing is running and nothing may be
    # posted, so this is a deliberate skip, not an error.
    backoff = [p for p in all_prs if p.review_state == "backoff"]
    errors = [p for p in all_prs if p.review_state == "error"]

    if args.status:
        if args.execute:
            print("[warn] --execute is ignored when --status is set", file=sys.stderr)
        print(f"Greptile Review Status — {len(all_prs)} PRs\n")
        print(f"  ✅ Reviewed: {len(reviewed)}")
        print(f"  🔄 Actionable: {len(actionable)}")
        print(f"  ⏳ In progress: {len(in_progress)}")
        print(f"  🆕 Awaiting initial: {len(awaiting)}")
        if none_state:
            print(f"  ⬜ Legacy (none): {len(none_state)}")
        if backoff:
            print(f"  🛑 Trigger cap reached: {len(backoff)}")
        print(f"  ❌ Errors: {len(errors)}")
        print()
        for pr in all_prs:
            state = pr.review_state
            if state == "already-reviewed":
                status = "✅ already reviewed"
            elif state == "needs-re-review":
                status = "🔄 needs re-review"
            elif state == "in-progress":
                status = "⏳ trigger in progress"
            elif state == "awaiting-initial-review":
                status = (
                    "🆕 initial review due"
                    if is_actionable(pr, now)
                    else "⏳ awaiting Greptile auto-review"
                )
            elif state == "stale":
                status = "⚠️ stale trigger"
            elif state == "none":
                status = "⬜ no review (legacy)"
            elif state == "backoff":
                status = "🛑 trigger cap reached (backoff)"
            else:
                status = "❌ helper error"
            print(f"  {pr.repo}#{pr.number}: {status} — {pr.title[:60]}")
        return 0

    if not actionable:
        if errors:
            print(
                f"[warn] Could not determine Greptile status for {len(errors)} PR(s) "
                "(helper missing or errored).",
                file=sys.stderr,
            )
            if not reviewed and not in_progress and not awaiting and not backoff:
                return 2
        subject = "All other PRs are" if backoff else "All PRs are"
        if backoff:
            print(
                f"{len(backoff)} PR(s) used up their Greptile requests and get no "
                "further review; a person has to look at them."
            )
        if awaiting:
            error_note = (
                f"; {len(errors)} PR(s) had errors (see stderr)" if errors else ""
            )
            print(
                f"{subject} either already reviewed, in-flight, or awaiting Greptile "
                f"auto-review ({len(awaiting)} awaiting{error_note}). Nothing to trigger manually."
            )
        else:
            error_note = (
                f"; {len(errors)} PR(s) had errors (see stderr)" if errors else ""
            )
            print(
                f"{subject} already reviewed or currently in-flight{error_note}. Nothing to trigger."
            )
        return 0

    print(f"PRs eligible for a Greptile review request: {len(actionable)}\n")
    for pr in actionable:
        label = {
            "stale": "⚠️",
            "needs-re-review": "🔄",
            "awaiting-initial-review": "🆕",
        }.get(pr.review_state, "•")
        print(f"  {label} {pr.repo}#{pr.number}: {pr.title[:60]}")

    if not args.execute:
        print(f"\nDry run — pass --execute to request {len(actionable)} reviews.")
        return 0

    # The helper owns duplicate/backoff guards; exit 0 includes deliberate skips.
    print(
        f"\nRequesting {len(actionable)} Greptile reviews through the safe helper...\n"
    )
    handled = 0
    for i, pr in enumerate(actionable):
        print(f"  Requesting {pr.repo}#{pr.number}...", end=" ", flush=True)
        success, detail = trigger_greptile(pr.repo, pr.number)
        if success:
            print("✅ handled (may be safely skipped)")
            handled += 1
        else:
            print("❌")
        if detail:
            print(f"    {detail}")
        # Small delay to avoid rate limiting (skip after last item)
        if i < len(actionable) - 1:
            time.sleep(1)

    print(f"\nDone: {handled}/{len(actionable)} helper requests handled without error.")
    if handled == 0:
        return 2  # All failed
    if handled < len(actionable):
        return 1  # Partial failure — some triggers succeeded, some failed
    return 0  # All succeeded


def main() -> int:
    return _run(_parse_args())


if __name__ == "__main__":
    sys.exit(main())
