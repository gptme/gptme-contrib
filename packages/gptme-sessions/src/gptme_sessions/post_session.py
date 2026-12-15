"""post_session — post-session recording pipeline for gptme agents.

Replaces the session recording and signal-extraction block in
``autonomous-run.sh`` (~80 lines of bash).  Any agent run loop can call
:func:`post_session` after the agent process exits.

Responsibilities:
- Extract signals + grade from trajectory file (if provided)
- Determine outcome (productive / noop / failed) from signals + exit code
- Build and append :class:`~gptme_sessions.record.SessionRecord`
- Return structured result with grade and raw signals for downstream use
  (e.g. bandit updates, NOOP counters, logging)

What this function does **not** do (kept in caller scripts):
- Trajectory *discovery* (sentinel-file timing, CC project dir scanning) —
  harness-specific, stays in shell or harness adapter
- Bandit updates — depend on agent-specific scripts; callers receive the
  ``grade`` in :class:`PostSessionResult` and can update their own bandits
- Event emission, standup writing, git push — also caller responsibilities
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cost import estimate_record_cost
from .deliverables import (
    build_deliverable_detail,
    classify_commit_ownership,
    looks_like_sha,
    native_id_from_trajectory,
    own_session_ids,
    parse_commit_deliverable,
    project_deliverable_details,
)
from .discovery import extract_project, extract_session_name
from .failure_capture import capture_session_failure
from .github_refs import resolve_repo_from_dir
from .lesson_events import load_gptme_lesson_events, load_lesson_events
from .record import (
    KNOWN_REASONING_EFFORTS,
    REASONING_PROFILES,
    SessionRecord,
    normalize_reasoning_effort,
    trajectory_revision_for,
)
from .signals import extract_from_path, grade_signals, is_productive, reclassify_bookkeeping_commits
from .smell import compute_smell_score
from .store import SessionStore
from .trajectory_identity import TrajectoryIdentityError, validate_claude_trajectory

logger = logging.getLogger(__name__)


def _extract_traj_sha_prefixes(traj_deliverables: list[str]) -> set[str]:
    """Extract lowercase SHA strings from structured or legacy commit values.

    Trajectory commits are formatted as ``"commit message (abc1234)"`` by
    signals.py.  Returns a set of lowercase SHA strings for cross-validation
    against full 40-char SHAs from git-range attribution.
    """
    return {sha for entry in traj_deliverables if (sha := parse_commit_deliverable(entry)[0])}


def _foreign_trailer_traj_deliverables(
    traj_deliverables: list[str],
    *,
    session_id: str | None,
    commit_trailers: Mapping[str, Sequence[str]] | None,
    session_aliases: Sequence[str | None] = (),
    repo_candidates: Mapping[str, list[str]],
    trajectory_details: Sequence[Any],
) -> set[str]:
    """Trajectory commit entries whose Git-Session-Id names only other sessions.

    A transcript can print another session's commit (a shared-checkout
    rebase-replay, a serialized commit line from a sibling). An explicit
    foreign trailer outranks having seen the SHA: the commit is that other
    session's work even when replayed under a new SHA (gptme/gptme-contrib#3218).
    Untagged commits and commits without trailer data keep trajectory credit.
    """
    if not session_id or not commit_trailers:
        return set()
    own = own_session_ids(session_id, session_aliases)
    foreign: set[str] = set()
    cache: dict[str, str | None] = {}
    observed = {
        d["value"]: d
        for d in trajectory_details
        if isinstance(d, dict) and isinstance(d.get("value"), str)
    }
    for entry in traj_deliverables:
        if observed.get(entry, {}).get("kind") not in (None, "commit", "merge_commit"):
            continue
        for prefix in _extract_traj_sha_prefixes([entry]):
            matches = [sha for sha in commit_trailers if sha.startswith(prefix)]
            # A sibling and our own commit can share an abbreviation.
            # Only narrow the search if a recorded checkout identifies a match.
            if len(matches) > 1 and entry in observed:
                recorded = [
                    sha
                    for sha in matches
                    if any(
                        _detail_repo_allows(observed[entry], repo, cache)
                        for repo in repo_candidates.get(sha, [])
                    )
                ]
                if recorded:
                    matches = [
                        sha for sha in matches if sha in recorded or sha not in repo_candidates
                    ]
            ids = {
                str(v).strip().lower()
                for sha in matches
                for v in commit_trailers[sha] or []
                if str(v).strip()
            }
            if ids and not (own & ids):
                foreign.add(entry)
    return foreign


_SHALESS_PLACEHOLDER_PREFIX = "(commit output truncated) ["


def _commit_in_repo(repo: str, sha: str) -> bool:
    """True if ``sha`` names a commit object in the git repo at ``repo``."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _detail_repo_allows(
    detail: Mapping[str, Any],
    slug: str,
    resolve_cache: dict[str, str | None],
) -> bool:
    """Whether a detail may take on the discovered commit's repository ``slug``.

    A short SHA prefix alone does not prove the detail is that commit: the
    same object can live in a submodule, fork mirror, or vendored tree. A
    detail with no recorded repository may adopt ``slug``; a detail with one
    may only when it names the same repository — a top-level ``repo`` slug,
    or an ``evidence.repo`` slug or local checkout that resolves to it. An
    unresolvable recorded repository is not a match: a mislabeled repo and
    an unearned provenance upgrade are worse than a missed one.
    """
    recorded = detail.get("repo")
    if not isinstance(recorded, str) or not recorded:
        evidence = detail.get("evidence")
        recorded = evidence.get("repo") if isinstance(evidence, Mapping) else None
    if not isinstance(recorded, str) or not recorded:
        return True
    if not os.path.isabs(recorded) and _REPO_SLUG_RE.fullmatch(recorded):
        resolved: str | None = recorded
    else:
        resolved = resolve_repo_from_dir(recorded, resolve_cache)
    return resolved is not None and resolved.lower() == slug.lower()


def _project_repo_commits(
    details: list[dict[str, Any]],
    discoveries: Mapping[str, list[str]],
    trailers: Mapping[str, Sequence[str]] | None,
) -> list[dict[str, Any]]:
    """Resolve the object before assigning its repo. Never edit the raw signals."""
    cache: dict[str, str | None] = {}
    observations: dict[str, list[dict[str, Any]]] = {}
    projected: list[dict[str, Any] | str] = []
    standalone: dict[str, dict[str, Any]] = {}
    caller = {"source": "caller", "validation": "git_session_id_trailer"}

    def owned(detail: dict[str, Any], sha: str, repos: list[str]) -> dict[str, Any]:
        result = {**detail, "sha": sha, "provenance_class": "session_trailer_owned"}
        if len(repos) == 1:
            result["repo"] = repos[0]
        else:
            result["repo_candidates"] = repos
        return result

    for detail in details:
        value = detail["value"]
        if detail.get("kind") not in (None, "commit", "merge_commit"):
            projected.append(detail)
            continue
        prefix = detail.get("sha") or parse_commit_deliverable(value)[0]
        if not isinstance(prefix, str) or not prefix:
            projected.append(detail)
            continue
        prefix = prefix.lower()
        matches = {}
        for sha, repos in discoveries.items():
            if sha.startswith(prefix):
                allowed = [r for r in repos if _detail_repo_allows(detail, r, cache)]
                if allowed:
                    matches[sha] = allowed
        if value in discoveries and not matches:
            # The observed bare SHA belongs to another checkout. Preserve it
            # and give the caller discovery a distinct legacy value.
            repos = discoveries[value]
            label = repos[0] if len(repos) == 1 else "trailer-owned"
            extra = build_deliverable_detail(
                f"{label} ({value})",
                provenance_class="session_trailer_owned",
                evidence=caller,
                kind="commit",
            )
            standalone[value] = owned(extra, value, repos)
        elif len(matches) > 1:
            # Several distinct commits share the prefix. Keep each full SHA
            # below, leaving the ambiguous observation in raw signals only.
            continue
        elif len(matches) == 1:
            sha, repos = next(iter(matches.items()))
            # Filtering foreign discoveries must not make an ambiguous
            # prefix appear unique. A full SHA remains independently owned.
            if len(prefix) < 40 and any(
                other.startswith(prefix) and other not in discoveries for other in trailers or {}
            ):
                continue
            evidence = detail.get("evidence")
            if (
                value == sha
                and isinstance(evidence, Mapping)
                and evidence.get("source") == "caller"
            ):
                standalone[sha] = owned({**detail, "evidence": caller.copy()}, sha, repos)
            else:
                if sha not in observations:
                    projected.append(sha)
                observations.setdefault(sha, []).append(owned(detail, sha, repos))
            continue
        projected.append(detail)

    def resolve(sha: str) -> dict[str, Any]:
        # A later block can identify a checkout or contradict an earlier block.
        # Avoid selecting one mirror just because it happened to appear first.
        entries = observations[sha]
        specific = [d for d in entries if d.get("repo")]
        if len({d["repo"] for d in specific}) > 1:
            raw = build_deliverable_detail(
                sha, provenance_class="session_trailer_owned", evidence=caller
            )
            return owned(raw, sha, discoveries[sha])
        return min(specific or entries, key=lambda d: d["value"])

    result = [resolve(d) if isinstance(d, str) else d for d in projected]
    return result + [d for sha, d in standalone.items() if sha not in observations]


