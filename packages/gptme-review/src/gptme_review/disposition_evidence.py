"""Read-time evidence checks shared by review summaries and eligibility gates.

A stamp is a claim, including when copied into a reviewer-owned marker. These
checks do not establish that a commit fixes a bug or that a disputed bug is
absent. In particular, rejection prose alone cannot verify a P0/P1 rejection.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any

FixVerifier = Callable[[str, str], bool]
_SHA = re.compile(r"[0-9a-fA-F]{7,40}\Z")
_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}\Z")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z")


def _github_json(args: list[str], *, fresh: bool) -> Any:
    try:
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, **({"GH_API_CACHE_TTL": "0"} if fresh else {})},
        )
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def fresh_github_json(args: list[str]) -> Any:
    """Read mutable PR/root metadata without the host cache."""
    return _github_json(args, fresh=True)


def cached_github_json(args: list[str]) -> Any:
    """Immutable commit and full-SHA compare reads may use the host cache."""
    return _github_json(args, fresh=False)


def rechecked_suppressions(
    suppressed: Sequence[dict],
    findings: Sequence[dict],
    live_dismissals: Sequence[dict],
    matches: Callable[[Mapping[str, object], Mapping[str, object]], bool],
) -> list[dict]:
    """Use the production matcher, including fuzzy matches and legacy rows."""
    # Only live reply parsing under high-severity rules supplies this bit. A
    # flag carried in suppression history never verifies its own authority.
    live = [
        e
        for e in live_dismissals
        if e.get("why") == "dismissed" and e.get("allows_high_severity") is True
    ]
    return [
        e
        for e in suppressed
        if e.get("why") not in (None, "", "dismissed")
        or all(
            any(matches(f, decision) for decision in live)
            for f in findings
            if f.get("severity") in ("P0", "P1") and matches(f, e)
        )
    ]


def merge_rechecked_suppressions(
    suppressed: Sequence[dict],
    findings: Sequence[dict],
    live_dismissals: Sequence[dict],
    matches: Callable[[Mapping[str, object], Mapping[str, object]], bool],
) -> tuple[list[dict], list[dict]]:
    """Recheck after merging so live low-severity claims cannot re-enter."""
    from gptme_review.suppressions import merge_suppressions

    merged, added = merge_suppressions(suppressed, live_dismissals)
    checked = rechecked_suppressions(merged, findings, live_dismissals, matches)
    return checked, [e for e in added if e in checked]


def disposition_has_response(stamp: Mapping[str, object]) -> bool:
    """A response stops unchanged-input PM loops; it is not merge proof."""
    reason = stamp.get("reason")
    if reason == "fixed":
        sha = stamp.get("sha")
        return isinstance(sha, str) and _SHA.fullmatch(sha) is not None
    return reason in ("rejected", "accepted-tradeoff", "wontfix")


def reviewed_commit_from_root(
    repo: str,
    root_id: object,
    fp: str,
    reviewer: str,
    gh_json: Callable[[list[str]], Any] | None = None,
) -> str:
    """Recover immutable review provenance for a carried marker's own root.

    Never take a claimed review head out of the disposition payload itself.
    Legacy markers without a root binding cannot supply this evidence.
    """
    if not _REPO.fullmatch(repo) or type(root_id) is not int or root_id < 1:
        return ""
    try:
        root = (gh_json or fresh_github_json)(
            ["api", f"repos/{repo}/pulls/comments/{root_id}"]
        )
    except Exception:
        return ""
    if (
        not isinstance(root, dict)
        or root.get("id") != root_id
        or root.get("in_reply_to_id") is not None
        or not isinstance(root.get("user"), dict)
        or root["user"].get("login") != reviewer
    ):
        return ""
    for raw in re.findall(
        r"<!-- [a-z0-9-]+-fp (\{.*?\}) -->", str(root.get("body") or ""), re.DOTALL
    ):
        try:
            finding = json.loads(raw)
        except ValueError:
            continue
        if isinstance(finding, dict) and finding.get("fp") == fp:
            return str(root.get("original_commit_id") or "")
    return ""


def disposition_evidence_error(
    stamp: Mapping[str, object],
    severity: str | None,
    *,
    verify_fix: FixVerifier | None = None,
    reviewed_sha: str = "",
) -> str | None:
    """Why a stamp cannot settle a finding, or None after its checks pass.

    Missing verification fails closed. Callers must also enforce their own
    author, fingerprint, thread, timestamp and head bindings. No boolean stored
    inside the stamp (or a carried marker) is accepted as verification.
    """
    reason = stamp.get("reason")
    if reason == "fixed":
        sha = stamp.get("sha")
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            return "fixed disposition has no valid commit id"
        if verify_fix is None:
            return "fixed disposition has no current PR ancestry verification"
        if not _SHA.fullmatch(reviewed_sha):
            return "fixed disposition has no reviewed commit provenance"
        try:
            verified = verify_fix(sha, reviewed_sha)
        except Exception:  # evidence unavailable must not release a finding
            verified = False
        if verified is not True:
            return "fixed disposition commit is not verified on the PR branch"
        return None
    if reason == "rejected" and severity not in ("P2", "P3", "P4"):
        return "P0/P1 rejection needs a technical recheck; reply text is only a claim"
    if reason not in ("rejected", "accepted-tradeoff", "wontfix"):
        return "disposition does not record a closing decision"
    return None


def github_fix_verifier(
    repo: str,
    number: int,
    head_sha: str,
    gh_json: Callable[[list[str]], Any] | None = None,
) -> FixVerifier:
    """Verify commits against this PR's actual head repository and exact head.

    Resolve abbreviated ids through the commit endpoint first: GitHub refuses
    ambiguous abbreviations. Compare only full ids, and require the merge base
    to be the cited commit. One invocation caches its reads, never across gate
    evaluations. A moved head, deleted fork, failed read or malformed response
    is unknown evidence, not success. No branch names or stamp-supplied repo
    coordinates enter the comparison.
    """
    responses: dict[str, Any] = {}

    def read(endpoint: str) -> Any:
        if endpoint not in responses:
            try:
                mutable = endpoint == f"repos/{repo}/pulls/{number}" or (
                    "/commits/" in endpoint and len(endpoint.rsplit("/", 1)[1]) != 40
                )
                transport = fresh_github_json if mutable else cached_github_json
                responses[endpoint] = (gh_json or transport)(["api", endpoint])
            except Exception:
                responses[endpoint] = None
        value = responses[endpoint]
        return value if isinstance(value, dict) else {}

    def verify(sha: str, reviewed_sha: str) -> bool:
        if not _REPO.fullmatch(repo) or type(number) is not int or number < 1:
            return False
        if not _SHA.fullmatch(sha) or not _SHA.fullmatch(reviewed_sha):
            return False
        pr = read(f"repos/{repo}/pulls/{number}")
        head = pr.get("head")
        if not isinstance(head, dict):
            return False
        head_repo_data = head.get("repo")
        if not isinstance(head_repo_data, dict):
            return False
        head_repo = head_repo_data.get("full_name")
        full_head = head.get("sha")
        if (
            not isinstance(head_repo, str)
            or not _REPO.fullmatch(head_repo)
            or not isinstance(full_head, str)
            or not _FULL_SHA.fullmatch(full_head)
            or (head_sha and full_head.lower() != head_sha.lower())
        ):
            return False
        commit = read(f"repos/{head_repo}/commits/{sha}")
        full_fix = commit.get("sha")
        if (
            not isinstance(full_fix, str)
            or not _FULL_SHA.fullmatch(full_fix)
            or not full_fix.lower().startswith(sha.lower())
        ):
            return False
        compare = read(f"repos/{head_repo}/compare/{full_fix}...{full_head}")
        merge_base = compare.get("merge_base_commit")
        on_branch = (
            compare.get("status") in ("ahead", "identical")
            and isinstance(merge_base, dict)
            and merge_base.get("sha") == full_fix
        )
        if not on_branch:
            return False
        reviewed = read(f"repos/{head_repo}/commits/{reviewed_sha}").get("sha")
        if (
            not isinstance(reviewed, str)
            or not _FULL_SHA.fullmatch(reviewed)
            or not reviewed.lower().startswith(reviewed_sha.lower())
        ):
            return False
        delta = read(f"repos/{head_repo}/compare/{reviewed}...{full_fix}")
        base = delta.get("merge_base_commit")
        # A commit the reviewer already saw cannot be the repair of that
        # finding. Nor can an unrelated commit on a pre-rebase history.
        return (
            delta.get("status") == "ahead"
            and isinstance(base, dict)
            and base.get("sha") == reviewed
        )

    return verify
