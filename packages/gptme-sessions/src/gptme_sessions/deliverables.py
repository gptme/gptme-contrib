"""Helpers for structured deliverable provenance records."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

OwnershipVerdict = Literal[
    "trajectory_observed",
    "session_trailer_owned",
    "explicitly_foreign",
    "ambiguous",
]


def looks_like_sha(value: str) -> bool:
    """Return True for bare SHA-like hex strings used as deliverables."""
    lowered = value.lower().strip()
    return 7 <= len(lowered) <= 40 and all(c in "0123456789abcdef" for c in lowered)


def sha_in_traj_prefixes(sha: str, traj_sha_prefixes: set[str] | None) -> bool:
    """Return True if a caller SHA matches a trajectory commit prefix."""
    if not traj_sha_prefixes:
        return False
    sha_lower = sha.lower().strip()
    return any(sha_lower.startswith(prefix) for prefix in traj_sha_prefixes)


_TRAJECTORY_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", re.IGNORECASE
)


def native_id_from_trajectory(path: str | os.PathLike[str] | None) -> str | None:
    """Harness-native session id named by a transcript file, if any.

    Claude Code writes ``<session-uuid>.jsonl``; Codex writes
    ``rollout-<timestamp>-<thread-id>.jsonl``. Both are the id the commit hook
    falls back to when no agent session id was mapped.
    """
    if not path:
        return None
    match = _TRAJECTORY_UUID_RE.search(os.fspath(path))
    return match.group(1).lower() if match else None


def own_session_ids(session_id: str | None, aliases: Sequence[str | None] = ()) -> set[str]:
    """Normalized ids a ``Git-Session-Id`` trailer may use for one session."""
    return {str(v).strip().lower() for v in (session_id, *aliases) if v and str(v).strip()}


def classify_commit_ownership(
    sha: str,
    *,
    session_id: str | None = None,
    trailer_ids: Sequence[str] | None = None,
    traj_sha_prefixes: set[str] | None = None,
    session_aliases: Sequence[str | None] = (),
) -> OwnershipVerdict:
    """Return the typed ownership verdict for one candidate commit SHA.

    A bound trajectory is authoritative: a SHA observed there is owned even
    when git trailers are missing. A ``Git-Session-Id`` trailer matching
    ``session_id`` is owned even if the trajectory missed the SHA. Any other
    trailer is explicitly foreign. ``session_aliases`` are other ids of the
    same session: the commit hook falls back to the harness-native id (Claude
    Code session UUID, Codex thread id) when no agent id was mapped, so that
    trailer is this session's too. An untagged shared-range SHA is
    *ambiguous*, not session-owned — keeping it is how session 73be credited
    six sibling commits.
    """
    if sha_in_traj_prefixes(sha, traj_sha_prefixes):
        return "trajectory_observed"
    values = [str(v).strip() for v in (trailer_ids or []) if str(v).strip()]
    if values:
        own = own_session_ids(session_id, session_aliases)
        if own and own & {v.lower() for v in values}:
            return "session_trailer_owned"
        return "explicitly_foreign"
    return "ambiguous"


TRUNCATED_COMMIT_PREFIX = "(commit output truncated)"


def parse_commit_deliverable(value: str) -> tuple[str | None, str | None]:
    """Return ``(sha, subject)`` from a commit deliverable value.

    Commit deliverables come as a bare SHA, ``<subject> (<sha>)`` scraped from
    a transcript, ``merge-commit (<sha>)`` for a server-generated merge, or
    ``(commit output truncated) [<id>]`` with no SHA. The merge-commit label
    is not a subject. Either part may be None; the SHA is lowercased. Consumers
    should prefer the structured ``sha``/``subject`` fields of
    ``deliverable_details`` and use this only for rows written before those
    fields existed.
    """
    stripped = str(value or "").strip()
    if looks_like_sha(stripped):
        return stripped.lower(), None
    if stripped.endswith(")") and "(" in stripped:
        open_idx = stripped.rfind("(")
        candidate = stripped[open_idx + 1 : -1].strip()
        if looks_like_sha(candidate):
            subject = stripped[:open_idx].strip()
            if subject in (TRUNCATED_COMMIT_PREFIX, "merge-commit"):
                subject = ""
            return candidate.lower(), subject or None
    return None, None


def deliverable_kind(value: str) -> str:
    """Infer the deliverable kind for file, commit, and PR-style values."""
    stripped = value.strip()
    if stripped.startswith("merge-commit (") and stripped.endswith(")"):
        return "merge_commit"
    if stripped.startswith("merge PR #") or stripped.startswith("PR #") or "/pull/" in stripped:
        return "pull_request"
    if looks_like_sha(stripped):
        return "commit"
    if stripped.endswith(")") and "(" in stripped:
        candidate = stripped[stripped.rfind("(") + 1 : -1]
        if looks_like_sha(candidate):
            return "commit"
    return "file"


def build_deliverable_detail(
    value: str,
    *,
    provenance_class: str,
    evidence: Mapping[str, Any],
    kind: str | None = None,
) -> dict[str, Any]:
    """Build one structured deliverable detail entry."""
    compact_evidence = {
        key: val for key, val in evidence.items() if val not in (None, "", [], {}, ())
    }
    resolved_kind = kind or deliverable_kind(value)
    detail: dict[str, Any] = {
        "value": value,
        "kind": resolved_kind,
        "provenance_class": provenance_class,
        "evidence": compact_evidence,
    }
    if resolved_kind in ("commit", "merge_commit"):
        sha, subject = parse_commit_deliverable(value)
        evidence_subject = str(compact_evidence.get("subject") or "").strip()
        if sha:
            detail["sha"] = sha
        if subject or evidence_subject:
            detail["subject"] = subject or evidence_subject
    return detail


def project_deliverable_details(
    deliverables: list[str],
    detail_by_value: Mapping[str, dict[str, Any]],
    *,
    fallback_evidence: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return one detail per deliverable in legacy order, gap-filling when needed."""
    return [
        detail_by_value.get(value)
        or build_deliverable_detail(
            value,
            provenance_class="fallback_observed",
            evidence=fallback_evidence,
        )
        for value in deliverables
    ]