def _placeholders_superseded_by_trailers(
    traj_deliverables: Sequence[str],
    traj_details: Sequence[Any],
    recovered_shas: Sequence[str],
) -> list[str]:
    """SHA-less truncated-commit placeholders that recovered SHAs stand in for.

    A commit piped through ``| tail`` leaves the extractor a
    ``(commit output truncated) [id]`` placeholder; the caller's
    Git-Session-Id trailer then recovers that same commit's real SHA. Keeping
    both lists one commit twice and grades it twice. Each recovered SHA
    retires at most one placeholder, oldest first, and only one whose
    recorded repo actually contains that SHA as a commit. A placeholder from
    another repo (e.g. a submodule commit next to a workspace commit whose
    output was suppressed) or with no recorded repo is kept: an undercount is
    worse than a duplicate.
    """
    placeholders = [
        d
        for d in traj_deliverables
        if isinstance(d, str) and d.startswith(_SHALESS_PLACEHOLDER_PREFIX)
    ]
    if not placeholders or not recovered_shas:
        return []
    repo_by_value: dict[str, str] = {}
    for raw in traj_details:
        if not isinstance(raw, dict):
            continue
        value = raw.get("value")
        evidence = raw.get("evidence")
        repo = evidence.get("repo") if isinstance(evidence, dict) else None
        if value in placeholders and isinstance(repo, str) and repo:
            repo_by_value.setdefault(value, repo)
    unused = list(recovered_shas)
    retired: list[str] = []
    for placeholder in placeholders:
        repo = repo_by_value.get(placeholder)
        if not repo:
            continue
        match = next((sha for sha in unused if _commit_in_repo(repo, sha)), None)
        if match is not None:
            unused.remove(match)
            retired.append(placeholder)
    return retired


def _caller_sha_in_traj(sha: str, traj_sha_prefixes: set[str]) -> bool:
    """Return True if a full 40-char SHA from the caller appears in trajectory commits."""
    sha_lower = sha.lower().strip()
    return any(sha_lower.startswith(prefix) for prefix in traj_sha_prefixes)


def _trailer_ids_for(
    sha: str, commit_trailers: Mapping[str, Sequence[str]] | None
) -> list[str] | None:
    """Look up Git-Session-Id trailers for a caller SHA (full or lowercase)."""
    if not commit_trailers:
        return None
    raw = commit_trailers.get(sha)
    if raw is None:
        raw = commit_trailers.get(sha.lower())
    if raw is None:
        return None
    return [str(v) for v in raw]


