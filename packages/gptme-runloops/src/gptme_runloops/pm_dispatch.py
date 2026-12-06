"""Project monitoring dispatch primitives.

Generic dispatch logic extracted from the bash project-monitoring system:
- Lane classification (fast vs slow partitions)
- Dispatch telemetry ledger
- Slot/concurrency management

These classes model the bash dispatch logic and are used both for testing
and as the design spec for future Python-native dispatch. The bash scripts
remain the primary dispatch path (see project-monitoring-upstream-overhaul).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, cast

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    _fcntl = None  # type: ignore[assignment]

# Slow-lane item types — items that need deep investigation (PR reviews,
# CI diagnostics, merge conflicts, Greptile issues). Fast lane is anything
# else (notifications, assigned issues).
SLOW_LANE_TYPES: set[str] = {
    "pr_update",
    "pr_never_checked",
    "contributor_ci_failure",
    "contributor_unreviewed",
    "ci_failure",
    "master_ci_failure",
    "merge_conflict",
    "reviewer_needs_fix",
    "reviewer_needs_improvement",
    "greptile_convergence_adjudication",
}

# Default slot cap for concurrent dispatch workers
DEFAULT_SLOT_CAP = 3

# Default number of fast-lane burst slots above cap
DEFAULT_FAST_BURST_ALLOWANCE = 1

# Minimum bandit observations before preferring bandit routing over static fallback
MIN_BANDIT_OBSERVATIONS = 5


# Repositories excluded from PM dispatch entirely.
# No repos are excluded by default; sessions should act (fix conflicts, escalate)
# rather than noop even in repos with AI-unwelcoming communities.
# Operator escape hatch: set PM_DISPATCH_EXCLUDE_REPOS=owner/repo1,owner/repo2 or owner/*
# to opt out specific repos.  Set to empty string explicitly to make the intent clear.
PM_DISPATCH_EXCLUDE_REPOS_ENV = "PM_DISPATCH_EXCLUDE_REPOS"

# Prefix for transient slot unit names (``<prefix>-<lane>-slot-<key>``).
# Defaults to Bob's ``bob-pm`` so existing deployments keep their unit names;
# other agents set ``PM_UNIT_PREFIX`` (e.g. ``alice-pm``) so their slots do not
# collide with, or get counted against, another agent's on a shared host.
PM_UNIT_PREFIX_ENV = "PM_UNIT_PREFIX"
DEFAULT_UNIT_PREFIX = "bob-pm"


def _resolve_unit_prefix(unit_prefix: str | None = None) -> str:
    return unit_prefix or os.environ.get(PM_UNIT_PREFIX_ENV) or DEFAULT_UNIT_PREFIX


_PM_DISPATCH_EXCLUDE_REPOS_DEFAULT: tuple[str, ...] = ()


def _get_excluded_repo_patterns() -> tuple[str, ...]:
    """Return repo patterns excluded from PM dispatch.

    Reads ``PM_DISPATCH_EXCLUDE_REPOS`` (comma-separated ``owner/repo`` or
    ``owner/*`` globs).  No repos are excluded by default — the env var is an
    operator escape hatch for cases where dispatch to a repo is genuinely
    unwanted.  Set to an empty string (or leave unset) to run without any
    exclusions.
    """
    raw = os.environ.get(PM_DISPATCH_EXCLUDE_REPOS_ENV)
    if raw is not None:
        env_patterns = tuple(r.strip() for r in raw.split(",") if r.strip())
        # Empty string or unset → no exclusions.
        if not env_patterns:
            return ()
        return _PM_DISPATCH_EXCLUDE_REPOS_DEFAULT + tuple(
            p for p in env_patterns if p not in _PM_DISPATCH_EXCLUDE_REPOS_DEFAULT
        )
    return _PM_DISPATCH_EXCLUDE_REPOS_DEFAULT


def _repo_is_excluded(repo: str, patterns: tuple[str, ...] | None = None) -> bool:
    """Return True if *repo* matches any exclusion pattern.

    Supports exact match (``owner/repo``) and owner-glob (``owner/*``).
    Matching is case-insensitive: GitHub repo names are case-preserving but
    case-insensitive for identification, so ``activitywatch/aw-webui`` will
    match an ``ActivityWatch/*`` pattern regardless of casing in the
    pipeline source.
    """
    import fnmatch

    if patterns is None:
        patterns = _get_excluded_repo_patterns()
    # Guard against None repo (e.g. a malformed SlotItem from a JSONL line
    # lacking a "repo" field).  Previously derive_slot_key tolerated None by
    # stringifying it to "None#…"; we keep the same permissive behaviour here
    # rather than raising.
    repo_lower = (repo or "").lower()
    return any(fnmatch.fnmatch(repo_lower, pat.lower()) for pat in patterns)


# Repositories that receive automated shadow PR reviews (no Greptile free tier).
# Override at runtime via AUTOMATED_PR_REVIEW_REPOS=owner/repo1,owner/repo2.
_AUTOMATED_PR_REVIEW_REPOS_DEFAULT: frozenset[str] = frozenset()


def _automated_pr_review_allowlist() -> frozenset[str]:
    """Return the set of repos that get automated shadow PR reviews.

    Populated from the AUTOMATED_PR_REVIEW_REPOS env var (comma-separated
    ``owner/repo`` values). Empty by default so the feature is opt-in.
    """
    raw = os.environ.get("AUTOMATED_PR_REVIEW_REPOS", "")
    if not raw.strip():
        return _AUTOMATED_PR_REVIEW_REPOS_DEFAULT
    return frozenset(r.strip() for r in raw.split(",") if r.strip())


logger = logging.getLogger(__name__)


def is_direct_mention(detail: str) -> bool:
    """Return True when *detail* marks a direct Erik @Bob mention handoff.

    Mirrors the bash ``item_detail_is_direct_mention()`` function in
    ``project-monitoring-dispatch.sh``.  Two upstream sources produce
    different marker shapes:

    * ``activity-gate.sh`` emits the raw GitHub notification ``reason`` as
      detail tokens joined by ``"; "``.  A bare ``"mention"`` token means a
      direct @Bob mention; ``"team_mention"`` and others do not qualify.
    * ``assigned_issue_pending_reply.py`` embeds
      ``source: direct_mention_handoff`` inside the detail string.

    Direct Erik mentions are high-signal asks — dispatching them to the
    cheap fast-lane model causes NOOPs (ErikBjare/bob#907).
    """
    if "direct_mention_handoff" in detail:
        return True
    for tok in detail.split(";"):
        if tok.strip() == "mention":
            return True
    return False


# Agent-msg senders whose mail gets Erik's priority: ``erik`` and ``erbot``
# (his interactive agent sessions, which send under their own name so that
# replies do not page him; some still send as ``erik``). Priority only: this
# grants no authority. Mail is unsigned, and an erbot message is never Erik's
# approval. Call the predicates below; do not copy this list.
PRINCIPAL_SENDERS = ("erik", "erbot")


def is_principal_sender(sender: str) -> bool:
    """Return True when mail from *sender* gets Erik's priority.

    Scheduling only. ``erbot`` is Erik's agent and does not carry Erik's
    authority: never treat its mail as Erik's approval of anything Erik must
    decide. Its merge decisions are its own GitHub actions, verifiable on the PR.
    """
    return sender.strip().lower() in PRINCIPAL_SENDERS


def is_erik_agent_message(detail: str) -> bool:
    """Return True when *detail* describes a peer-agent message from a principal.

    Agent-msg items carry ``sender=<name>`` in their detail. A message from
    Erik or erbot (:func:`is_principal_sender`) is a high-signal ask like a
    direct mention, so it gets the same timeout floor: a 900 s fast-lane session
    was cut while its commit was still running (2026-11-12, mail
    20261112-112321).

    Only the first ``sender=`` field counts: the detail is
    ``file=... sender=<actual> subject=...``, so a later ``sender=erik`` in a
    peer's subject must not take over the classification (gptme-contrib#2504).
    """
    match = re.search(r"(?:^|[\s;])sender=([^\s;]+)", detail, re.IGNORECASE)
    return match is not None and is_principal_sender(match.group(1))


# --- Data classes ---


@dataclass
class SlotItem:
    """A grouped work item eligible for slot-based dispatch.

    Mirrors a single JSONL line from the grouped_items.jsonl file.
    """

    repo: str
    number: int | None
    types: list[str]
    title: str = ""
    url: str = ""
    detail: str = ""
    notification_states: list[dict[str, str]] = field(default_factory=list)


@dataclass
class LedgerEntry:
    """A single dispatch ledger entry (one JSONL line)."""

    timestamp: str
    phase: str
    lane: str
    dispatch_id: str
    unit_name: str
    item_refs: list[str]
    running_units: int | None = None
    cap: int | None = None
    note: str | None = None
    successes: int | None = None
    failures: int | None = None
    duration_seconds: int | None = None

    @classmethod
    def now(
        cls,
        phase: str,
        lane: str,
        dispatch_id: str,
        unit_name: str,
        item_refs: list[str] | None = None,
        **kwargs: Any,
    ) -> LedgerEntry:
        """Create an entry with auto-timestamp."""
        return cls(
            timestamp=datetime.now(timezone.utc).isoformat(),
            phase=phase,
            lane=lane,
            dispatch_id=dispatch_id,
            unit_name=unit_name,
            item_refs=item_refs or [],
            **{
                k: v
                for k, v in kwargs.items()
                if k in {f.name for f in fields(cls)} and v is not None
            },
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "timestamp": self.timestamp,
            "phase": self.phase,
            "lane": self.lane,
            "dispatch_id": self.dispatch_id,
        }
        result["unit_name"] = self.unit_name
        if self.item_refs is not None:
            result["item_refs"] = self.item_refs
        if self.running_units is not None:
            result["running_units"] = self.running_units
        if self.cap is not None:
            result["cap"] = self.cap
        if self.note:
            result["note"] = self.note
        if self.successes is not None:
            result["successes"] = self.successes
        if self.failures is not None:
            result["failures"] = self.failures
        if self.duration_seconds is not None:
            result["duration_seconds"] = self.duration_seconds
        return result


# --- Bash-compatible full ledger entry ---
#
# The bash ``append_dispatch_ledger()`` function writes a richer schema than
# ``LedgerEntry.to_dict()``: it preserves a ``unit`` field name, plus
# ``item_count``, ``types`` (deduped sorted), and ``items`` (capped at 20)
# derived from the dispatched work file. ``build_full_ledger_entry()`` is the
# canonical Python reimplementation so the bash heredoc can be replaced with
# a thin module call without changing the on-disk JSONL schema.


def _maybe_int(value: str | int | None) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# Phases that assert a dispatch reached the end of its item loop. Only these
# carry a derived ``outcome`` — the ``skipped_*`` phases never ran anything.
TERMINAL_LEDGER_PHASES = frozenset({"completed"})

OUTCOME_SUCCEEDED = "succeeded"
OUTCOME_FAILED = "failed"
OUTCOME_NO_EFFECT = "no_effect"
OUTCOME_DEFERRED = "deferred"

# Observable-effect verdicts (see worker_records.derive_effect_signal).
EFFECT_OBSERVED = "observed"
EFFECT_NONE = "none"
EFFECT_UNKNOWN = "unknown"


def derive_dispatch_outcome(
    phase: str,
    exit_code: str | int | None,
    failures: str | int | None,
    effect: str | None = None,
) -> str | None:
    """Derive a dispatch's recorded outcome from its exit status and effect.

    **Invariant**: a recorded outcome is never asserted independently of the
    worker's exit status *and* its observable external effect.
    ``phase="completed"`` only means "the item loop returned" — it says
    nothing about whether the work succeeded. This function is the single
    place that decides.

    Returns ``None`` for non-terminal phases (``launched``/``started``/
    ``skipped_*``), which carry no outcome at all.

    Terminal phases resolve in this order:

    :data:`OUTCOME_FAILED`
        ``exit_code`` present and non-zero, or ``failures`` greater than
        zero. Either bad signal is sufficient.
    :data:`OUTCOME_DEFERRED`
        Lock-busy exit 75/76: the session did no work and the item remains
        pending for a later dispatcher cycle. The row keeps the raw exit code.
    :data:`OUTCOME_NO_EFFECT`
        Clean exit, but the item was observed *not* to change — no push, no
        comment, no state transition. The worker exited 0 and may well have
        narrated success; nothing reached GitHub. Real instance:
        gptme/gptme#3468, where every ``git push`` failed on a pre-push
        guard after the fix was committed locally.
    ``None``
        No usable signal at all — neither exit status nor failure count.
        Refuses to assert success rather than guessing.
    :data:`OUTCOME_SUCCEEDED`
        Clean exit and no contrary evidence.

    ``effect=EFFECT_UNKNOWN`` (or ``None``) does not by itself block
    ``succeeded`` — but the pair is recorded separately on the ledger row so
    a reader can tell corroborated success from merely-uncontradicted
    success. See ``scripts/monitoring/pm-outcome-integrity.py``.
    """
    if phase not in TERMINAL_LEDGER_PHASES:
        return None

    code = _maybe_int(exit_code)
    fails = _maybe_int(failures)
    effect_norm = str(effect).strip().lower() if effect else ""

    if fails is not None and fails > 0:
        return OUTCOME_FAILED
    if code in (75, 76):
        return OUTCOME_DEFERRED
    if code is not None and code != 0:
        return OUTCOME_FAILED
    if effect_norm == EFFECT_NONE:
        # Exit status says fine; the world says nothing happened. The world wins.
        return OUTCOME_NO_EFFECT
    if code is None and fails is None:
        # Nothing observable to derive from — refuse to assert success.
        return None
    return OUTCOME_SUCCEEDED


def build_full_ledger_entry(
    *,
    phase: str,
    lane: str = "mixed",
    dispatch_id: str | None = None,
    unit_name: str | None = None,
    work_file: str | Path | None = None,
    running_units: str | int | None = None,
    cap: str | int | None = None,
    note: str | None = None,
    successes: str | int | None = None,
    failures: str | int | None = None,
    timeouts: str | int | None = None,
    duration_seconds: str | int | None = None,
    exit_code: str | int | None = None,
    effect: str | None = None,
    infra_failure: str | None = None,
    timestamp: str | None = None,
    max_items: int = 20,
) -> dict[str, Any]:
    """Build the full bash-compatible dispatch ledger entry.

    Mirrors the on-disk schema produced by the bash
    ``append_dispatch_ledger()`` function:
    ``timestamp/phase/lane/dispatch_id/unit/item_count/item_refs/types/items``
    plus optional ``running_units/cap/note/successes/failures/timeouts/duration_seconds``
    and the derived pair ``exit_code``/``outcome`` (see
    :func:`derive_dispatch_outcome`).

    The ``items`` list is capped at *max_items* entries (default 20). Items
    are read from *work_file* (a JSONL of grouped items) when provided.
    """
    items: list[dict[str, Any]] = []
    type_set: set[str] = set()
    item_refs: list[str] = []

    if work_file:
        path = Path(work_file)
        if path.is_file():
            for raw in path.read_text(encoding="utf-8").splitlines():
                if not raw.strip():
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                repo = str(item.get("repo", "") or "")
                number = item.get("number")
                item_types = item.get("types")
                if not isinstance(item_types, list) or not item_types:
                    single_type = item.get("type")
                    item_types = [single_type] if isinstance(single_type, str) else []
                original_types = [t for t in item_types if isinstance(t, str) and t]
                # Match RunItem's execution boundary: a mixed contributor
                # review suppresses repair/notification work, not delivers it.
                normalized_types = (
                    ["contributor_unreviewed"]
                    if "contributor_unreviewed" in original_types
                    else original_types
                )
                type_set.update(normalized_types)
                if number is not None:
                    item_refs.append(f"{repo}#{number}")
                # Carry the item detail (e.g. the notification reason token and
                # any "; actor_class=..." suffix) into the ledger so the
                # event-value report can segment dispatches by reason and actor
                # class. Bounded so a CI-receipt detail cannot bloat the row.
                detail = item.get("detail")
                if detail is not None and not isinstance(detail, str):
                    detail = str(detail)
                items.append(
                    {
                        "repo": repo,
                        "number": number,
                        "types": normalized_types,
                        **(
                            {"original_types": original_types}
                            if original_types != normalized_types
                            else {}
                        ),
                        "title": item.get("title"),
                        "detail": detail[:300] if detail else None,
                    }
                )

    return {
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "phase": phase,
        "lane": lane,
        "dispatch_id": dispatch_id or None,
        "unit": unit_name or None,
        "item_count": len(items),
        "item_refs": list(dict.fromkeys(item_refs)),
        "types": sorted(type_set),
        "items": items[:max_items],
        "running_units": _maybe_int(running_units),
        "cap": _maybe_int(cap),
        "note": note or None,
        "successes": _maybe_int(successes),
        "failures": _maybe_int(failures),
        "timeouts": _maybe_int(timeouts),
        "duration_seconds": _maybe_int(duration_seconds),
        "exit_code": _maybe_int(exit_code),
        "effect": (effect or None) if phase in TERMINAL_LEDGER_PHASES else None,
        "outcome": derive_dispatch_outcome(phase, exit_code, failures, effect),
        # Why the worker died when the cause was infrastructure (CC auth
        # expiry / subscription rate limit), not the work. Read by
        # pm_dispatch_recovery to re-arm without charging the retry budget.
        "infra_failure": (infra_failure or None)
        if phase in TERMINAL_LEDGER_PHASES
        else None,
    }


def _fsync_directory(path: Path) -> None:
    """Persist a newly-created ledger name before acknowledging it."""
    if not hasattr(os, "O_DIRECTORY"):
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _ledger_lock(path: Path):
    """Serialize appenders on a permanent sidecar inode."""
    lock_path = path.with_name(path.name + ".lock")
    lock_created = not lock_path.exists()
    with lock_path.open("a", encoding="utf-8") as lock_fh:
        if _fcntl is not None:
            _fcntl.flock(lock_fh, _fcntl.LOCK_EX)
        if lock_created:
            _fsync_directory(path.parent)
        try:
            yield
        finally:
            if _fcntl is not None:
                _fcntl.flock(lock_fh, _fcntl.LOCK_UN)


def _append_ledger_json(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _ledger_lock(path):
        created = not path.exists()
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if created:
            _fsync_directory(path.parent)


def append_full_ledger_entry(
    ledger_path: str | Path,
    **kwargs: Any,
) -> dict[str, Any]:
    """Build, serialize, and durably append one JSONL ledger entry.

    Success means the row reached ``fsync`` and, when creating the ledger, its
    parent directory did too. ``kwargs`` are forwarded to
    :func:`build_full_ledger_entry`.
    """
    entry = build_full_ledger_entry(**kwargs)
    _append_ledger_json(Path(ledger_path), entry)
    return entry


# --- Slot key derivation ---


def _slugify_check(name: str) -> str:
    """Slugify a CI check/workflow name for use in a slot key.

    Lowercases, collapses non-alphanumerics to single dashes, trims dashes.
    Empty/whitespace-only names fall back to ``"unknown"``.
    All-punctuation inputs (non-blank but produce an empty slug) use a short
    hash so they never collide with a check literally named ``"unknown"``.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if slug:
        return slug
    if not name.strip():
        return "unknown"
    # Non-blank name but all-punctuation: use a hash to avoid collision with
    # a check literally named "unknown".
    return "x" + hashlib.sha1(name.encode()).hexdigest()[:6]


def derive_slot_key(
    repo: str, number: int | None, types: list[str], check: str | None = None
) -> str:
    """Derive a slot key from a work item.

    Matches the bash ``derive_slot_key()`` logic:
      - master_ci_failure types → ``{repo}#master-ci:{check-slug}`` when a
        check/workflow name is known, else ``{repo}#master-ci``
      - others → ``{repo}#{number}``

    The per-check slug is what keeps two *concurrent* master-CI failures on the
    same repo (e.g. ``test-e2e`` and ``Conformance Check``) from collapsing into
    one slot — a long-running failure on check A must never mask detection or
    dispatch of a new failure on check B.
    """
    if "master_ci_failure" in types:
        if check and check.strip():
            return f"{repo}#master-ci:{_slugify_check(check)}"
        return f"{repo}#master-ci"
    if number is not None:
        return f"{repo}#{number}"
    return f"{repo}#unknown"


# --- Lane classification ---


def classify_lane(types: list[str]) -> str:
    """Classify an item as ``"fast"`` or ``"slow"`` lane.

    Matches the bash ``partition_grouped_items_by_lane()`` logic.
    """
    if any(t in SLOW_LANE_TYPES for t in types):
        return "slow"
    return "fast"


def classify_item_work_type(types: list[str], repo: str | None = None) -> str:
    """Map SlotItem.types to a PM bandit work type string.

    Priority order is significant: ci-fix and greptile-fix take precedence over
    pr-review since a PR with a CI failure should route to the CI-fix arm, not
    the generic PR-review arm.

    ``repo`` (optional) is the ``owner/repo`` string for the item. When provided
    and the repo is in the automated-review allowlist, ``pr_update`` items route
    to ``automated-pr-review`` instead of ``pr-review``. The allowlist is
    populated from the ``AUTOMATED_PR_REVIEW_REPOS`` environment variable.

    Returns one of the PM_WORK_TYPES strings defined in pm_bandit.
    """
    types_set = set(types)
    # Review-only safety dominates every co-grouped repair/automated-review arm.
    if "contributor_unreviewed" in types_set:
        return "pr-review"
    if "strategy" in types_set:
        return "strategy-reply"
    if types_set & {"ci_failure", "master_ci_failure"}:
        return "ci-fix"
    if types_set & {
        "reviewer_needs_fix",
        "reviewer_needs_improvement",
    }:
        return "greptile-fix"
    if "greptile_convergence_adjudication" in types_set:
        # Adjudication is a deep review-and-classify task — distinct arm from
        # the first-pass greptile-fix, so the bandit tracks its own outcomes
        # and the slow lane (with the capable model) handles it.
        return "greptile-convergence"
    if "merge_conflict" in types_set:
        return "merge-conflict"
    if types_set & {"pr_update", "pr_never_checked", "contributor_ci_failure"}:
        # pr_never_checked never routes to automated-pr-review: approving a held
        # workflow run requires a human click, which an automated review pass cannot do.
        if (
            "pr_update" in types_set
            and not {"pr_never_checked", "contributor_ci_failure"} & types_set
            and repo
            and repo in _automated_pr_review_allowlist()
        ):
            return "automated-pr-review"
        return "pr-review"
    # Producers emit "assigned_issue" (activity-gate, check_assigned_issues);
    # bare "assigned" is kept for older callers.
    if types_set & {"assigned_issue", "assigned"}:
        return "assigned-issue"
    return "notification-triage"


def _bandit_observation_count(
    bandit: Any, work_type: str, models: list[str] | None = None
) -> int:
    """Count recorded outcomes for work_type, optionally filtered to specific models.

    When *models* is provided, only counts observations for those model names.
    When None, counts across all models (legacy — prefer passing available models
    to avoid threshold crossings driven by retired model arms).
    """
    total = 0
    try:
        summary = bandit.summary().get(work_type, {})
        for model_name, model_data in summary.items():
            if models is not None and model_name not in models:
                continue
            total += int(model_data.get("selections", 0))
    except (AttributeError, TypeError):
        pass
    return total


def _resolve_model_with_bandit(
    item_types: list[str],
    lane: str,
    model: str | None,
    fast_model: str | None,
    bandit: Any | None,
    detail: str = "",
    repo: str | None = None,
) -> str | None:
    """Resolve the dispatch model for an item.

    Direct Erik @mention items (``is_direct_mention(detail) == True``) always
    get the base *model* — never the cheap *fast_model* — regardless of lane or
    bandit state.  This mirrors the bash ``select_slot_model()`` precedence rule
    and prevents the NOOP failure from ErikBjare/bob#907.

    For all other items: when a bandit is provided and has ≥
    MIN_BANDIT_OBSERVATIONS for the inferred work type, use Thompson sampling
    to select the model.  Otherwise fall back to the static
    ``resolve_lane_model()`` split.
    """
    # Direct @mention override: never downgrade to the cheap fast-lane model.
    if is_direct_mention(detail):
        return model

    if bandit is None:
        return resolve_lane_model(lane, model, fast_model)
    work_type = classify_item_work_type(item_types, repo=repo)
    available = [m for m in [model, fast_model] if m]
    if not available:
        available = ["sonnet"]
    obs = _bandit_observation_count(bandit, work_type, models=available)
    if obs < MIN_BANDIT_OBSERVATIONS:
        return resolve_lane_model(lane, model, fast_model)
    return cast(str, bandit.resolve_model(work_type, available))


def partition_items(items: list[SlotItem]) -> tuple[list[SlotItem], list[SlotItem]]:
    """Partition items into (fast_items, slow_items)."""
    fast: list[SlotItem] = []
    slow: list[SlotItem] = []
    for item in items:
        if classify_lane(item.types) == "fast":
            fast.append(item)
        else:
            slow.append(item)
    return fast, slow


def resolve_lane_model(
    lane: str,
    base_model: str | None,
    fast_model: str | None = None,
) -> str | None:
    """Resolve the model to use for a dispatch *lane*.

    Per-lane model routing (ErikBjare/bob#860): the fast lane (notifications,
    assigned-issue triage — everything not in ``SLOW_LANE_TYPES``) is the
    low-intelligence-needed partition, so it can run on a cheaper model while
    the slow lane (PR reviews, CI diagnostics, Greptile, merge conflicts) keeps
    the capable model.

    Opt-in and default-off: with ``fast_model`` unset (``None``), every lane
    gets ``base_model`` — identical to the prior single-model behavior. The
    bash runtime mirrors this via the ``BOB_PM_FAST_LANE_MODEL`` env var.
    """
    if lane == "fast" and fast_model:
        return fast_model
    return base_model


# --- DispatchLedger ---


class DispatchLedger:
    """Append-only JSONL telemetry for dispatch events.

    Mirrors the bash ``append_dispatch_ledger()`` function.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, entry: LedgerEntry) -> None:
        """Serialize and durably append a single ledger entry."""
        _append_ledger_json(self.path, entry.to_dict())

    def read(self) -> list[LedgerEntry]:
        """Read all entries from the ledger file."""
        if not self.path.exists():
            return []
        entries: list[LedgerEntry] = []
        with open(self.path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    entries.append(LedgerEntry(**data))
                except (json.JSONDecodeError, TypeError):
                    continue
        return entries

    def clear(self) -> None:
        """Clear the ledger (for testing)."""
        if self.path.exists():
            self.path.unlink()


# --- LaneDispatcher ---


@dataclass
class LaneDispatcher:
    """Orchestrates lane-aware slot dispatch for project monitoring items.

    Partitions items into fast/slow lanes, then iterates through each lane
    launching transient systemd units while respecting the global slot cap
    and fast-lane burst allowance.

    This is the Python-equivalent of the bash ``dispatch_items()`` function.
    The bash path is still the primary runtime; this class provides the
    testable design spec and foundation for future Python-native dispatch.

    Attributes:
        slot_manager: SlotManager for capacity checks
        dispatch_callback: Callable for launching units (injectable for tests).
            Receives (slot_unit, slot_key, lane, item, backend, model, script_path).
            Must return a bool (True = launched).
    """

    slot_manager: SlotManager = field(default_factory=lambda: SlotManager())
    dispatch_callback: Callable | None = None
    slot_timeout_sec: int = 2400
    memory_max: str = "8G"
    cpu_quota: str = "80%"
    #: Directory for per-slot log files. When set, slot stdout+stderr are
    #: redirected here via ``StandardOutput=append:<dir>/<unit>.log`` instead
    #: of streaming into the journal. Sequential file appends are orders of
    #: magnitude cheaper than journald's mmap random-write pattern on DRAM-less
    #: SSDs. Set to None to keep the journal-only behaviour (default).
    slot_log_dir: Path | None = None

    def dispatch(
        self,
        items: list[SlotItem],
        backend: str = "claude-code",
        model: str | None = None,
        script_path: str | None = None,
        fast_model: str | None = None,
        bandit: Any = None,
    ) -> tuple[int, int, int]:
        """Dispatch items via transient systemd units.

        Iterates through fast lane first, then slow lane. For each item:
        - derives a slot key and unit name
        - skips if the slot is already busy
        - checks slot availability (cap + burst)
        - resolves the per-lane model (see ``resolve_lane_model``)
        - launches via ``dispatch_callback`` or default systemd-run

        ``fast_model`` (falling back to the ``BOB_PM_FAST_LANE_MODEL`` env var)
        opts the fast lane onto a cheaper model; unset preserves the single
        ``model`` for every lane (ErikBjare/bob#860).

        ``bandit``, when provided, overrides the static lane-based split with
        Thompson-sampling routing per work type once ≥ MIN_BANDIT_OBSERVATIONS
        outcomes have been recorded. Falls back to ``resolve_lane_model()``
        below the threshold. Pass a :class:`~gptme_runloops.pm_bandit.PmModelBandit`
        instance.

        Returns:
            (launched_count, deferred_count, skipped_excluded_count) — the third
            element counts items dropped because their repo matched an exclusion
            pattern (mirrors ``DispatchResult.skipped_excluded`` from
            ``dispatch_grouped_items``).

        .. note:: API change (this PR)
            The return type was extended from ``tuple[int, int]`` to
            ``tuple[int, int, int]``.  ``LaneDispatcher`` is an internal class
            within the ``gptme-runloops`` package; all callers were audited and
            are inside the package (test suite only — no external service,
            script, or package calls this method directly).  If you add an
            external caller, unpack the third element or ignore it with ``_``.
        """
        if fast_model is None:
            fast_model = os.environ.get("BOB_PM_FAST_LANE_MODEL") or None
        _exclude_patterns = _get_excluded_repo_patterns()
        total_before_exclude = len(items)
        items = [
            item
            for item in items
            if not _repo_is_excluded(item.repo, _exclude_patterns)
        ]
        skipped_excluded = total_before_exclude - len(items)
        fast_items, slow_items = partition_items(items)

        launched = 0
        deferred = 0
        running = self.slot_manager.running_slots
        running_fast = self.slot_manager.running_lane_slots("fast")
        cap = self.slot_manager.slot_cap
        burst = self.slot_manager.fast_burst_allowance

        def _slot_available(lane: str) -> bool:
            """Check local slot availability (using updated counters)."""
            if running < cap:
                return True
            if lane == "fast" and running_fast < burst:
                return True
            return False

        for lane, lane_items in [("fast", fast_items), ("slow", slow_items)]:
            for item in lane_items:
                slot_key = derive_slot_key(
                    item.repo, item.number, item.types, item.title
                )
                prefix = self.slot_manager.unit_prefix
                unit_name = _derive_unit_name(slot_key, lane, prefix)
                legacy_name = _derive_legacy_unit_name(slot_key, prefix)

                # Dedupe: skip if slot is already busy for this key
                if self.slot_manager._is_busy(unit_name) or self.slot_manager._is_busy(
                    legacy_name
                ):
                    deferred += 1
                    continue

                # Check slot availability (using local counters for incremental accuracy)
                if not _slot_available(lane):
                    deferred += 1
                    continue

                # Launch — bandit-driven model selection when observations ≥ threshold
                work_type = classify_item_work_type(item.types, repo=item.repo)
                success = self._launch_unit(
                    unit_name=unit_name,
                    legacy_name=legacy_name,
                    slot_key=slot_key,
                    lane=lane,
                    item=item,
                    backend=backend,
                    model=_resolve_model_with_bandit(
                        item.types,
                        lane,
                        model,
                        fast_model,
                        bandit,
                        item.detail,
                        repo=item.repo,
                    ),
                    script_path=script_path,
                    work_type=work_type,
                )

                if success:
                    launched += 1
                    running += 1
                    if lane == "fast":
                        running_fast += 1
                else:
                    deferred += 1

        return launched, deferred, skipped_excluded

    def _launch_unit(
        self,
        unit_name: str,
        legacy_name: str,
        slot_key: str,
        lane: str,
        item: SlotItem,
        backend: str,
        model: str | None = None,
        script_path: str | None = None,
        work_type: str | None = None,
    ) -> bool:
        """Launch a transient systemd unit for a single dispatch slot.

        If ``dispatch_callback`` is set, delegates to it. Otherwise,
        builds and executes a ``systemd-run --user`` command.
        """
        if self.dispatch_callback is not None:
            return bool(
                self.dispatch_callback(
                    slot_unit=unit_name,
                    slot_key=slot_key,
                    lane=lane,
                    item=item,
                    backend=backend,
                    model=model,
                    script_path=script_path,
                    work_type=work_type,
                )
            )

        # Default: systemd-run
        if not script_path:
            logger.error("No script_path provided for slot dispatch")
            return False

        import subprocess
        import tempfile

        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", suffix=".jsonl", prefix="pm-slot-", delete=False
        ) as tmp:
            slot_file = Path(tmp.name)
            tmp.write(
                json.dumps(
                    {
                        "repo": item.repo,
                        "number": item.number,
                        "types": item.types,
                        "title": item.title,
                        "detail": item.detail,
                        "notification_states": item.notification_states,
                    }
                )
                + "\n"
            )

        cmd = [
            "systemd-run",
            "--user",
            "--collect",
            "--no-block",
            f"--unit={unit_name}",
            f"--description=Project monitoring slot {slot_key}",
            f"--property=TimeoutSec={self.slot_timeout_sec}",
            f"--property=MemoryMax={self.memory_max}",
            f"--property=CPUQuota={self.cpu_quota}",
            "--setenv=PM_DETACHED=1",
            "--setenv=PM_GROUPED_WORK=1",
            f"--setenv=PM_LANE={lane}",
            f"--setenv=PM_SLOT_KEY={slot_key}",
            f"--setenv=PM_DISPATCH_ID={unit_name}",
            f"--setenv=PM_WORK_FILE={slot_file}",
            # Dual-write the neutral AGENT_* spelling alongside the legacy
            # BOB_* alias so both current and legacy readers resolve the
            # backend/model assigned here. (systemd-run transient units do not
            # inherit the caller's environment, so this is compatibility and
            # explicitness, not leak protection.)
            f"--setenv=AGENT_BACKEND={backend}",
            f"--setenv=BOB_BACKEND={backend}",
        ]
        # Write the model unconditionally (empty string when unresolved) so the
        # slot's environment always carries an explicit canonical value for both
        # spellings, rather than leaving readers to fall back to ambient config.
        # (Transient units inherit nothing, so this is not leak protection.)
        # run-item's presence-based precedence reads the empty neutral value as
        # canonical "no model".
        cmd.append(f"--setenv=AGENT_SELECTED_MODEL={model or ''}")
        cmd.append(f"--setenv=BOB_SELECTED_MODEL={model or ''}")
        if work_type:
            cmd.append(f"--setenv=PM_WORK_TYPE={work_type}")
        # Transient units inherit nothing. Forward the Stage 1 shadow flag so
        # run-item actually records observations (gptme-contrib#1506 was
        # stripped as dead code because this was never set here).
        neutral_shadow = os.environ.get("AGENT_PM_BANDIT_SHADOW")
        shadow = (
            neutral_shadow
            if neutral_shadow is not None
            else os.environ.get("BOB_PM_BANDIT_SHADOW", "0")
        )
        cmd.append(f"--setenv=AGENT_PM_BANDIT_SHADOW={shadow}")
        cmd.append(f"--setenv=BOB_PM_BANDIT_SHADOW={shadow}")

        # Route stdout+stderr to per-slot log files when slot_log_dir is set.
        # Sequential file appends are much cheaper than journald's mmap
        # random-write pattern on DRAM-less SSDs (~18 GB/day → target <3 GB).
        if self.slot_log_dir is not None:
            self.slot_log_dir.mkdir(parents=True, exist_ok=True)
            log_file = self.slot_log_dir / f"{unit_name}.log"
            cmd.extend(
                [
                    f"--property=StandardOutput=append:{log_file}",
                    f"--property=StandardError=append:{log_file}",
                ]
            )
        cmd.extend(["--", "bash", script_path])

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                return True

            # Check for stale-unit error and retry once
            if "already loaded or has a fragment file" in (result.stderr or ""):
                logger.info(
                    "Stale unit %s blocking launch — resetting and retrying", unit_name
                )
                self._reset_stale_unit(unit_name)
                self._reset_stale_unit(legacy_name)
                result2 = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=10
                )
                return result2.returncode == 0

            return False
        except (subprocess.TimeoutExpired, OSError):
            logger.exception("Failed to launch unit %s", unit_name)
            return False

    @staticmethod
    def _reset_stale_unit(unit_name: str) -> bool:
        """Stop and reset-failed a stale transient unit."""
        import subprocess

        try:
            subprocess.run(
                ["systemctl", "--user", "stop", unit_name],
                capture_output=True,
                timeout=5,
            )
            subprocess.run(
                ["systemctl", "--user", "reset-failed", unit_name],
                capture_output=True,
                timeout=5,
            )
            return True
        except (subprocess.TimeoutExpired, OSError):
            logger.warning("Failed to reset stale unit %s", unit_name)
            return False


def _derive_unit_name(
    slot_key: str, lane: str, prefix: str = DEFAULT_UNIT_PREFIX
) -> str:
    """Convert slot key to safe systemd unit name."""
    safe = slot_key.translate(str.maketrans("/#:", "---"))
    return f"{prefix}-{lane}-slot-{safe}"


def _derive_legacy_unit_name(slot_key: str, prefix: str = DEFAULT_UNIT_PREFIX) -> str:
    """Generate the legacy (pre-lane) unit name for backward compat."""
    safe = slot_key.translate(str.maketrans("/#:", "---"))
    return f"{prefix}-slot-{safe}"


# --- SlotManager ---


@dataclass(eq=False)
class SlotManager:
    """Manages concurrent slot capacity and fast-lane burst allowances.

    In production this wraps ``systemctl`` calls; in tests it uses a
    provided ``count_running`` callback.
    """

    def __init__(
        self,
        slot_cap: int = DEFAULT_SLOT_CAP,
        fast_burst_allowance: int = DEFAULT_FAST_BURST_ALLOWANCE,
        count_running: Callable | None = None,
        count_running_lane: Callable | None = None,
        is_busy: Callable | None = None,
        unit_prefix: str | None = None,
    ) -> None:
        self.slot_cap = slot_cap
        self.fast_burst_allowance = fast_burst_allowance
        # Single source of truth for unit naming: LaneDispatcher names units
        # with this prefix and the default probes count units with it.
        self.unit_prefix = _resolve_unit_prefix(unit_prefix)

        # Injected callbacks for testability. Default to systemctl probes.
        self._count_running = count_running or (
            lambda: _default_count_running(self.unit_prefix)
        )
        self._count_running_lane = count_running_lane or (
            lambda lane: _default_count_running_lane(lane, self.unit_prefix)
        )
        self._is_busy = is_busy or _default_slot_is_busy

    @property
    def running_slots(self) -> int:
        """Number of currently active slot units."""
        return self._count_running()

    def running_lane_slots(self, lane: str) -> int:
        """Number of currently active slot units for a specific lane."""
        return self._count_running_lane(lane)

    def should_allow_fast_burst(self) -> bool:
        """Check if a fast-lane item can borrow a burst slot above the cap.

        Matches bash ``should_allow_fast_burst()`` logic.
        """
        running = self.running_slots
        if running < self.slot_cap:
            return True
        running_fast = self.running_lane_slots("fast")
        return running_fast < self.fast_burst_allowance

    def slot_is_available(self, lane: str) -> bool:
        """Check if a slot is available for a lane item.

        Returns True if:
          - Running slots are below cap, OR
          - It's a fast-lane item and burst is allowed.
        """
        running = self.running_slots
        if running < self.slot_cap:
            return True
        if lane == "fast":
            return self.should_allow_fast_burst()
        return False


def _default_count_running(prefix: str = DEFAULT_UNIT_PREFIX) -> int:
    """Count running slot units via systemctl."""
    import subprocess

    result = subprocess.run(
        [
            "systemctl",
            "--user",
            "list-units",
            f"{prefix}-*-slot-*",
            "--all",
            "--no-legend",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    count = 0
    for line in result.stdout.splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit and _default_slot_is_busy(unit):
            count += 1
    return count


def _default_count_running_lane(lane: str, prefix: str = DEFAULT_UNIT_PREFIX) -> int:
    """Count running slot units for a specific lane."""
    import subprocess

    result = subprocess.run(
        [
            "systemctl",
            "--user",
            "list-units",
            f"{prefix}-{lane}-slot-*",
            "--all",
            "--no-legend",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    count = 0
    for line in result.stdout.splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit and _default_slot_is_busy(unit):
            count += 1
    return count


def _default_slot_is_busy(unit: str) -> bool:
    """Check if a systemd unit is in a busy state."""
    import subprocess

    result = subprocess.run(
        ["systemctl", "--user", "show", unit, "--property=ActiveState", "--value"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    state = result.stdout.strip()
    return state in {"active", "activating", "reloading", "deactivating"}


# ---------------------------------------------------------------------------
# Orchestration: dispatch_grouped_items
# ---------------------------------------------------------------------------


@dataclass
class DispatchResult:
    """Summary of one dispatch_grouped_items() cycle."""

    launched: int = 0
    skipped_active: int = 0
    skipped_cap: int = 0
    skipped_cooldown: int = 0
    skipped_excluded: int = 0
    failed: int = 0
    fallback_items: list[SlotItem] = field(default_factory=list)


# --- Human-review dispatch priority (§7b human > bot) ---
#
# Erik's CHANGES_REQUESTED review on gptme/gptme#3178 (2026-07-11) was emitted
# by the gate every cycle but skipped_cap twice while all slots drained a
# 3-day bot-priority backlog. The §7b "human > bot" invariant was only
# enforced in suppression logic (cooldown bypass), not in dispatch ordering or
# capacity. These tokens are emitted by activity-gate.sh into the item
# ``detail`` field (they survive build_grouped_jsonl's ``join("; ")`` the same
# way the ``mention`` reason token does) and consumed here for lane ordering
# and by the bash dispatcher for the bounded cap-overflow rule.

# A human's latest review on the PR is CHANGES_REQUESTED — blocking merge.
HUMAN_PRIORITY_CHANGES_REQUESTED = "human_changes_requested"
# The most recent comment/review actor on the PR is a human (non-bot, non-self).
HUMAN_PRIORITY_ACTIVITY = "human_activity"
# GitHub notification reason token from activity-gate.sh. Direct @-mentions
# share human-activity rank so a mention flood cannot lose the slot cap to
# never-dispatched bot PR churn (MENTION-SLO; 2026-09-16).
HUMAN_PRIORITY_MENTION = "mention"

_HUMAN_PRIORITY_RANKS = {
    HUMAN_PRIORITY_CHANGES_REQUESTED: 0,
    HUMAN_PRIORITY_ACTIVITY: 1,
    HUMAN_PRIORITY_MENTION: 1,
}
DEFAULT_PRIORITY_RANK = 2

# Bounded overflow: at most this many slots above the global cap may be
# consumed by human-priority items (mirrored by the bash dispatcher's
# PM_HUMAN_OVERFLOW_ALLOWANCE, default 1).
HUMAN_PRIORITY_OVERFLOW_ALLOWANCE = 1


def item_priority_rank(detail: str | None) -> int:
    """Priority rank of an item from its ``detail`` tokens (lower = first).

    Tokens are ``"; "``-joined in the detail field (same convention as
    :func:`is_direct_mention`), so exact-token matching avoids false positives
    on free text. Returns the best (lowest) rank present:
    0 = human CHANGES_REQUESTED, 1 = human activity or direct @mention,
    2 = default (bot/none). ``source: direct_mention_handoff`` is treated as
    rank 1 even without a bare ``mention`` token.
    """
    rank = DEFAULT_PRIORITY_RANK
    for tok in (detail or "").split(";"):
        tok_rank = _HUMAN_PRIORITY_RANKS.get(tok.strip())
        if tok_rank is not None and tok_rank < rank:
            rank = tok_rank
    if rank > 1 and is_direct_mention(detail or ""):
        rank = 1
    return rank


def detail_is_human_priority(detail: str | None) -> bool:
    """True when the item's detail carries a human-priority token."""
    return item_priority_rank(detail) < DEFAULT_PRIORITY_RANK


def human_priority_allows_overflow(
    detail: str | None,
    running_slots: int,
    slot_cap: int,
    overflow_allowance: int = HUMAN_PRIORITY_OVERFLOW_ALLOWANCE,
) -> bool:
    """Cap-overflow rule: may a human-priority item dispatch above the cap?

    Chosen over slot *reservation* because reservation permanently cuts bot
    throughput to ``cap - 1`` even when no human item exists and requires
    classifying already-running units by priority. Overflow is strictly
    additive and self-bounding: ``running_slots`` counts every live slot
    (including a previously granted overflow slot), so at most
    *overflow_allowance* slots ever run above the cap.
    """
    if not detail_is_human_priority(detail):
        return False
    if overflow_allowance <= 0:
        return False
    return running_slots < slot_cap + overflow_allowance


# --- LRU lane ordering (slot-starvation fairness) ---

# Same convention as the bash runtime's per-slot dispatch cooldown markers
# (``record_slot_dispatch`` in project-monitoring-dispatch.sh writes
# ``<slot_safe>.ts`` files holding an epoch timestamp).
DISPATCH_COOLDOWN_DIR_ENV = "PM_DISPATCH_COOLDOWN_DIR"
DEFAULT_DISPATCH_COOLDOWN_DIR = "/tmp/bob-pm-dispatch-cooldown"

# Per-slot dispatch cooldown (ErikBjare/bob#788). Mirrors bash
# PM_DISPATCH_COOLDOWN_SECS (default 600, 0 = disabled).
DISPATCH_COOLDOWN_SECS_ENV = "PM_DISPATCH_COOLDOWN_SECS"
DEFAULT_DISPATCH_COOLDOWN_SECS = 600


def _resolve_cooldown_dir(cooldown_dir: Path | None) -> Path:
    return cooldown_dir or Path(
        os.environ.get(DISPATCH_COOLDOWN_DIR_ENV) or DEFAULT_DISPATCH_COOLDOWN_DIR
    )


def _slot_in_cooldown(slot_safe: str, cooldown_secs: int, cooldown_dir: Path) -> bool:
    """True when *slot_safe* was dispatched within *cooldown_secs* seconds.

    Mirrors bash ``slot_dispatch_in_cooldown()`` in
    ``project-monitoring-dispatch.sh``.  Returns False when cooldown_secs ≤ 0,
    when no marker exists, or when the marker is unreadable.
    """
    if cooldown_secs <= 0:
        return False
    marker = cooldown_dir / f"{slot_safe}.ts"
    try:
        last = int(marker.read_text().strip())
    except (OSError, ValueError):
        return False
    return (int(time.time()) - last) < cooldown_secs


def _write_slot_dispatch_marker(slot_safe: str, cooldown_dir: Path) -> bool:
    """Record that *slot_safe* was just dispatched (mirrors ``record_slot_dispatch``).

    Returns ``True`` on success, ``False`` on ``OSError`` (a warning is logged).
    Callers should skip dispatch when ``False`` is returned: dispatching without
    a marker would let the same slot re-dispatch on the next cycle, defeating the
    cooldown entirely.
    """
    try:
        cooldown_dir.mkdir(parents=True, exist_ok=True)
        (cooldown_dir / f"{slot_safe}.ts").write_text(str(int(time.time())))
        return True
    except OSError as e:
        logger.warning("Failed to write dispatch marker for %s: %s", slot_safe, e)
        return False


def _item_types(data: dict[str, Any]) -> list[str]:
    item_types = data.get("types") or []
    if not isinstance(item_types, list) or not item_types:
        t = data.get("type")
        item_types = [t] if isinstance(t, str) else []
    return item_types


def _item_slot_safe(data: dict[str, Any]) -> str:
    """Slot-key of a grouped-item dict, sanitized like the bash slot_safe."""
    key = derive_slot_key(
        str(data.get("repo") or ""),
        data.get("number"),
        _item_types(data),
        data.get("title"),
    )
    return _sanitize_unit_name(key)


def _last_dispatch_epoch(slot_safe: str, cooldown_dir: Path) -> int:
    """Epoch of the slot's last dispatch, 0 when never dispatched / unreadable."""
    try:
        return int((cooldown_dir / f"{slot_safe}.ts").read_text().strip())
    except (OSError, ValueError):
        return 0


def order_lane_lru(
    lane_items: list[dict[str, Any]], cooldown_dir: Path | None = None
) -> list[dict[str, Any]]:
    """Order a lane's items least-recently-dispatched first (starvation fairness).

    The dispatch loop consumes each lane file top-to-bottom under a global slot
    cap, so without ordering, whatever the gate pipeline emitted first wins the
    remaining cap every cycle and long-blocked items (e.g. sub-floor-Greptile
    PRs) starve indefinitely (observed 2026-07-09: ``skipped_cap`` 13-31/hour
    while the same early items re-dispatched).

    Ordering: human-priority items first (§7b human > bot — see
    :func:`item_priority_rank`; CHANGES_REQUESTED ahead of plain human
    activity), then within each priority class never-dispatched items first
    (no cooldown marker → epoch 0), then ascending by last-dispatch epoch.
    The sort is stable, so ties — including a fresh cooldown dir after
    reboot — preserve the original gate order, i.e. with no human-priority
    items this degrades gracefully to pure LRU / the previous behavior.
    Direct ``mention`` tokens share human-activity rank, so unanswered
    @-asks beat never-dispatched bot churn. Among never-dispatched mentions
    the stable sort keeps activity-gate's oldest-first order, which is what
    stops a mention flood from starving the oldest MENTION-SLO item.
    """
    if cooldown_dir is None:
        cooldown_dir = Path(
            os.environ.get(DISPATCH_COOLDOWN_DIR_ENV) or DEFAULT_DISPATCH_COOLDOWN_DIR
        )
    have_cooldown = cooldown_dir.is_dir()

    def _key(data: dict[str, Any]) -> tuple[int, int]:
        detail = data.get("detail")
        epoch = (
            _last_dispatch_epoch(_item_slot_safe(data), cooldown_dir)
            if have_cooldown
            else 0
        )
        return (item_priority_rank(detail if isinstance(detail, str) else None), epoch)

    return sorted(lane_items, key=_key)


def _partition_jsonl_io(
    fast_path: Path,
    slow_path: Path,
    items: list[SlotItem] | None = None,
) -> None:
    """Partition grouped items JSONL from stdin or *items* into fast/slow lane files.

    Reads JSONL from *stdin* when *items* is ``None`` (the primary bash-bridge path).
    Each JSONL line is parsed, lane-classified, ordered least-recently-dispatched
    first within its lane (see ``order_lane_lru``), and written to the
    corresponding file. Silently skips blank lines.
    Ensures both output files exist on return even when no items are written.
    """
    fast_path.parent.mkdir(parents=True, exist_ok=True)
    slow_path.parent.mkdir(parents=True, exist_ok=True)
    fast_path.touch()
    slow_path.touch()
    if items is None:
        # Read JSONL from stdin (bash bridge path)
        lanes: dict[str, list[dict[str, Any]]] = {"fast": [], "slow": []}
        _exclude_patterns = _get_excluded_repo_patterns()
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("skipping unparseable JSONL line: %.80s", raw)
                continue
            repo = str(data.get("repo") or "")
            if _repo_is_excluded(repo, _exclude_patterns):
                logger.debug("skipping excluded repo %s", repo)
                continue
            lanes[classify_lane(_item_types(data))].append(data)
        for lane, target_path in (("fast", fast_path), ("slow", slow_path)):
            with target_path.open("a", encoding="utf-8") as fh:
                for data in order_lane_lru(lanes[lane]):
                    fh.write(json.dumps(data, ensure_ascii=False) + "\n")
        return

    # Direct SlotItem path (Python-to-Python)
    _exclude_patterns = _get_excluded_repo_patterns()
    items = [
        item for item in items if not _repo_is_excluded(item.repo, _exclude_patterns)
    ]
    fast, slow = partition_items(items)
    for f_item in fast:
        with fast_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(f_item.__dict__, ensure_ascii=False) + "\n")
    for s_item in slow:
        with slow_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(s_item.__dict__, ensure_ascii=False) + "\n")


def _sanitize_unit_name(key: str) -> str:
    """Translate a slot key into a systemd-safe unit name fragment."""
    return key.translate(str.maketrans("/#:", "---")).replace(" ", "-")


def dispatch_grouped_items(
    items: list[SlotItem],
    unit_prefix: str | None = None,
    slot_cap: int = DEFAULT_SLOT_CAP,
    fast_burst_allowance: int = DEFAULT_FAST_BURST_ALLOWANCE,
    ledger: DispatchLedger | None = None,
    cooldown_secs: int | None = None,
    cooldown_dir: Path | None = None,
) -> DispatchResult:
    """Orchestrate slot dispatch for a list of grouped work items.

    This is the pure-Python equivalent of the bash ``dispatch_items()``
    function.  Instead of launching systemd transient units, it simulates
    the whole dispatch cycle in-process by checking a mock ``SlotManager``
    that reads from an in-memory registry.  Callers can use the result to
    decide which items should be dispatched externally, fall back to inline
    processing, or just log the plan.

    Parameters
    ----------
    items
        Grouped ``SlotItem`` instances to dispatch.
    unit_prefix
        Prefix for generated unit names. Defaults to ``PM_UNIT_PREFIX`` or
        ``DEFAULT_UNIT_PREFIX``.
    slot_cap
        Maximum concurrent dispatch slots.
    fast_burst_allowance
        Extra slots above *slot_cap* reserved for fast-lane items when no
        fast worker is active.
    ledger
        Optional ``DispatchLedger`` for telemetry recording.
    cooldown_secs
        Per-slot dispatch cooldown in seconds (mirrors bash
        ``PM_DISPATCH_COOLDOWN_SECS``, default 600, 0 = disabled).  When
        ``None``, reads ``PM_DISPATCH_COOLDOWN_SECS`` from the environment,
        falling back to ``DEFAULT_DISPATCH_COOLDOWN_SECS``.
    cooldown_dir
        Directory for cooldown timestamp markers.  Defaults to
        ``PM_DISPATCH_COOLDOWN_DIR`` env var or ``DEFAULT_DISPATCH_COOLDOWN_DIR``.

    Returns
    -------
    DispatchResult
        Summary of what was launched, skipped, or set aside as fallback.

    Notes
    -----
    Cooldown markers are written **optimistically** — before the caller performs
    the actual external launch (e.g. ``systemd-run``).  If the external launch
    fails after this function returns, the marker remains, suppressing re-dispatch
    for up to *cooldown_secs*.  This matches the bash reference
    (``project-monitoring-dispatch.sh``) where ``record_slot_dispatch`` is called
    immediately before ``systemd-run`` with no rollback on failure.
    """
    unit_prefix = _resolve_unit_prefix(unit_prefix)
    if cooldown_secs is None:
        _env_val = os.environ.get(DISPATCH_COOLDOWN_SECS_ENV, "")
        try:
            cooldown_secs = (
                int(_env_val) if _env_val else DEFAULT_DISPATCH_COOLDOWN_SECS
            )
        except ValueError:
            cooldown_secs = DEFAULT_DISPATCH_COOLDOWN_SECS
    _cooldown_dir = _resolve_cooldown_dir(cooldown_dir)

    # Filter excluded repos before partitioning.
    # Single pass so this works with any iterable, not just lists.
    _exclude_patterns = _get_excluded_repo_patterns()
    _excluded: list[SlotItem] = []
    _kept: list[SlotItem] = []
    for _item in items:
        if _repo_is_excluded(_item.repo, _exclude_patterns):
            _excluded.append(_item)
        else:
            _kept.append(_item)
    items = _kept

    # In-memory slot tracker for this dispatch cycle.
    _active: dict[str, str] = {}  # slot_key -> unit_name
    _active_lanes: dict[str, str] = {}  # slot_key -> lane

    def _is_busy(key: str) -> bool:
        return key in _active

    def _count_running() -> int:
        return len(_active)

    def _count_running_lane(lane: str) -> int:
        return sum(1 for active_lane in _active_lanes.values() if active_lane == lane)

    mgr = SlotManager(
        slot_cap=slot_cap,
        fast_burst_allowance=fast_burst_allowance,
        count_running=_count_running,
        count_running_lane=_count_running_lane,
        is_busy=_is_busy,
    )

    fast, slow = partition_items(items)
    result = DispatchResult(skipped_excluded=len(_excluded))

    for lane, lane_items in [("fast", fast), ("slow", slow)]:
        for item in lane_items:
            key = derive_slot_key(item.repo, item.number, item.types, item.title)
            slot_safe = _sanitize_unit_name(key)

            if _is_busy(key):
                result.skipped_active += 1
                if ledger:
                    ledger.append(
                        LedgerEntry.now(
                            phase="skipped_active",
                            lane=lane,
                            dispatch_id=key,
                            unit_name=f"{unit_prefix}-{slot_safe}",
                            item_refs=[key],
                            note=f"slot_already_active key={key}",
                        )
                    )
                continue

            # Cooldown backstop (ErikBjare/bob#788): skip re-dispatch within
            # the cooldown window even if the prior worker already finished.
            # Two bypasses mirror the bash dispatcher:
            #   (a) merge_conflict items — gate doesn't state-track conflicts,
            #       so they nag every run; a pr_update cooldown on the same slot
            #       must never suppress a freshly-detected conflict.
            #   (b) comment-driven items (pr_update/assigned_issue) whose detail
            #       carries a human-priority token — human follow-ups always get
            #       a session, same as merge_conflict (pm-cooldown task).
            if _slot_in_cooldown(slot_safe, cooldown_secs, _cooldown_dir):
                _has_conflict = "merge_conflict" in item.types
                _is_comment_driven = bool(
                    set(item.types) & {"pr_update", "assigned_issue"}
                )
                _bypass = _has_conflict or (
                    _is_comment_driven and detail_is_human_priority(item.detail)
                )
                if not _bypass:
                    result.skipped_cooldown += 1
                    if ledger:
                        ledger.append(
                            LedgerEntry.now(
                                phase="skipped_cooldown",
                                lane=lane,
                                dispatch_id=key,
                                unit_name=f"{unit_prefix}-{slot_safe}",
                                item_refs=[key],
                                note=f"dispatch_cooldown key={key}",
                            )
                        )
                    continue

            if not mgr.slot_is_available(lane):
                result.skipped_cap += 1
                result.fallback_items.append(item)
                if ledger:
                    ledger.append(
                        LedgerEntry.now(
                            phase="skipped_cap",
                            lane=lane,
                            dispatch_id=key,
                            unit_name=f"{unit_prefix}-{slot_safe}",
                            item_refs=[key],
                            running_units=_count_running(),
                            cap=slot_cap,
                            note=f"global_slot_cap_reached key={key}",
                        )
                    )
                continue

            # Slot available — write marker first; skip if write fails so the
            # next cycle's cooldown check still gates this slot correctly.
            if not _write_slot_dispatch_marker(slot_safe, _cooldown_dir):
                result.skipped_cooldown += 1
                if ledger:
                    ledger.append(
                        LedgerEntry.now(
                            phase="skipped_cooldown",
                            lane=lane,
                            dispatch_id=key,
                            unit_name=f"{unit_prefix}-{slot_safe}",
                            item_refs=[key],
                            note=f"marker_write_failed key={key}",
                        )
                    )
                continue
            _active[key] = f"{unit_prefix}-{slot_safe}"
            _active_lanes[key] = lane
            result.launched += 1
            if ledger:
                ledger.append(
                    LedgerEntry.now(
                        phase="launched",
                        lane=lane,
                        dispatch_id=key,
                        unit_name=_active[key],
                        item_refs=[key],
                        running_units=_count_running(),
                        cap=slot_cap,
                        note=f"transient_launch key={key}",
                    )
                )

    return result


def _append_ledger_main(argv: list[str]) -> int:
    """CLI handler for the ``append-ledger`` subcommand."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="pm_dispatch append-ledger",
        description="Append a dispatch telemetry entry to a JSONL ledger.",
    )
    parser.add_argument("--ledger-path", required=True)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--lane", default="mixed")
    parser.add_argument("--dispatch-id", default="")
    parser.add_argument("--unit", default="")
    parser.add_argument("--work-file", default="")
    parser.add_argument("--running-units", default="")
    parser.add_argument("--cap", default="")
    parser.add_argument("--note", default="")
    parser.add_argument("--successes", default="")
    parser.add_argument("--failures", default="")
    parser.add_argument("--duration-seconds", default="")
    parser.add_argument(
        "--exit-code",
        default="",
        help=(
            "Worker exit status. Empty means 'unknown' — the outcome is then "
            "derived from --failures alone, and never asserted as success "
            "when neither signal is present."
        ),
    )
    parser.add_argument(
        "--effect",
        default="",
        choices=["", EFFECT_OBSERVED, EFFECT_NONE, EFFECT_UNKNOWN],
        help=(
            "Observable external effect of the dispatch. 'none' downgrades a "
            "clean exit to outcome=no_effect — a worker that changed nothing "
            "on GitHub is not a success however it exited."
        ),
    )
    args = parser.parse_args(argv)

    append_full_ledger_entry(
        args.ledger_path,
        phase=args.phase,
        lane=args.lane,
        dispatch_id=args.dispatch_id or None,
        unit_name=args.unit or None,
        work_file=args.work_file or None,
        running_units=args.running_units,
        cap=args.cap,
        note=args.note or None,
        successes=args.successes,
        failures=args.failures,
        duration_seconds=args.duration_seconds,
        exit_code=args.exit_code,
        effect=args.effect or None,
    )
    return 0


def _record_bandit_outcome_main(argv: list[str]) -> int:
    """CLI handler for the ``record-bandit-outcome`` subcommand.

    Loads the PmModelBandit and records one dispatch outcome. Designed for
    bash post-session hooks to call after a slot session completes.

    Example::

        python3 -m gptme_runloops.pm_dispatch record-bandit-outcome \\
            --work-type ci-fix --model haiku --outcome productive
    """
    import argparse

    from gptme_runloops.pm_bandit import PmModelBandit

    parser = argparse.ArgumentParser(
        prog="pm_dispatch record-bandit-outcome",
        description="Record a PM dispatch outcome into the bandit state.",
    )
    parser.add_argument(
        "--work-type",
        required=True,
        help="PM work type (e.g. ci-fix, greptile-fix, pr-review)",
    )
    parser.add_argument(
        "--model", required=True, help="Model that handled the dispatch (e.g. haiku)"
    )
    parser.add_argument(
        "--outcome",
        required=True,
        help="Session outcome: 'productive', 'failed', or a float 0-1",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="Override bandit state directory (default: state/pm-dispatch)",
    )
    args = parser.parse_args(argv)

    from gptme_runloops.pm_bandit import PM_WORK_TYPES

    if args.work_type not in PM_WORK_TYPES:
        parser.error(
            f"--work-type {args.work_type!r} is not a known PM work type; "
            f"valid values: {sorted(PM_WORK_TYPES)}"
        )

    _VALID_OUTCOMES = {"productive", "failed"}
    outcome_val: str | float
    try:
        outcome_val = float(args.outcome)
    except ValueError:
        if args.outcome not in _VALID_OUTCOMES:
            parser.error(
                f"--outcome must be 'productive', 'failed', or a float 0-1; "
                f"got {args.outcome!r}"
            )
        outcome_val = args.outcome

    bandit = PmModelBandit(state_dir=args.state_dir)
    bandit.record_outcome(args.work_type, args.model, outcome_val)
    logger.info(
        "Recorded outcome: work_type=%s model=%s outcome=%s",
        args.work_type,
        args.model,
        args.outcome,
    )
    return 0


def _records_aggregate_main(argv: list[str]) -> int:
    """CLI handler for the ``records-aggregate`` subcommand.

    Reads all ``*.json`` files from a directory, parses each, and emits a
    single JSON array on stdout. Files with invalid JSON or encoding errors are
    skipped silently; OS-level errors propagate.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="pm_dispatch records-aggregate",
        description="Aggregate per-item monitoring records into a single JSON array.",
    )
    parser.add_argument(
        "--records-dir",
        required=True,
        help="Directory containing per-item JSON record files",
    )
    args = parser.parse_args(argv)

    records: list[Any] = []
    records_dir = Path(args.records_dir)
    if records_dir.is_dir():
        for path in sorted(records_dir.glob("*.json")):
            try:
                records.append(json.loads(path.read_text()))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
    print(json.dumps(records, ensure_ascii=False))
    return 0


def main() -> None:
    """CLI entry point.

    Subcommands:

      partition <fast_out> <slow_out>      (legacy default — also no subcmd)
        Read grouped JSONL items from stdin, write fast/slow lane files.

      append-ledger --ledger-path P --phase X ...
        Append a dispatch telemetry entry to a JSONL ledger.

      records-aggregate --records-dir DIR
        Aggregate per-item JSON records into a single JSON array on stdout.

      record-bandit-outcome --work-type W --model M --outcome O
        Record a dispatch outcome into the PmModelBandit state.
    """
    import sys as _sys

    argv = _sys.argv[1:]

    # Subcommand dispatch
    if argv and argv[0] == "append-ledger":
        _sys.exit(_append_ledger_main(argv[1:]))
    if argv and argv[0] == "records-aggregate":
        _sys.exit(_records_aggregate_main(argv[1:]))
    if argv and argv[0] == "record-bandit-outcome":
        _sys.exit(_record_bandit_outcome_main(argv[1:]))
    if argv and argv[0] == "partition":
        argv = argv[1:]

    if len(argv) < 2:
        print(
            "Usage:\n"
            "  python3 -m gptme_runloops.pm_dispatch [partition] <fast_out> <slow_out>\n"
            "  python3 -m gptme_runloops.pm_dispatch append-ledger --ledger-path P --phase X [...]\n"
            "  python3 -m gptme_runloops.pm_dispatch records-aggregate --records-dir DIR",
            file=_sys.stderr,
        )
        _sys.exit(1)

    fast_path = Path(argv[0])
    slow_path = Path(argv[1])
    _partition_jsonl_io(fast_path, slow_path)
    fast_count = (
        len(fast_path.read_text().splitlines()) if fast_path.stat().st_size else 0
    )
    slow_count = (
        len(slow_path.read_text().splitlines()) if slow_path.stat().st_size else 0
    )
    print(
        f"Dispatched: {fast_count} fast + {slow_count} slow = {fast_count + slow_count} total",
        file=_sys.stderr,
    )


if __name__ == "__main__":
    main()