def _build_caller_deliverable_details(
    values: list[str],
    *,
    provenance_class: str,
    evidence: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build caller-side deliverable details in stable first-seen order."""
    details: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        details.append(
            build_deliverable_detail(
                value,
                provenance_class=provenance_class,
                evidence=evidence,
            )
        )
    return details


def _merge_deliverable_details(
    *,
    deliverables: list[str],
    trajectory_details: list[dict[str, Any]],
    extra_details: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project trajectory + caller details into the final deliverable order."""
    detail_by_value: dict[str, dict[str, Any]] = {}
    for raw in trajectory_details + extra_details:
        if not isinstance(raw, dict):
            continue
        value = raw.get("value")
        if not isinstance(value, str) or not value or value in detail_by_value:
            continue
        detail_by_value[value] = raw

    return project_deliverable_details(
        deliverables,
        detail_by_value,
        fallback_evidence={"source": "projection_fallback"},
    )


def _trajectory_duration_reliable(
    signals: dict[str, Any] | None,
    duration_seconds: int,
    *,
    min_coverage: float = 0.5,
) -> bool:
    """Whether the assigned trajectory plausibly covers the whole session.

    Two concurrent same-backend sessions can resolve to the same gptme log
    directory, so a session's assigned trajectory may actually belong to a
    different (shorter) run. When the trajectory's message timestamps span far
    less wall-clock than the caller-reported duration, the trajectory is not a
    trustworthy productivity oracle: trusting it drops real
    ``start_commit..HEAD`` deliverables and records a false noop (see
    ErikBjare/bob "gptme false noop detection").

    Returns ``True`` when there is no basis to doubt coverage (no signals, no
    caller duration, or a missing/invalid trajectory span).
    """
    if not signals or duration_seconds <= 0:
        return True
    traj_span = signals.get("session_duration_s")
    if not isinstance(traj_span, (int, float)) or traj_span <= 0:
        return True
    return traj_span >= min_coverage * duration_seconds


#: Minimum trajectory-derived duration (seconds) for a trajectory that parsed
#: zero tool calls to be treated as "the extractor doesn't recognize this tool
#: shape" rather than a genuinely trivial/instant session.
_FORMAT_BLIND_MIN_DURATION_S = 30


def _trajectory_format_blind(signals: dict[str, Any] | None) -> bool:
    """Whether a trajectory ran for real but the extractor doesn't recognize
    its tool-call shape, as opposed to a genuine no-op.

    Codex has changed its tool-call encoding several times (function_call /
    exec_command -> write_stdin piping -> custom_tool_call / exec, observed
    2026-07). Duration-coverage alone (:func:`_trajectory_duration_reliable`)
    does not catch this: an unrecognized shape still yields message
    timestamps spanning the full session, just with an empty ``tool_calls``
    dict. Left unguarded, a trajectory in this state is trusted as an
    authoritative noop, silently dropping real caller-supplied git-range
    deliverables and contaminating the model-selection bandit (2026-07-10..15
    gpt-5.6-sol / gpt-5.6-terra false-noop cluster).

    Only fires when the signals dict explicitly contains a ``tool_calls`` key
    that is empty — a *missing* key (e.g. in hand-built test fixtures that
    don't model this field) is not treated as evidence of format blindness.
    """
    if not signals or "tool_calls" not in signals or signals.get("tool_calls"):
        return False
    traj_span = signals.get("session_duration_s")
    return isinstance(traj_span, (int, float)) and traj_span >= _FORMAT_BLIND_MIN_DURATION_S


#: Default path for grading weights config (Phase 3 multivariate grading).
_GRADING_WEIGHTS_PATH = (
    Path(__file__).resolve().parent.parent.parent.parent.parent.parent
    / "state"
    / "grading-weights.json"
)

#: Fallback weights when config file is not found.
_DEFAULT_WEIGHTS: dict[str, float] = {
    "productivity": 0.40,
    "alignment": 0.35,
    "harm": 0.25,
}


def load_grading_weights() -> dict[str, float]:
    """Load grading weights from state/grading-weights.json, with fallback."""
    # Try to find grading-weights.json by walking up from this file
    path = _GRADING_WEIGHTS_PATH
    if path.exists():
        try:
            data: dict[str, float] = json.loads(path.read_text())
            return data
        except Exception as e:
            logger.warning("Failed to load grading weights from %s: %s", path, e)
    # Try environment variable for agent workspace
    agent_path = os.environ.get("AGENT_PATH") or os.environ.get("GPTME_AGENT_PATH")
    if agent_path:
        alt = Path(agent_path) / "state" / "grading-weights.json"
        if alt.exists():
            try:
                alt_data: dict[str, float] = json.loads(alt.read_text())
                return alt_data
            except Exception as e:
                logger.warning("Failed to load grading weights from %s: %s", alt, e)
    return _DEFAULT_WEIGHTS


#: Valid values for the ``context_tier`` parameter.  Exported so ``cli.py``
#: can use a single source of truth for ``click.Choice``.
VALID_CONTEXT_TIERS: frozenset[str] = frozenset({"standard", "extended", "large", "massive"})

#: Valid values for the ``ab_group`` parameter.  Exported so ``cli.py``
#: can use a single source of truth for ``click.Choice``.
VALID_AB_GROUPS: frozenset[str] = frozenset({"treatment", "control"})

#: Valid values for the ``reasoning_profile`` parameter (semantic intent:
#: routine / default / deep).  Re-exported from ``record`` for ``click.Choice``.
VALID_REASONING_PROFILES: frozenset[str] = REASONING_PROFILES


def check_reasoning_effort(harness: str, effort: str | None) -> str | None:
    """Return a warning when ``effort`` is not a documented value for ``harness``.

    Never raises: ``reasoning_effort`` is free-form by design so that a new
    backend level (or a typo) can never cost us the whole session record —
    that silent-drop failure is exactly what left ``weekly-review`` with zero
    records when ``--reasoning-profile`` was rejected by click.
    """
    if effort is None:
        return None
    known = KNOWN_REASONING_EFFORTS.get(harness)
    if known is None or effort in known:
        return None
    return (
        f"reasoning_effort {effort!r} is not a documented level for harness {harness!r} "
        f"(known: {', '.join(sorted(known))}); storing as-is"
    )


@dataclass
class PostSessionResult:
    """Return value from :func:`post_session`.

    Attributes:
        record:                The :class:`SessionRecord` that was appended to the store.
        grade:                 Graded reward (0.0–1.0) extracted from the trajectory, or
                               ``None`` if no trajectory was available.
        signals:               Raw signal dict from :func:`~gptme_sessions.signals.extract_from_path`,
                               or ``None`` if no trajectory was available.
        token_count:           Total token count from the trajectory, or ``None`` if
                               not available.
        input_tokens:          Input tokens from usage breakdown, or ``None`` if not present.
        output_tokens:         Output tokens from usage breakdown, or ``None`` if not present.
        cache_creation_tokens: Cache-write tokens, or ``None`` if not present.
        cache_creation_1h_tokens: One-hour subset of writes when observed.
        cache_read_tokens:     Cache-read tokens, or ``None`` if not present.
        sys_prompt_tokens:     First-turn input context size, or ``None`` if not present.
        context_peak_tokens:   Largest per-turn input context size, or ``None`` if not present.
        context_window:        Model context window size, or ``None`` if not present.
        sys_prompt_bytes:      System messages before first user message (UTF-8 bytes).
        first_turn_bytes:      All messages before first assistant message (UTF-8 bytes).
        context_peak_bytes:    Max per-turn context bytes before assistant.
        session_total_bytes:   Total bytes of all message content.
        provider:              Raw inference provider reported by the trajectory.
        stop_reason:           Harness-native final assistant stop reason.
        cost_usd:              Harness-reported USD-equivalent cost, else a
                               token-based estimate from gptme-usage when tokens
                               exist. For subscription providers this may be
                               nominal rather than billed spend.
        reasoning_effort:      Backend-native reasoning effort (lowercase), from the
                               caller or the trajectory.
        reasoning_profile:     Semantic reasoning profile requested by the caller.
        reasoning_tokens:      Summed thinking/reasoning output tokens, when exposed.
        served_model:          Model the provider reported serving, when the
                               trajectory recorded it (``model`` is the requested one).
    """

    record: SessionRecord
    grade: float | None = None
    signals: dict[str, Any] | None = None
    token_count: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cache_read_tokens: int | None = None
    sys_prompt_tokens: int | None = None
    context_peak_tokens: int | None = None
    context_window: int | None = None
    sys_prompt_bytes: int | None = None
    first_turn_bytes: int | None = None
    context_peak_bytes: int | None = None
    session_total_bytes: int | None = None
    # Keep additive result metadata at the tail for positional compatibility.
    provider: str | None = None
    stop_reason: str | None = None
    cost_usd: float | None = None
    reasoning_effort: str | None = None
    reasoning_profile: str | None = None
    reasoning_tokens: int | None = None
    served_model: str | None = None
    cache_creation_1h_tokens: int | None = None


def post_session(
    *,
    store: SessionStore,
    harness: str,
    model: str | None = None,
    context_tier: str | None = None,
    ab_group: str | None = None,
    tier_version: str | None = None,
    run_type: str | None = None,
    trigger: str | None = None,
    parent_session_id: str | None = None,
    dispatch_kind: str | None = None,
    dispatch_id: str | None = None,
    dispatch_cause: dict[str, Any] | None = None,
    selector_decision_id: str | None = None,
    category: str | None = None,
    recommended_category: str | None = None,
    selector_mode: str | None = None,
    cascade_intent: dict[str, Any] | None = None,
    exit_code: int = 0,
    duration_seconds: int = 0,
    trajectory_path: Path | None = None,
    start_commit: str | None = None,
    end_commit: str | None = None,
    deliverables: list[str] | None = None,
    repo_commits: Mapping[str, Sequence[str]] | None = None,
    journal_path: str | None = None,
    session_id: str | None = None,
    session_label: str | None = None,
    harness_session_id: str | None = None,
    harness_stderr_path: Path | None = None,
    failure_reason: str | None = None,
    error: str | None = None,
    commit_trailers: Mapping[str, Sequence[str]] | None = None,
    reasoning_profile: str | None = None,
    reasoning_effort: str | None = None,
    commit_files: Mapping[str, Sequence[str]] | None = None,
    bookkeeping_path_prefixes: Sequence[str] = (),
    git_summary: Mapping[str, Any] | None = None,
) -> PostSessionResult:
    """Record a completed agent session and extract trajectory signals.

    Parameters
    ----------
    store:
        :class:`~gptme_sessions.store.SessionStore` to append the record to.
    harness:
        Runtime that ran the session (e.g. ``"claude-code"``, ``"gptme"``).
    model:
        Model string as reported by the harness (e.g. ``"claude-opus-4-6"``).
    context_tier:
        Context tier used for this session (e.g. ``"standard"``, ``"massive"``).
        Enables A/B comparison of context inclusion strategies.
    ab_group:
        A/B group assignment for this session (e.g. ``"treatment"`` or ``"control"``).
    tier_version:
        Version of the context tier configuration used for this session.
    reasoning_profile:
        Semantic reasoning profile the caller requested for this session —
        one of ``"routine"``, ``"default"``, ``"deep"`` (see
        ``VALID_REASONING_PROFILES``).  Invalid values raise ``ValueError``.
    reasoning_effort:
        Backend-native reasoning effort the harness actually ran with
        (``"low"``/``"high"``/``"xhigh"``/``"ultra"``/...).  Stored lowercase.
        Unknown values are accepted with a warning — never rejected.  When
        omitted, filled from the trajectory (Claude Code ``effort``, Codex
        ``reasoning_effort``, gptme ``metadata.reasoning_effort``).
    parent_session_id:
        ``session_id`` of the session that spawned this one.  Defaults to the
        ``AGENT_PARENT_SESSION_ID`` environment variable (legacy alias:
        ``BOB_PARENT_SESSION_ID``) so spawners only have to export it once.
        Ignored when it equals this session's own id.
    dispatch_kind:
        How this session was spawned — one of
        :data:`~gptme_sessions.record.DISPATCH_KINDS`.  Defaults to the
        ``AGENT_DISPATCH_KIND`` environment variable (legacy alias:
        ``BOB_DISPATCH_KIND``).
    dispatch_id:
        Run-id of the dispatcher when the dispatcher is not itself a recorded
        session (e.g. an autonomous-fanout run, a spawn-workers run, or a
        project-monitoring slot unit name).  Complements ``parent_session_id``;
        use for dispatcher-run→child joins.  Defaults to the harness-neutral
        ``AGENT_DISPATCH_ID`` environment variable (legacy alias:
        ``BOB_DISPATCH_ID``), falling back to ``PM_DISPATCH_ID`` for the
        project-monitoring path.
    selector_decision_id:
        Id of the harness-selector decision row that chose this session's
        route.  Defaults to the ``AGENT_SELECTOR_DECISION_ID`` environment
        variable (legacy alias: ``BOB_SELECTOR_DECISION_ID``).
    dispatch_cause:
        Launcher-captured cause object, with caller-defined ``kind``/``id``
        and optional ``parent_session_id``, ``task``, ``pr``, or other metadata.
        When omitted, read JSON from ``AGENT_DISPATCH_CAUSE`` (legacy alias:
        ``BOB_DISPATCH_CAUSE``). Malformed JSON and
        non-object values are ignored. An explicit object, including an empty
        one, takes precedence. This does not change the lineage fields above.
    run_type:
        Pipeline / trigger name (e.g. ``"autonomous"``, ``"monitoring"``).
        Kept for backward compatibility; prefer ``trigger`` going forward.
    trigger:
        How the session was started: ``"timer"``, ``"dispatch"``, ``"manual"``,
        ``"spawn"``.  Records trigger mechanism as metadata without implying
        bandit treatment.  Added in PR #351.
    category:
        Work category for the session (e.g. ``"code"``, ``"infrastructure"``).
        When provided, used as-is (e.g. from a post-hoc classifier).
        When ``None`` and a trajectory is available, inferred from commit
        messages and file paths.
    recommended_category:
        Category recommended by the selector before the session ran
        (e.g. Thompson sampling, CASCADE). Stored alongside the actual
        category so drift between recommendation and reality is trackable.
    selector_mode:
        Which selector strategy was used to pick this session's work
        (e.g. ``"scored"``, ``"llm-context"``). Set by the CASCADE
        selector and forwarded by the runner so post-hoc analyses can
        compare outcomes across selector strategies.
    cascade_intent:
        Structured CASCADE selector metadata (for example ``{"reasons": [...],
        "constraints": [...]}``) captured before the session ran. Stored
        verbatim on the session record when provided.
    exit_code:
        Exit code from the agent process.  Non-zero (except 124 = timeout)
        marks the session as ``"failed"``.
    duration_seconds:
        Wall-clock duration.  Pass ``int(time.monotonic() - start_time)`` or
        the shell ``$SECONDS`` variable.
    trajectory_path:
        Path to the trajectory ``.jsonl`` file for this session.  Supports
        both gptme (``conversation.jsonl``) and Claude Code formats.
        Signal extraction is skipped if ``None`` or the file does not exist.
    start_commit:
        Git HEAD SHA *before* the session started.  Used for NOOP detection
        when no trajectory is available.
    end_commit:
        Git HEAD SHA *after* the session completed.
    deliverables:
        Explicit list of deliverables (commit SHAs, PR URLs).  If ``None``
        or empty, deliverables are extracted from the trajectory signals.
        When a trajectory is available, it is authoritative: caller-supplied
        SHAs are validated against trajectory SHAs; file-path-only trajectory
        items cannot validate caller SHAs, so both sets are kept.
    repo_commits:
        Caller-verified trailer-first discoveries, keyed by repository slug.
        Every SHA must have a Git-Session-Id matching this session. These are
        independent of workspace range SHAs. A mirrored SHA is one commit.
        Without a unique repo match its detail has sorted ``repo_candidates``
        instead of a ``repo``. Omit missing or unavailable discovery.
    journal_path:
        Path to the journal entry written during the session, if any.
        When ``None`` and a trajectory is available, auto-detected from
        the first ``/journal/`` write in the trajectory signals.
    session_id:
        Override the auto-generated session ID. Launchers should supply their
        immutable full run ID, not a reusable display label.
    session_label:
        Optional compact label for human display. It is not used for record
        lookup, mutation, or commit-trailer ownership; those use session_id.
    commit_trailers:
        Optional map of caller commit SHA → ``Git-Session-Id`` trailer values.
        Used to distinguish session-trailer-owned SHAs from untagged/ambiguous
        shared-range commits when a bound trajectory has file edits but no
        commit SHA. Missing entries are treated as untagged (ambiguous).
    commit_files:
        Optional map of caller commit SHA -> repo-relative paths it touched.
        Only used together with ``bookkeeping_path_prefixes``.
    bookkeeping_path_prefixes:
        Repo-relative path prefixes (e.g. ``("journal/", "tasks/")``) whose
        changes are bookkeeping, not deliverables. For grading, a commit whose
        known files (from ``commit_files``) all fall under these prefixes
        counts as file writes instead of a git commit. This applies to
        trajectory-detected commits (matched by SHA prefix) and to
        trailer-owned commits the extractor missed. Commits without file info
        are unchanged. The default (empty) keeps grading unchanged. The count
        of reclassified commits is recorded in
        ``record.grade_reasons["productivity"]``.
        Grading only: ``result.signals`` stays the original trajectory
        signals. Reclassification does not rewrite extractor output.
    harness_session_id:
        Harness-native session id used by the ``match-lessons`` hook to name its
        per-session events file (for Claude Code, the transcript UUID). Used to
        ingest ``lesson_events``. Defaults to ``$CC_SESSION_ID``, which the
        autonomous runner exports before launching the harness.
    harness_stderr_path:
        Optional path to a harness stderr log (e.g. gptme ``2>>`` capture from
        ``run.sh``). Used with the trajectory to populate ``failure_reason`` and
        ``error`` when ``exit_code`` is non-zero.
    failure_reason:
        Optional override for the coarse failure class. When ``None`` and the
        session failed, computed automatically.
    error:
        Optional override for error detail text. When ``None`` and the session
        failed, extracted from ``harness_stderr_path`` / trajectory.
    git_summary:
        Bounded Git output summary computed by a caller that owns commit
        attribution. Global shared-worktree dirt is discarded by the record.

    Returns
    -------
    PostSessionResult
        Contains the appended record, grade, signals, and token count.

    Outcome determination (priority order)
    ---------------------------------------
    1. ``exit_code not in (0, 124)`` → ``"failed"``
    2. Trajectory ``is_productive()`` → ``"productive"`` / ``"noop"``
    3. Git HEAD comparison (``start_commit != end_commit``) → productive / noop
    4. ``exit_code == 124`` (timeout, no other evidence) → ``"unknown"``
    5. Default: ``"unknown"`` (no signal available — callers should not
       treat this as productive *or* penalize it in bandits)
    6. Override: if step 2–5 yielded ``"noop"`` but the caller supplied
       explicit deliverables and the trajectory found no deliverables
       of its own (i.e. the trajectory couldn't validate or contradict
       the caller's evidence), upgrade to ``"productive"``.
    7. Unreliable-trajectory guard: a trajectory whose covered wall-clock is
       far below the caller-reported ``duration_seconds`` is likely truncated
       or misattributed (two concurrent same-backend sessions resolving to the
       same log dir). When such a trajectory says ``"noop"``:
       - If the caller supplied git-range deliverables, those commits are kept
         and the outcome is ``"productive"`` instead of a false ``"noop"``.
       - If the caller has no deliverables either, the outcome is ``"unknown"``
         (recording ``"noop"`` would unfairly penalize the backend's bandit
         weight for a session whose real work can't be observed).
    """
    if not isinstance(harness, str):
        raise TypeError("harness must be a str")
    if model is not None and not isinstance(model, str):
        raise TypeError("model must be a str or None")
    if context_tier is not None and context_tier not in VALID_CONTEXT_TIERS:
        raise ValueError(
            f"Invalid context_tier {context_tier!r}. Expected one of {sorted(VALID_CONTEXT_TIERS)}"
        )
    if ab_group is not None and ab_group not in VALID_AB_GROUPS:
        raise ValueError(
            f"Invalid ab_group {ab_group!r}. Expected one of {sorted(VALID_AB_GROUPS)}"
        )
    if reasoning_profile is not None and reasoning_profile not in VALID_REASONING_PROFILES:
        raise ValueError(
            f"Invalid reasoning_profile {reasoning_profile!r}. "
            f"Expected one of {sorted(VALID_REASONING_PROFILES)}"
        )
    reasoning_effort = normalize_reasoning_effort(reasoning_effort)
    _effort_warning = check_reasoning_effort(harness, reasoning_effort)
    if _effort_warning:
        logger.warning(_effort_warning)
    reasoning_tokens: int | None = None

    grade: float | None = None
    signals: dict[str, Any] | None = None
    provider: str | None = None
    stop_reason: str | None = None
    cost_usd: float | None = None
    served_model: str | None = None
    served_models: list[str] | None = None
    cache_creation_1h_tokens: int | None = None
    token_count: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cache_read_tokens: int | None = None
    sys_prompt_tokens: int | None = None
    context_peak_tokens: int | None = None
    context_window: int | None = None
    sys_prompt_bytes: int | None = None
    first_turn_bytes: int | None = None
    context_peak_bytes: int | None = None
    session_total_bytes: int | None = None
    traj_productive: bool | None = None
    summarizer_fired: bool | None = None
    ttft_ms_avg: float | None = None
    ttft_ms_p50: float | None = None
    gen_ms_total: float | None = None
    tool_ms_total: float | None = None
    subagent_summary: dict[str, Any] | None = None
    wake_summary: dict[str, Any] | None = None
    trajectory_revision: str | None = None

    # Bind evidence to the harness-native UUID, never the outer run UUID.
    cc_session_uuid = (
        (harness_session_id or os.environ.get("CC_SESSION_ID"))
        if harness == "claude-code"
        else None
    )
    trajectory_rejection = None
    if harness == "claude-code" and trajectory_path is not None and trajectory_path.is_file():
        try:
            validate_claude_trajectory(trajectory_path, cc_session_uuid)
        except TrajectoryIdentityError as exc:
            trajectory_rejection = exc.evidence
            logger.warning("Rejecting foreign trajectory %s: %s", trajectory_path, exc)
            trajectory_path = None

    # --- Extract signals from trajectory ---
    if trajectory_path is not None and trajectory_path.is_file():
        try:
            result = extract_from_path(trajectory_path)
            signals = result
            # Stamp after a successful extract so later syncs can skip
            # unchanged files. Same contract as gptme-sessions sync.
            trajectory_revision = trajectory_revision_for(trajectory_path)
            grade = result.get("grade")
            traj_productive = result.get("productive")
            usage = result.get("usage")
            # Per-step phase timings (gptme sessions only, gptme/gptme#3436).
            _traj_timings = result.get("timings")
            if _traj_timings:
                ttft_ms_avg = _traj_timings.get("ttft_ms_avg")
                ttft_ms_p50 = _traj_timings.get("ttft_ms_p50")
                gen_ms_total = _traj_timings.get("gen_ms_total")
                tool_ms_total = _traj_timings.get("tool_ms_total")
            # Subagent practice summary (count/depth/concurrency/classifier +
            # spared-context signals). Always present on a successful extract
            # (empty_summary() on the no-children/error path), so a plain dict
            # check is enough — no "truthy" guard that would drop an
            # all-zeros-but-real summary.
            _subagent_summary = result.get("subagent_summary")
            if isinstance(_subagent_summary, dict):
                subagent_summary = _subagent_summary
            if isinstance(result.get("wake_summary"), dict):
                wake_summary = result["wake_summary"]
            if usage:
                _provider = usage.get("provider")
                _stop_reason = usage.get("stop_reason")
                _cost = usage.get("cost")
                if isinstance(_provider, str) and _provider:
                    provider = _provider
                _served = usage.get("served_model")
                if isinstance(_served, str) and _served:
                    served_model = _served
                _served_all = usage.get("served_models")
                if isinstance(_served_all, list) and len(_served_all) > 1:
                    served_models = [str(m) for m in _served_all]
                if isinstance(_stop_reason, str) and _stop_reason:
                    stop_reason = _stop_reason
                if not isinstance(_cost, bool) and isinstance(_cost, (int, float)):
                    cost_usd = float(_cost)
                # Reasoning telemetry: caller-supplied effort wins; otherwise
                # take what the harness recorded in the trajectory.
                if reasoning_effort is None:
                    reasoning_effort = normalize_reasoning_effort(usage.get("reasoning_effort"))
                _reasoning_tokens = usage.get("reasoning_tokens")
                if not isinstance(_reasoning_tokens, bool) and isinstance(_reasoning_tokens, int):
                    reasoning_tokens = _reasoning_tokens
                _in = usage.get("input_tokens")
                _out = usage.get("output_tokens")
                _cc = usage.get("cache_creation_tokens")
                cache_creation_1h_tokens = usage.get("cache_creation_1h_tokens")
                _cr = usage.get("cache_read_tokens")
                _sys = usage.get("sys_prompt_tokens")
                _peak = usage.get("context_peak_tokens")
                _window = usage.get("context_window")
                input_tokens = int(_in) if _in is not None else None
                output_tokens = int(_out) if _out is not None else None
                cache_creation_tokens = int(_cc) if _cc is not None else None
                cache_read_tokens = int(_cr) if _cr is not None else None
                sys_prompt_tokens = int(_sys) if _sys is not None else None
                context_peak_tokens = int(_peak) if _peak is not None else None
                context_window = int(_window) if _window is not None else None
                # Byte-level metrics (model-independent; ErikBjare/bob#738)
                _sys_b = usage.get("sys_prompt_bytes")
                _first_b = usage.get("first_turn_bytes")
                _peak_b = usage.get("context_peak_bytes")
                _total_b = usage.get("session_total_bytes")
                sys_prompt_bytes = int(_sys_b) if _sys_b is not None else None
                first_turn_bytes = int(_first_b) if _first_b is not None else None
                context_peak_bytes = int(_peak_b) if _peak_b is not None else None
                session_total_bytes = int(_total_b) if _total_b is not None else None
            if isinstance(usage, dict) and "total_tokens" in usage:
                total = usage.get("total_tokens")
                if total is not None:
                    token_count = int(total)
        except Exception as e:
            # Signal extraction is non-fatal; proceed without signals
            logger.warning("Signal extraction from %s failed: %s", trajectory_path, e)

        # Use session_duration_s from signals when caller didn't provide duration.
        # Needed for Claude Code sessions where the Stop hook doesn't track wall-clock time.
        if duration_seconds == 0 and signals:
            duration_seconds = int(signals.get("session_duration_s") or 0)

        # Use model from trajectory signals when caller didn't provide one.
        # Needed when the hook payload doesn't include the model name (e.g. CC Stop hook).
        if (not model or model == "unknown") and signals:
            traj_model = (signals.get("usage") or {}).get("model")
            if traj_model:
                model = traj_model

        # Detect whether the tool-output summarizer fired.  Only gptme-format
        # trajectories populate this field (the trimmer plugin runs on gptme
        # sessions only); CC/Codex/Copilot leave it absent.
        if signals is not None:
            sf = signals.get("summarizer_fired")
            if sf is not None:
                summarizer_fired = bool(sf)

    # Whether the assigned trajectory plausibly covers the whole session. A
    # trajectory spanning far less wall-clock than the caller's duration is
    # likely truncated or misattributed (two concurrent same-backend sessions
    # resolving to the same gptme log dir), so it must not be allowed to drop
    # real git-range deliverables and record a false noop.
    trajectory_reliable = _trajectory_duration_reliable(signals, duration_seconds)

    # Trailer keys reach us from git output and caller payloads in either case;
    # normalize once so a mixed-case key cannot hide a foreign trailer (which
    # would let a sibling's commit keep credit) or a discovered one.
    if commit_trailers:
        normalized: dict[str, list[str]] = {}
        for key, values in commit_trailers.items():
            normalized.setdefault(str(key).strip().lower(), []).extend(values or [])
        commit_trailers = normalized

    # --- Resolve deliverables ---
    # Trajectory is the authoritative source when available.  Git-range commits
    # (caller-supplied via start_commit..HEAD) pick up commits from concurrent
    # sessions on the same branch — using them as-is causes cross-session
    # attribution inflation.
    #
    # The commit hook writes the harness-native id when no agent id was mapped
    # (interactive sessions, a launcher mapping not yet written): own it too.
    # Only ids bound to this session: the explicit harness_session_id and the
    # id its own transcript is named by. Never the CC_SESSION_ID env default,
    # which a nested session inherits from its launcher, and never a
    # transcript that identity validation rejected.
    own_aliases = (
        harness_session_id,
        None if trajectory_rejection else native_id_from_trajectory(trajectory_path),
    )
    # Capture caller-supplied deliverables *before* any merge so the outcome
    # override below (no-trajectory fallback) sees only pre-trajectory items.
    caller_deliverables: list[str] = list(deliverables) if deliverables else []
    # Reject known foreign caller SHAs before *every* resolution path, including
    # empty/unreliable/missing-trajectory fallbacks. Filtering scraped commits
    # alone can empty the trajectory and restore the same SHA via the fallback.
    caller_deliverables = [
        d
        for d in caller_deliverables
        if not (
            session_id
            and looks_like_sha(d)
            and classify_commit_ownership(
                d,
                session_id=session_id,
                session_aliases=own_aliases,
                trailer_ids=_trailer_ids_for(d, commit_trailers),
            )
            == "explicitly_foreign"
        )
    ]
    deliverables = caller_deliverables

    # Second-layer guard: a trajectory can look duration-reliable (it spans
    # the right wall-clock) yet still be unusable if the extractor doesn't
    # recognize the tool-call shape it used (see _trajectory_format_blind).
    # Only downgrade when the caller has evidence to fall back on — otherwise
    # this is indistinguishable from a genuine noop and the existing
    # unreliable-trajectory-with-no-deliverables path already records
    # "unknown" rather than penalizing the backend. Known foreign commits
    # were removed above and cannot serve as fallback evidence.
    _format_blind = False
    if trajectory_reliable and caller_deliverables and _trajectory_format_blind(signals):
        trajectory_reliable = False
        _format_blind = True
        logger.warning(
            "Trajectory reports zero tool calls over %ss — extractor may not "
            "support this trajectory format; trusting caller deliverables",
            signals.get("session_duration_s") if signals else None,
        )

    # Caller-verified Git-Session-Id discoveries, separate from workspace SHAs.
    # Repository identity is retained explicitly, never inferred from SHA alone.
    discovered_repos: dict[str, list[str]] = {}
    sources = (repo_commits or {}) if session_id else {}
    for repo in sorted(r for r in sources if isinstance(r, str) and r):
        for sha in sources[repo]:
            if isinstance(sha, str) and len(sha) == 40 and looks_like_sha(sha):
                slugs = discovered_repos.setdefault(sha.lower(), [])
                if not any(r.lower() == repo.lower() for r in slugs):
                    slugs.append(repo)
    repo_candidates = discovered_repos
    if discovered_repos and session_id:
        # An explicit contradictory trailer is stronger than caller discovery.
        discovered_repos = {
            sha: repos
            for sha, repos in discovered_repos.items()
            if classify_commit_ownership(
                sha,
                session_id=session_id,
                trailer_ids=_trailer_ids_for(sha, commit_trailers),
                session_aliases=own_aliases,
            )
            != "explicitly_foreign"
        }
        commit_trailers = dict(commit_trailers or {})
        commit_trailers.update({sha: [session_id] for sha in discovered_repos})
        deliverables = list(dict.fromkeys([*(deliverables or []), *discovered_repos]))
        caller_deliverables = list(dict.fromkeys([*caller_deliverables, *discovered_repos]))

    traj_deliverables = signals.get("deliverables", []) if signals else []
    traj_deliverable_details = signals.get("deliverable_details", []) if signals else []
    # Set when a foreign-trailer exclusion changed what the reward may credit;
    # keeps the raw ``signals`` dict untouched for ``PostSessionResult.signals``.
    signals_after_exclusion: dict[str, Any] | None = None
    foreign_traj = _foreign_trailer_traj_deliverables(
        traj_deliverables,
        session_id=session_id,
        commit_trailers=commit_trailers,
        session_aliases=own_aliases,
        repo_candidates=repo_candidates,
        trajectory_details=traj_deliverable_details or [],
    )
    if foreign_traj:
        logger.warning(
            "Dropping %d trajectory commit(s) whose Git-Session-Id names another session: %s",
            len(foreign_traj),
            sorted(foreign_traj)[:5],
        )
        traj_deliverables = [d for d in traj_deliverables if d not in foreign_traj]
        traj_deliverable_details = [
            d
            for d in traj_deliverable_details
            if not (isinstance(d, dict) and d.get("value") in foreign_traj)
        ]
        # Ownership exclusion must reach the reward, not just its display list.
        # Grade against a copy: PostSessionResult.signals is documented as the
        # raw extractor dict, so the exclusion cannot be written back into it.
        if signals is not None:
            excluded_signals = dict(signals)
            excluded_signals["git_commits"] = [
                value for value in signals.get("git_commits", []) if value not in foreign_traj
            ]
            excluded_signals["deliverables"] = traj_deliverables
            excluded_signals["deliverable_details"] = traj_deliverable_details
            traj_productive = is_productive(excluded_signals)
            excluded_signals["productive"] = traj_productive
            grade = round(
                grade_signals(excluded_signals, category=signals.get("inferred_category")), 4
            )
            signals_after_exclusion = excluded_signals
    extra_deliverable_details: list[dict[str, Any]] = []
    # Caller SHAs whose Git-Session-Id trailer proves this session made them
    # but which the trajectory extractor did not see (e.g. commit output piped
    # through ``| tail``). Git ownership is ground truth, so these count toward
    # the grade and the outcome, not just the deliverables list.
    trailer_owned_missed: list[str] = []

    if not deliverables:
        # No caller deliverables: use trajectory exclusively.
        deliverables = traj_deliverables
    elif signals is not None:
        # Trajectory was available — it is authoritative. File-only
        # trajectories cannot validate caller SHAs, so untagged shared-range
        # commits are ambiguous and dropped unless a Git-Session-Id trailer
        # proves ownership.
        # Removing foreign evidence must not turn an authoritative trajectory
        # into an empty-trajectory fallback that trusts unobserved caller SHAs.
        if traj_deliverables or foreign_traj:
            traj_sha_prefixes = _extract_traj_sha_prefixes(traj_deliverables)
            if traj_sha_prefixes:
                # Trajectory has commit SHAs — validate caller SHAs against them
                # and preserve non-SHA caller deliverables like PR URLs or files.
                # Trailer-owned SHAs the extractor missed are still session-owned.
                validated_shas = [
                    d
                    for d in caller_deliverables
                    if looks_like_sha(d) and _caller_sha_in_traj(d, traj_sha_prefixes)
                ]
                trailer_owned_shas: list[str] = []
                dropped_shas: list[str] = []
                for d in caller_deliverables:
                    if not looks_like_sha(d) or d in validated_shas:
                        continue
                    verdict = classify_commit_ownership(
                        d,
                        session_id=session_id,
                        session_aliases=own_aliases,
                        trailer_ids=_trailer_ids_for(d, commit_trailers),
                        traj_sha_prefixes=traj_sha_prefixes,
                    )
                    if verdict == "session_trailer_owned":
                        trailer_owned_shas.append(d)
                    else:
                        dropped_shas.append(d)
                trailer_owned_missed.extend(trailer_owned_shas)
                passthrough_non_sha = [d for d in caller_deliverables if not looks_like_sha(d)]
                if dropped_shas:
                    logger.warning(
                        "Dropping %d git-range commit(s) absent from trajectory "
                        "(likely from a concurrent session): %s",
                        len(dropped_shas),
                        dropped_shas[:5],
                    )
                deliverables = list(
                    dict.fromkeys(
                        traj_deliverables
                        + validated_shas
                        + trailer_owned_shas
                        + passthrough_non_sha
                    )
                )
                extra_deliverable_details = (
                    _build_caller_deliverable_details(
                        validated_shas,
                        provenance_class="session_committed",
                        evidence={"source": "caller", "validation": "trajectory_sha_prefix"},
                    )
                    + _build_caller_deliverable_details(
                        trailer_owned_shas,
                        provenance_class="session_trailer_owned",
                        evidence={"source": "caller", "validation": "git_session_id_trailer"},
                    )
                    + _build_caller_deliverable_details(
                        passthrough_non_sha,
                        provenance_class="fallback_observed",
                        evidence={"source": "caller", "reason": "non_sha_passthrough"},
                    )
                )
            else:
                # Trajectory has no surviving commit SHA. Untagged caller
                # SHAs from a shared git range are ambiguous, not owned
                # (ErikBjare/bob session 73be). Keep trajectory files and only
                # those caller SHAs whose Git-Session-Id trailer matches.
                kept_caller: list[str] = []
                extra_deliverable_details = []
                dropped_ambiguous: list[str] = []
                dropped_foreign: list[str] = []
                for item in caller_deliverables:
                    if looks_like_sha(item):
                        verdict = classify_commit_ownership(
                            item,
                            session_id=session_id,
                            session_aliases=own_aliases,
                            trailer_ids=_trailer_ids_for(item, commit_trailers),
                        )
                        if verdict == "session_trailer_owned":
                            kept_caller.append(item)
                            trailer_owned_missed.append(item)
                            extra_deliverable_details.extend(
                                _build_caller_deliverable_details(
                                    [item],
                                    provenance_class="session_trailer_owned",
                                    evidence={
                                        "source": "caller",
                                        "validation": "git_session_id_trailer",
                                    },
                                )
                            )
                        elif verdict == "explicitly_foreign":
                            dropped_foreign.append(item)
                        else:
                            dropped_ambiguous.append(item)
                    else:
                        kept_caller.append(item)
                        extra_deliverable_details.extend(
                            _build_caller_deliverable_details(
                                [item],
                                provenance_class="fallback_observed",
                                evidence={"source": "caller", "reason": "non_sha_passthrough"},
                            )
                        )
                if dropped_ambiguous or dropped_foreign:
                    logger.warning(
                        "Dropping %d ambiguous and %d foreign git-range commit(s); "
                        "trajectory has no surviving commit SHA: %s",
                        len(dropped_ambiguous),
                        len(dropped_foreign),
                        (dropped_ambiguous + dropped_foreign)[:5],
                    )
                deliverables = list(dict.fromkeys(kept_caller + traj_deliverables))
        else:
            # Trajectory ran but found no deliverables.
            if traj_productive is False and trajectory_reliable:
                # Trajectory explicitly says this was noop. Untagged caller SHAs
                # are treated as concurrent-session commits, but a SHA whose
                # Git-Session-Id trailer matches this session is owned no
                # matter what the extractor saw.
                for item in caller_deliverables:
                    if looks_like_sha(item) and (
                        classify_commit_ownership(
                            item,
                            session_id=session_id,
                            session_aliases=own_aliases,
                            trailer_ids=_trailer_ids_for(item, commit_trailers),
                        )
                        == "session_trailer_owned"
                    ):
                        trailer_owned_missed.append(item)
                caller_deliverables_unowned = [
                    d for d in caller_deliverables if d not in trailer_owned_missed
                ]
                if caller_deliverables_unowned:
                    _traj_tool_calls = (signals or {}).get("tool_calls") or {}
                    if _traj_tool_calls:
                        # Extractor recognized the format (non-empty tool_calls) but
                        # found no commits/writes. This is the "no-deliverables-with-commits"
                        # pattern: trajectory tool-call shape is known yet deliverables are
                        # empty while caller has git-range evidence. Sustained occurrences
                        # (especially with positive judge scores) indicate an extraction gap
                        # for a new or changed tool-call shape — check for new Codex shapes.
                        logger.warning(
                            "no-deliverables-with-commits: trajectory recognized %d tool "
                            "call type(s) (%s) but found no deliverables; dropping %d "
                            "caller commit(s) as concurrent-session SHAs. Sustained "
                            "recurrence suggests a signal-extraction gap.",
                            len(_traj_tool_calls),
                            ", ".join(sorted(_traj_tool_calls)[:5]),
                            len(caller_deliverables_unowned),
                        )
                    else:
                        logger.warning(
                            "Dropping %d git-range commit(s): trajectory determined "
                            "noop with no deliverables (SHAs from concurrent session)",
                            len(caller_deliverables_unowned),
                        )
                deliverables = list(trailer_owned_missed)
                extra_deliverable_details = _build_caller_deliverable_details(
                    trailer_owned_missed,
                    provenance_class="session_trailer_owned",
                    evidence={"source": "caller", "validation": "git_session_id_trailer"},
                )
            else:
                # Either the trajectory didn't rule out work, or it is
                # unreliable (covers far less wall-clock than the session ran,
                # so it is likely truncated or misattributed). Keep caller items
                # as best evidence.
                reason = "trajectory_unreliable" if traj_productive is False else "trajectory_empty"
                if caller_deliverables:
                    logger.warning(
                        "Trajectory %s; keeping %d caller-supplied deliverable(s)",
                        "is unreliable (duration mismatch)"
                        if reason == "trajectory_unreliable"
                        else "ran but found no deliverables",
                        len(caller_deliverables),
                    )
                deliverables = list(dict.fromkeys(caller_deliverables))
                # A discovered commit is trailer-verified by construction (the
                # caller matched this session's Git-Session-Id), so it earns
                # trailer-owned credit on this fallback path too, not only
                # fallback_observed credit.
                discovered_here = [item for item in deliverables if item in discovered_repos]
                trailer_owned_missed.extend(discovered_here)
                extra_deliverable_details = _build_caller_deliverable_details(
                    [item for item in deliverables if item not in discovered_repos],
                    provenance_class="fallback_observed",
                    evidence={"source": "caller", "reason": reason},
                ) + _build_caller_deliverable_details(
                    discovered_here,
                    provenance_class="session_trailer_owned",
                    evidence={"source": "caller", "validation": "git_session_id_trailer"},
                )
    # else: no trajectory (signals is None) — keep caller git-range as fallback.
    elif caller_deliverables:
        extra_deliverable_details = _build_caller_deliverable_details(
            caller_deliverables,
            provenance_class="fallback_observed",
            evidence={"source": "caller", "reason": "no_trajectory"},
        )

    trailer_owned_missed = list(dict.fromkeys(trailer_owned_missed))
    retired_placeholders = _placeholders_superseded_by_trailers(
        traj_deliverables if isinstance(traj_deliverables, list) else [],
        traj_deliverable_details if isinstance(traj_deliverable_details, list) else [],
        trailer_owned_missed,
    )
    if retired_placeholders:
        deliverables = [d for d in deliverables or [] if d not in retired_placeholders]

    deliverable_details = _merge_deliverable_details(
        deliverables=deliverables or [],
        trajectory_details=traj_deliverable_details
        if isinstance(traj_deliverable_details, list)
        else [],
        extra_details=extra_deliverable_details,
    )

    if discovered_repos:
        deliverable_details = _project_repo_commits(
            deliverable_details, discovered_repos, commit_trailers
        )
        deliverables = [d["value"] for d in deliverable_details]

    # Bookkeeping-only commits (journal entries, task-file edits) grade as file
    # writes, not commits. No-op unless the caller passes prefixes + file info.
    grading_signals = signals_after_exclusion if signals_after_exclusion is not None else signals
    bookkeeping_reclassified = 0
    if grading_signals is not None and grade is not None:
        grading_signals, bookkeeping_reclassified = reclassify_bookkeeping_commits(
            grading_signals, commit_files, bookkeeping_path_prefixes
        )
        if bookkeeping_reclassified:
            regraded = round(
                grade_signals(grading_signals, category=grading_signals.get("inferred_category")), 4
            )
            logger.info(
                "Re-graded %.4f -> %.4f: %d bookkeeping-only commit(s) counted as file writes",
                grade,
                regraded,
                bookkeeping_reclassified,
            )
            grade = regraded

    # Re-grade with git-proven commits the extractor missed. Commits only add
    # effective work units, so this can raise the grade but never lower it.
    if trailer_owned_missed and grading_signals is not None and grade is not None:
        with_trailer = dict(grading_signals)
        with_trailer["git_commits"] = [
            c for c in grading_signals.get("git_commits") or [] if c not in retired_placeholders
        ] + [f"(trailer-owned) ({sha[:12]})" for sha in trailer_owned_missed]
        adjusted, trailer_bookkeeping = reclassify_bookkeeping_commits(
            with_trailer, commit_files, bookkeeping_path_prefixes
        )
        bookkeeping_reclassified += trailer_bookkeeping
        regraded = round(
            grade_signals(adjusted, category=grading_signals.get("inferred_category")), 4
        )
        if regraded > grade:
            logger.info(
                "Re-graded %.4f -> %.4f with %d trailer-owned commit(s) the "
                "trajectory extractor missed",
                grade,
                regraded,
                len(trailer_owned_missed),
            )
            grade = regraded

    # --- Determine outcome ---
    # Priority order (highest → lowest):
    # 1. Non-zero exit (except 124) → failed
    # 2. Trajectory productive flag → productive / noop
    # 3. Git HEAD comparison → productive / noop
    # 4. Default → unknown (no signal — don't feed into bandits)
    #
    # Rationale: defaulting to "productive" inflates bandit reward signals
    # when callers omit trajectory/commit data.  "unknown" means "we don't
    # know" — callers should skip bandit updates rather than guess.
    # Records why an outcome was promoted away from what the primary signal
    # said. None means "no flip" — the signal was taken at face value.
    outcome_flip_reason: str | None = None
    # Records which missing/unreliable signal made an unknown outcome
    # unclassifiable. None for every non-unknown outcome.
    unknown_reason: str | None = None
    if exit_code not in (0, 124):
        outcome = "failed"
    elif traj_productive is not None:
        if traj_productive:
            outcome = "productive"
        elif trailer_owned_missed:
            # The extractor saw no work, but git proves this session committed.
            outcome = "productive"
            outcome_flip_reason = f"trailer_owned_commits:n={len(trailer_owned_missed)}"
        elif not trajectory_reliable and caller_deliverables:
            # Trajectory says noop but is unreliable and the caller observed
            # real git-range commits. Trust the commits.
            # Distinguish two sub-cases so audit consumers see the real cause:
            # - format_blind: trajectory had good wall-clock coverage but the
            #   extractor couldn't parse the tool-call shape (no duration mismatch)
            # - unreliable: trajectory covered far less wall-clock than the session
            outcome = "productive"
            outcome_flip_reason = (
                "format_blind_trajectory_caller_deliverables"
                if _format_blind
                else "unreliable_trajectory_caller_deliverables"
            )
        elif not trajectory_reliable and not caller_deliverables:
            # Trajectory is unreliable (truncated/misattributed) and no caller
            # deliverables exist — outcome is genuinely unknown.  Recording noop
            # here would penalize the backend in bandit scoring for a session
            # whose real work we can't observe.
            assert signals is not None  # implied by traj_productive is not None
            logger.warning(
                "Trajectory says noop but is unreliable (%d%% coverage); "
                "no caller deliverables — recording unknown",
                int(100 * (signals.get("session_duration_s", 0) / max(duration_seconds, 1))),
            )
            outcome = "unknown"
            unknown_reason = "trajectory_unreliable_no_deliverables"
        else:
            outcome = "noop"
    elif start_commit is not None and end_commit is not None:
        outcome = "productive" if start_commit != end_commit else "noop"
    elif (start_commit is None) != (end_commit is None):
        logger.warning(
            "Only one of start_commit/end_commit provided (%s=%r, %s=%r); git comparison skipped",
            "start_commit",
            start_commit,
            "end_commit",
            end_commit,
        )
        outcome = "unknown"
        unknown_reason = "partial_commit_refs"
    else:
        outcome = "unknown"
        unknown_reason = "no_trajectory_signal"

    # Override noop → productive when caller-supplied deliverables exist AND
    # no trajectory was available.  When a trajectory IS available it is
    # authoritative: git-range commits may be from concurrent sessions, so we
    # must not let them upgrade a trajectory-determined "noop" to "productive".
    if outcome in ("noop", "unknown") and caller_deliverables and signals is None:
        logger.info(
            "Overriding outcome %s→productive (no trajectory deliverables): "
            "%d caller-supplied deliverable(s)",
            outcome,
            len(caller_deliverables),
        )
        outcome_flip_reason = (
            f"no_trajectory_caller_deliverables:{outcome}->productive:n={len(caller_deliverables)}"
        )
        outcome = "productive"
        unknown_reason = None

    # --- Compute start_time / end_time from duration ---
    # The timestamp field is set by SessionRecord.__post_init__() at creation time.
    # We derive start/end from duration_seconds so time-based filtering works.
    if duration_seconds > 0:
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        start_dt = now - timedelta(seconds=duration_seconds)
        start_time_str = start_dt.isoformat()
        end_time_str = now.isoformat()
    else:
        start_time_str = None
        end_time_str = None

    # --- Category: inferred (actual) vs recommended (intended) ---
    inferred_category = signals.get("inferred_category") if signals else None
    # Actual category: explicit override > inferred from signals
    actual_category = category or inferred_category

    # --- Build SessionRecord kwargs ---
    record_kwargs: dict[str, Any] = {
        "harness": harness,
        "model": model or "unknown",
        "run_type": run_type or "unknown",
        "outcome": outcome,
        "exit_code": exit_code,
        "duration_seconds": duration_seconds,
        "start_time": start_time_str,
        "end_time": end_time_str,
        "deliverables": deliverables,
        "deliverable_details": deliverable_details,
    }
    if provider is not None:
        record_kwargs["provider"] = provider
    if served_model is not None:
        record_kwargs["served_model"] = served_model
    if served_models is not None:
        record_kwargs["served_models"] = served_models
    if stop_reason is not None:
        record_kwargs["stop_reason"] = stop_reason
    if cost_usd is not None:
        record_kwargs["cost_usd"] = cost_usd
    if reasoning_effort is None and signals:
        reasoning_effort = normalize_reasoning_effort(signals.get("reasoning_effort"))
    if reasoning_effort is not None:
        record_kwargs["reasoning_effort"] = reasoning_effort
    if reasoning_profile is not None:
        record_kwargs["reasoning_profile"] = reasoning_profile
    if reasoning_tokens is not None:
        record_kwargs["reasoning_tokens"] = reasoning_tokens
    if outcome_flip_reason is not None:
        record_kwargs["outcome_flip_reason"] = outcome_flip_reason
    if unknown_reason is not None:
        record_kwargs["unknown_reason"] = unknown_reason
    if context_tier is not None:
        record_kwargs["context_tier"] = context_tier
    if ab_group is not None:
        record_kwargs["ab_group"] = ab_group
    if tier_version is not None:
        record_kwargs["tier_version"] = tier_version
    if trigger is not None:
        record_kwargs["trigger"] = trigger
    # Dispatch lineage: explicit argument wins, else the spawner's environment.
    # The neutral AGENT_* name is preferred over the legacy BOB_* alias; both
    # are accepted so a forked agent can export a non-Bob-named variable.
    # SessionRecord validates both (unknown kind -> None, self-parent -> None).
    resolved_parent = (
        parent_session_id
        or os.environ.get("AGENT_PARENT_SESSION_ID")
        or os.environ.get("BOB_PARENT_SESSION_ID")
        or None
    )
    if resolved_parent is not None:
        record_kwargs["parent_session_id"] = resolved_parent
    resolved_dispatch_kind = (
        dispatch_kind
        or os.environ.get("AGENT_DISPATCH_KIND")
        or os.environ.get("BOB_DISPATCH_KIND")
        or None
    )
    if resolved_dispatch_kind is not None:
        record_kwargs["dispatch_kind"] = resolved_dispatch_kind
    # dispatch_id: the run-id of a dispatcher that is not itself a session.
    # Distinct from parent_session_id, which links session→session.
    #
    # AGENT_DISPATCH_ID is the harness-neutral name every dispatcher can export
    # (autonomous-fanout.sh, spawn-workers.sh, ...).  BOB_DISPATCH_ID is the
    # legacy alias and PM_DISPATCH_ID stays as a
    # fallback because project-monitoring slot units already set it and its
    # value is joined against the PM ledger; keeping both lets the PM path work
    # unchanged while non-PM dispatchers stop being forced to borrow a
    # PM-flavoured variable name to get their run-id recorded.
    resolved_dispatch_id = (
        dispatch_id
        or os.environ.get("AGENT_DISPATCH_ID")
        or os.environ.get("BOB_DISPATCH_ID")
        or os.environ.get("PM_DISPATCH_ID")
        or None
    )
    if resolved_dispatch_id is not None:
        record_kwargs["dispatch_id"] = resolved_dispatch_id
    resolved_dispatch_cause = dispatch_cause
    if resolved_dispatch_cause is None:
        raw_dispatch_cause = os.environ.get("AGENT_DISPATCH_CAUSE") or os.environ.get(
            "BOB_DISPATCH_CAUSE"
        )
        if raw_dispatch_cause:
            try:
                resolved_dispatch_cause = json.loads(raw_dispatch_cause)
            except json.JSONDecodeError:
                pass
    if isinstance(resolved_dispatch_cause, dict):
        record_kwargs["dispatch_cause"] = resolved_dispatch_cause
    resolved_selector_decision_id = (
        selector_decision_id
        or os.environ.get("AGENT_SELECTOR_DECISION_ID")
        or os.environ.get("BOB_SELECTOR_DECISION_ID")
        or None
    )
    if resolved_selector_decision_id is not None:
        record_kwargs["selector_decision_id"] = resolved_selector_decision_id
    if actual_category is not None:
        record_kwargs["category"] = actual_category
    if recommended_category is not None:
        record_kwargs["recommended_category"] = recommended_category
    if selector_mode is not None:
        record_kwargs["selector_mode"] = selector_mode
    if cascade_intent is not None:
        record_kwargs["cascade_intent"] = cascade_intent
    if trajectory_path is not None:
        record_kwargs["trajectory_path"] = str(trajectory_path)
        session_name = extract_session_name(harness, trajectory_path)
        if session_name:
            record_kwargs["session_name"] = session_name
        project = extract_project(harness, trajectory_path)
        if project:
            record_kwargs["project"] = project
    if trajectory_revision is not None:
        record_kwargs["trajectory_revision"] = trajectory_revision
    # Fallback: if caller didn't provide journal_path, use the first
    # journal path extracted from the trajectory signals.
    if journal_path is None and signals:
        traj_journals = signals.get("journal_paths", [])
        if traj_journals:
            # First chronological write is the journal creation (not a later edit)
            journal_path = traj_journals[0]
            logger.info("Auto-detected journal_path from trajectory: %s", journal_path)
    if journal_path is not None:
        record_kwargs["journal_path"] = journal_path
        # Voice-quality signal: scan the journal prose for regex LLM smells.
        # Cheap (stdlib regex), best-effort — never let it break recording.
        try:
            smell = compute_smell_score(journal_path)
            if smell is not None:
                record_kwargs["smell_score"] = smell
        except Exception:  # pragma: no cover - defensive; smell is non-critical
            logger.warning("smell-score computation failed", exc_info=True)
    if session_id is not None:
        record_kwargs["session_id"] = session_id
    if session_label is not None:
        record_kwargs["session_label"] = session_label
    if token_count is not None:
        record_kwargs["token_count"] = token_count
    if input_tokens is not None:
        record_kwargs["input_tokens"] = input_tokens
    if output_tokens is not None:
        record_kwargs["output_tokens"] = output_tokens
    if cache_creation_tokens is not None:
        record_kwargs["cache_creation_tokens"] = cache_creation_tokens
    if cache_creation_1h_tokens is not None:
        record_kwargs["cache_creation_1h_tokens"] = cache_creation_1h_tokens
    if cache_read_tokens is not None:
        record_kwargs["cache_read_tokens"] = cache_read_tokens
    if sys_prompt_tokens is not None:
        record_kwargs["sys_prompt_tokens"] = sys_prompt_tokens
    if context_peak_tokens is not None:
        record_kwargs["context_peak_tokens"] = context_peak_tokens
    if context_window is not None:
        record_kwargs["context_window"] = context_window
    if sys_prompt_bytes is not None:
        record_kwargs["sys_prompt_bytes"] = sys_prompt_bytes
    if first_turn_bytes is not None:
        record_kwargs["first_turn_bytes"] = first_turn_bytes
    if context_peak_bytes is not None:
        record_kwargs["context_peak_bytes"] = context_peak_bytes
    if session_total_bytes is not None:
        record_kwargs["session_total_bytes"] = session_total_bytes
    if summarizer_fired is not None:
        record_kwargs["summarizer_fired"] = summarizer_fired
    if ttft_ms_avg is not None:
        record_kwargs["ttft_ms_avg"] = ttft_ms_avg
    if ttft_ms_p50 is not None:
        record_kwargs["ttft_ms_p50"] = ttft_ms_p50
    if gen_ms_total is not None:
        record_kwargs["gen_ms_total"] = gen_ms_total
    if tool_ms_total is not None:
        record_kwargs["tool_ms_total"] = tool_ms_total
    if subagent_summary is not None:
        record_kwargs["subagent_summary"] = subagent_summary
    if wake_summary is not None:
        record_kwargs["wake_summary"] = wake_summary
    if git_summary is not None:
        record_kwargs["git_summary"] = dict(git_summary)

    if exit_code != 0:
        if failure_reason is None or error is None:
            auto_reason, auto_error = capture_session_failure(
                exit_code=exit_code,
                duration_seconds=duration_seconds,
                input_tokens=input_tokens,
                trajectory_path=trajectory_path,
                harness_stderr_path=harness_stderr_path,
            )
            if failure_reason is None:
                failure_reason = auto_reason
            if error is None:
                error = auto_error
        if failure_reason is not None:
            record_kwargs["failure_reason"] = failure_reason
        if error is not None:
            record_kwargs["error"] = error

    # Harness supply: lessons injected during this session. gptme injects its
    # own lessons and receipts them under the session's log dir, so the CC
    # loader is never consulted for it: that loader falls back to
    # $CC_SESSION_ID, which a gptme worker spawned inside a Claude Code process
    # tree inherits, and an empty receipt store would then attach the parent's
    # lessons to this record.
    if harness == "gptme":
        lesson_events = (
            load_gptme_lesson_events(trajectory_path.parent) if trajectory_path is not None else []
        )
    else:
        # Defaults to $CC_SESSION_ID so callers inside the session's process
        # tree get this for free.
        lesson_events = load_lesson_events(harness_session_id)
    if lesson_events:
        record_kwargs["lesson_events"] = lesson_events

    record_kwargs["cc_session_uuid"] = cc_session_uuid
    record_kwargs["trajectory_rejection"] = trajectory_rejection
    record = SessionRecord(**record_kwargs)
    # Harness-reported cost (including a real 0.0) is already on the record.
    # Claude Code / grok-build trajectories commonly have tokens and no cost;
    # fill a gptme-usage estimate so cost_usd is not permanently null. Skip
    # when every token field is missing or zero — inventing a number from
    # model identity alone is worse than leaving the field empty.
    if cost_usd is None and any(
        value not in (None, 0)
        for value in (record.token_count, record.input_tokens, record.output_tokens)
    ):
        try:
            estimated = estimate_record_cost(record)
        except Exception:
            logger.warning("cost estimate failed (non-fatal)", exc_info=True)
            estimated = None
        if estimated is not None:
            record.cost_usd = estimated
            cost_usd = estimated
    if grade is not None:
        record.set_productivity_grade(grade)
        if bookkeeping_reclassified:
            record.grade_reasons["productivity"] = (
                f"bookkeeping_commits_as_writes:n={bookkeeping_reclassified}"
            )
        # NOTE: Weighted multi-dim combine (productivity × alignment × harm)
        # is handled by compute-harm-signal.py after harm grades are computed.
        # At post_session time only productivity is available, so there is
        # nothing to combine yet.
    if journal_path is not None:
        try:
            existing_session_ids = [
                r.session_id
                for r in store.load_all()
                if r.journal_path == journal_path and r.session_id != record.session_id
            ]
            if existing_session_ids:
                truncated = existing_session_ids[:8]
                suffix = (
                    f" (and {len(existing_session_ids) - 8} more)"
                    if len(existing_session_ids) > 8
                    else ""
                )
                logger.warning(
                    "journal_path %s already used by other session_ids: %s%s",
                    journal_path,
                    ", ".join(str(sid) for sid in truncated),
                    suffix,
                )
        except Exception as e:
            logger.warning("Duplicate journal_path check failed (non-fatal): %s", e)
    store.append(record)

    return PostSessionResult(
        record=record,
        grade=grade,
        signals=signals,
        provider=provider,
        stop_reason=stop_reason,
        cost_usd=cost_usd,
        served_model=served_model,
        reasoning_effort=reasoning_effort,
        reasoning_profile=reasoning_profile,
        reasoning_tokens=reasoning_tokens,
        token_count=token_count,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_creation_1h_tokens=cache_creation_1h_tokens,
        cache_read_tokens=cache_read_tokens,
        sys_prompt_tokens=sys_prompt_tokens,
        context_peak_tokens=context_peak_tokens,
        context_window=context_window,
        sys_prompt_bytes=sys_prompt_bytes,
        first_turn_bytes=first_turn_bytes,
        context_peak_bytes=context_peak_bytes,
        session_total_bytes=session_total_bytes,
    )
