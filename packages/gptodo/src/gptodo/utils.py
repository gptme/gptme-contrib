"""Utility functions and classes for the tasks package.

This module contains:
- Data classes: DirectoryConfig, SubtaskCount, TaskInfo, StateChecker
- Constants: CONFIGS, PRIORITY_RANK, STATE_STYLES, STATE_EMOJIS
- Task loading and validation utilities
- Cache management helpers
- GitHub API helpers
"""

from __future__ import annotations

import errno
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import warnings

try:
    import fcntl as _fcntl

    _HAVE_FLOCK = True
except ImportError:
    _HAVE_FLOCK = False

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
)

from .load_cache import (
    CacheMap,
    cache_path_for,
    content_identity,
    fresh_hit,
    make_entry,
    read_cache,
    tz_identity,
    write_cache,
)

if TYPE_CHECKING:
    from gptodo.frontmatter_compat import Post as fmPost
from gptodo.fences import unfenced_lines
from gptodo.gate import checkable_waiting_for, parse_gate, validate_gate, validate_value

logger = logging.getLogger(__name__)

# Lazy import compatibility wrapper to avoid broken frontmatter package conflicts
_frontmatter = None


def _get_frontmatter():
    """Lazy import frontmatter compatibility wrapper."""
    global _frontmatter
    if _frontmatter is None:
        from gptodo.frontmatter_compat import frontmatter

        _frontmatter = frontmatter
    return _frontmatter


# =============================================================================
# Constants
# =============================================================================


@dataclass
class DirectoryConfig:
    """Configuration for a directory type."""

    type_name: str
    states: list[str]
    special_files: list[str]
    emoji: str  # Emoji for visual distinction

    def is_special(self, path: Path) -> bool:
        """Whether ``path`` documents or supports the directory and is no entry in it.

        ``readme.md`` counts like ``README.md``, unless its frontmatter has a
        ``state``: ``gptodo add README`` writes a real task to that very name.
        """
        if path.name in self.special_files:
            return True
        if path.name.casefold() not in {special.casefold() for special in self.special_files}:
            return False
        try:
            with path.open(encoding="utf-8", errors="replace") as file:
                if file.readline().rstrip() != "---":
                    return True
                for line in file:
                    if line.rstrip() == "---":
                        break
                    if line.startswith("state:"):
                        return False
                return True
        except OSError:
            return False  # let the loader report it


# Deprecated state aliases - these map to their canonical state
# Used by normalize_state() to provide backward compatibility
#
# Note: `someday` and `draft` are intentionally NOT in this list. Both are
# canonical states excluded from `gptodo next` / `gptodo ready` selection.
# `someday` is GTD someday/maybe (deferred indefinitely). `draft` is an
# in-progress plan that has been filed but not released to the fleet.
# `paused` is NOT a hold — it normalizes to `backlog` and is claimable.
DEPRECATED_STATE_ALIASES: dict[str, str] = {
    "new": "backlog",  # new → backlog (untriaged work)
    "paused": "backlog",  # paused → backlog. NOT a guard — selectors will pick it up.
}


def normalize_state(state: str, warn: bool = True) -> str:
    """Normalize deprecated state aliases to their canonical form.

    Args:
        state: The state string to normalize
        warn: If True, emit deprecation warning for deprecated states

    Returns:
        The canonical state (or original if already canonical/unknown)

    Examples:
        >>> normalize_state("new")
        'backlog'
        >>> normalize_state("active")
        'active'
    """
    if state in DEPRECATED_STATE_ALIASES:
        canonical = DEPRECATED_STATE_ALIASES[state]
        if warn:
            warnings.warn(
                f"State '{state}' is deprecated, use '{canonical}' instead. "
                f"Deprecated states will be removed in a future version.",
                DeprecationWarning,
                stacklevel=2,
            )
        return canonical
    return state


def get_canonical_states() -> list[str]:
    """Get list of canonical (non-deprecated) task states."""
    return [
        "backlog",
        "todo",
        "active",
        "ready_for_review",
        "waiting",
        "draft",
        "someday",
        "done",
        "cancelled",
        "expired",
    ]


# =============================================================================
# Frontmatter Schema (Gordon 2026-07-01 upstream fix)
# =============================================================================
#
# KNOWN_FRONTMATTER_FIELDS lists every metadata key we intentionally support in
# task frontmatter. Anything outside this set (and not in DEPRECATED_FRONTMATTER_FIELDS)
# is almost certainly a hallucination from an autonomous loop or an operator
# session that mis-remembered the schema. `gptodo lint` and `gptodo check --lint`
# warn on unknown fields to catch drift at write time.
#
# When adding a new field: append it here AND document it in the corresponding
# CLI command docstring (usually `gptodo edit`) AND cover it with a test.
# Silent field additions defeat the point of the schema.

KNOWN_FRONTMATTER_FIELDS: set[str] = {
    # Core identity + workflow
    "state",
    "priority",
    "task_type",
    "assigned_to",
    "created",
    "tags",
    # Scheduling / recurring / deferral
    "recur",
    "wait",
    # Typed wait gate (gptodo.gate): kind/actor/ref/question/default/deadline
    "gate",
    # Importance, separate from staleness (gptodo.gate.validate_value):
    # ``value: {kind: revenue|risk|legal|public|unblocks|internal, note: ...}``
    "value",
    # Auto-expire (Gordon 2026-07-01): stamped by `gptodo expire` when a
    # long-quiet task auto-transitions to `expired`. `expired_from` records
    # the state we came from so revival (expired → original state) is a
    # cheap `gptodo edit --set state <expired_from>`; `expired_at` is the
    # date the transition fired.
    "expired_from",
    "expired_at",
    # GTD / dependency
    "next_action",
    "waiting_for",
    "waiting_since",
    # Cumulative waiting history (TASKS.md schema). `waiting_since` is reset on
    # every re-park, so it cannot answer "how long has this really been stuck?".
    # `first_waiting_since` is stamped on the first waiting entry and never
    # overwritten; `waiting_spell_count` counts distinct waiting entries and is
    # the re-park signal read by task_metadata_hygiene_audit check 16. Both are
    # written by `gptodo edit --set state waiting` alongside `waiting_since`.
    "first_waiting_since",
    "waiting_spell_count",
    "depends",  # first-class dependency field (requires is an accepted alias)
    "requires",
    "blocks",  # deprecated (inverse semantics), still accepted
    "related",
    "discovered-from",
    "parent",
    "project",  # Grouping/filtering in `gptodo browse --project`.
    # Progress + outputs
    "progress",
    "completed",
    "output_types",
    "success_criterion",
    # Evidence that success_criterion was measured (what, where, value, date).
    # Required by `gptodo edit --set state done` when a criterion is set.
    "verified",
    # Structured blockers (see TASKS.md "Blocked means waiting"):
    # `wait_kind` classifies WHY a task is waiting (machine|human|external|
    # hypothesis) so sweepers can auto-release only the mechanically-checkable
    # ones; `probe` carries the shell command that decides whether a
    # machine-class blocker has cleared.
    "wait_kind",
    "probe",
    # External tracking
    "tracking",
    "tracking_issue",
    "upstream_coordination_id",
    # Provenance / grouping for autonomous loops: `follow_on_from` names the
    # task that spawned this one (narrower than `parent`, which implies a
    # subtask tree), `coordination_family` groups tasks that must not run
    # concurrently because they touch the same subsystem.
    "follow_on_from",
    "coordination_family",
    # Work-pool routing (see frontier-pool-routing design)
    "pool",
    # Multi-agent coordination
    "parallelizable",
    "isolation",
    "worktree_path",
    "assigned_at",
    "lock_timeout_hours",
    "spawned_from",
    "spawned_tasks",
    "coordination_mode",
    "session_id",
    # Optional frontmatter identity fields (accepted, not required)
    "name",
    "description",
    "title",
    "type",
}

# Fields that gptodo used to accept OR that operators/loops repeatedly try to
# add and MUST NOT be introduced without an explicit design change. When we
# see one, emit a WARN pointing at the correct alternative.
#
# `modified` is the canonical anti-design-goal example: high-churn field that
# would have to be wired into every edit path. File mtime and
# `git log -1 --format=%ai <file>` already answer "when was this touched?"
# for free.
DEPRECATED_FRONTMATTER_FIELDS: dict[str, str] = {
    "modified": (
        "Anti-design-goal: high-churn field that must be wired into every edit. "
        "Use `os.path.getmtime(path)` or `git log -1 --format=%ai <file>` instead."
    ),
    "last_modified": (
        "Not part of the schema. Use file mtime or "
        "`git log -1 --format=%ai <file>` for last-touched time."
    ),
    "updated_at": (
        "Not part of the schema. Use file mtime or "
        "`git log -1 --format=%ai <file>` for last-touched time."
    ),
    "updated": (
        "Not part of the schema. Use file mtime or "
        "`git log -1 --format=%ai <file>` for last-touched time."
    ),
    "last_completed": (
        "Not a gptodo field. Recurring tasks track next-fire via `wait:` on "
        "auto-reset; there is no last_completed stamp."
    ),
    "owner": (
        "Not a task schema field — use `assigned_to` instead. "
        "`owner` is a common hallucination for the real assignment field."
    ),
    "discovered_from": (
        "Underscore variant of the real field. Use `discovered-from` (hyphen) — "
        "the underscore spelling is never read by any gptodo code path."
    ),
}


# =============================================================================
# Workspace schema extension
# =============================================================================
#
# Agent workspaces grow fields gptodo cannot reasonably own upstream (Bob's
# `erik_gate_class` names a specific human). Without an extension point those
# fields lint as "unknown" forever, which trains everyone to ignore the warning
# — and a warning nobody reads catches no drift.
#
# Two sources, both additive on top of KNOWN_FRONTMATTER_FIELDS:
#   1. GPTODO_EXTRA_FRONTMATTER_FIELDS — comma/whitespace separated (works in
#      any workspace, including non-Python ones)
#   2. <repo_root>/pyproject.toml → [tool.gptodo] extra_frontmatter_fields

EXTRA_FRONTMATTER_FIELDS_ENV = "GPTODO_EXTRA_FRONTMATTER_FIELDS"

# tomllib is 3.11+; gptodo supports 3.10. `tomli` is its API-identical backport
# and is already present in most environments transitively — use it when it is,
# rather than making 3.10 silently lose a documented config source. Neither
# available => the env var still works.
# Assigned rather than aliased with `as _toml`: rebinding the same name across
# both import arms reads as a redefinition to mypy under one repo's config and
# as a redundant ignore under the other's.
_toml: Any = None
try:
    import tomllib

    _toml = tomllib
except ImportError:  # pragma: no cover - Python 3.10
    try:
        import tomli

        _toml = tomli
    except ImportError:
        pass

HAVE_TOML_PARSER = _toml is not None


def _parse_extra_fields_env(raw: str | None) -> set[str]:
    if not raw:
        return set()
    return {part for part in re.split(r"[,\s]+", raw.strip()) if part}


def _pyproject_extra_fields(repo_root: Path) -> frozenset[str]:
    """Read [tool.gptodo] extra_frontmatter_fields from the workspace pyproject.

    Degrades silently: a missing file, no available TOML parser, malformed
    TOML, or a non-list value all yield an empty set. Schema linting is a soft
    check — it must never be the reason a command fails.
    """
    if _toml is None:  # pragma: no cover - only without tomllib/tomli
        return frozenset()
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return frozenset()
    try:
        with open(pyproject, "rb") as f:
            data = _toml.load(f)
    except (OSError, ValueError):
        return frozenset()
    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        return frozenset()
    gptodo = tool.get("gptodo", {})
    if not isinstance(gptodo, dict):
        return frozenset()
    raw = gptodo.get("extra_frontmatter_fields")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(item for item in raw if isinstance(item, str) and item)


def resolve_known_frontmatter_fields(repo_root: Path | None = None) -> set[str]:
    """KNOWN_FRONTMATTER_FIELDS plus any workspace-registered extra fields."""
    fields = set(KNOWN_FRONTMATTER_FIELDS)
    fields |= _parse_extra_fields_env(os.environ.get(EXTRA_FRONTMATTER_FIELDS_ENV))
    if repo_root is not None:
        fields |= _pyproject_extra_fields(repo_root)
    return fields


def lint_frontmatter_fields(
    metadata: Dict[str, Any],
    known_fields: Optional[Set[str]] = None,
    task_exists: Optional[Callable[[str], bool]] = None,
) -> List[Tuple[str, str, str]]:
    """Return (severity, field, message) tuples for schema violations.

    Args:
        metadata: task frontmatter to check.
        known_fields: accepted field names. Defaults to KNOWN_FRONTMATTER_FIELDS;
            pass ``resolve_known_frontmatter_fields(repo_root)`` to honor
            workspace-registered extras.
        task_exists: whether a task id has a file, so a bare ``waiting_for``
            string counts as a condition only when it names a real task (as
            ``gate sweep`` requires). Omitted, any id-shaped string counts.

    Severities:
        "warn-deprecated" — field is on the DEPRECATED_FRONTMATTER_FIELDS list
        "warn-unknown"    — field is not in the known-field set
        "warn-waiting"    — waiting task lacks an explicit condition
        "warn-unread"     — gate sweep does not consume this scheduling field

    This is a soft check: callers should surface these as warnings, not errors.
    Rejecting unknown fields at read time would break autonomous-loop task
    creation, which the schema needs to nudge toward — not wall off from —
    the correct form.
    """
    if known_fields is None:
        known_fields = KNOWN_FRONTMATTER_FIELDS
    findings: List[Tuple[str, str, str]] = []
    if metadata.get("state") == "waiting":
        # Only fields the sweep actually reads count as a condition. A
        # top-level ``ref``/``deadline`` is not consumed by ``gate sweep`` and
        # is itself an unknown field, so it must not silence this warning.
        # Prose ``waiting_for`` ("maintainer reply") is reported by the sweep
        # as uncheckable, so it does not count either; see
        # :func:`gptodo.gate.checkable_waiting_for`.
        conditions = ("gate", "probe", "wait", "depends", "requires")
        if not any(metadata.get(field) for field in conditions) and not (
            checkable_waiting_for(metadata.get("waiting_for"), task_exists)
        ):
            findings.append(
                (
                    "warn-waiting",
                    "waiting_for",
                    "Waiting task has no gate, probe or checkable wait condition "
                    "(prose waiting_for and top-level ref/deadline are not evaluated; "
                    "use gate.ref/gate.deadline, a decision gate, or probe).",
                )
            )
        if metadata.get("review_by"):
            findings.append(
                (
                    "warn-unread",
                    "review_by",
                    "gate sweep does not read review_by; use gate.deadline with on_timeout "
                    "or a workspace evaluator that explicitly consumes review_by.",
                )
            )
    for key in metadata.keys():
        if not isinstance(key, str):
            continue
        if key in DEPRECATED_FRONTMATTER_FIELDS:
            findings.append(
                (
                    "warn-deprecated",
                    key,
                    DEPRECATED_FRONTMATTER_FIELDS[key],
                )
            )
        elif key not in known_fields:
            findings.append(
                (
                    "warn-unknown",
                    key,
                    f"Field '{key}' is not in the known schema. If this is a real, "
                    "intentional field, add it to KNOWN_FRONTMATTER_FIELDS in "
                    "gptodo/utils.py — or, if it is workspace-specific, register it "
                    "under [tool.gptodo] extra_frontmatter_fields in your "
                    "pyproject.toml. Otherwise, remove it — the autonomous loop "
                    "tends to invent plausible-sounding fields under load.",
                )
            )
    return findings


CONFIGS = {
    "tasks": DirectoryConfig(
        type_name="tasks",
        # State model (Issue #240 design + ready_for_review from Issue #255):
        # - backlog: untriaged or generally available work, eligible for `next`/`ready`
        # - todo: triaged and ready to pick up
        # - active: being actively worked on
        # - ready_for_review: work done, awaiting review/verification (Issue #255)
        # - waiting: blocked on external response
        # - draft: in-progress plan, filed but not released; NOT eligible for `next`/`ready`
        # - someday: deferred indefinitely, NOT eligible for `next`/`ready` (GTD someday/maybe)
        # - done: completed
        # - cancelled: won't do
        # Also accepts deprecated aliases: new, paused (with warnings).
        # `paused` is NOT a hold — it normalizes to backlog and is claimable.
        states=get_canonical_states() + list(DEPRECATED_STATE_ALIASES),
        special_files=["README.md", "templates", "video-scripts"],
        emoji="📋",
    ),
    "tweets": DirectoryConfig(
        type_name="tweets",
        states=["new", "queued", "approved", "posted"],
        special_files=["README.md", "templates"],
        emoji="🐦",
    ),
    "email": DirectoryConfig(
        type_name="email",
        states=["inbox", "drafts", "sent", "archive"],
        special_files=["README.md", "templates", "config"],
        emoji="📧",
    ),
}

# Directories under a tasks tree that never hold real tasks. Shared by
# `load_tasks` (recursive glob) and the lazy archive resolver so both agree on
# which files can resolve a dependency.
EXCLUDED_TASK_DIRS = {"templates", "video-scripts", "agent-setup-interview"}

PRIORITY_RANK: dict[str | None, int] = {
    "urgent": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
    None: 0,  # Tasks without priority
}

# State-specific styling
STATE_STYLES = {
    # Tasks - canonical states
    "backlog": ("yellow", "backlog"),
    "todo": ("cyan", "todo"),
    "active": ("blue", "active"),
    "ready_for_review": ("bright_yellow", "review"),  # Issue #255
    "waiting": ("magenta", "waiting"),
    "draft": ("bright_magenta", "draft"),  # in-progress plan; excluded from next/ready
    "someday": ("dim", "someday"),  # canonical: GTD someday/maybe (excluded from next/ready)
    "done": ("green", "done"),
    "cancelled": ("red", "cancelled"),
    "expired": ("dim red", "expired"),  # auto-reaped stale task
    # Virtual states (computed, not stored in frontmatter)
    "blocked": ("red", "blocked"),
    # Deprecated task states (still accepted, mapped to canonical)
    "new": ("yellow", "new"),  # deprecated → backlog
    "paused": ("cyan", "paused"),  # deprecated → backlog
    # Tweets
    "queued": ("yellow", "queued"),
    "approved": ("blue", "approved"),
    "posted": ("green", "posted"),
    # Email
    "inbox": ("yellow", "inbox"),
    "drafts": ("blue", "draft"),
    "sent": ("green", "sent"),
    "archive": ("cyan", "archived"),
    # Special categories
    "issues": ("red", "!"),
    "untracked": ("dim", "?"),
}

# State emojis for consistent use
STATE_EMOJIS = {
    # Canonical task states
    "backlog": "📥",
    "todo": "📋",
    "active": "🏃",
    "ready_for_review": "👀",  # Issue #255: review state
    "waiting": "⏳",
    "draft": "📝",  # in-progress plan; excluded from next/ready
    "someday": "💭",  # canonical: GTD someday/maybe
    "done": "✅",
    "cancelled": "❌",
    "expired": "🕰️",  # auto-reaped stale task (Gordon 2026-07-01)
    # Deprecated task states (still accepted)
    "new": "🆕",  # deprecated → backlog
    "paused": "⚪",  # deprecated → backlog
    "issues": "⚠️",
    "untracked": "❓",
    # priorities
    "high": "🔴",
    "medium": "🟡",
    "low": "🟢",
}


# =============================================================================
# Data Classes
# =============================================================================


class SubtaskCount(NamedTuple):
    """Count of completed, total, and intentionally-skipped subtasks.

    ``total`` deliberately includes ``skipped`` so a completion ratio can never
    be inflated to 100% by marking the remaining work skipped. See
    :func:`count_subtasks` for the three skipped forms and the denominator rule.
    """

    completed: int
    total: int
    skipped: int = 0

    @property
    def pending(self) -> int:
        """Items that are neither done nor deliberately skipped."""
        return self.total - self.completed - self.skipped

    def __str__(self) -> str:
        """Return string representation like (4/16) or (4/16, 2 skipped)."""
        if self.total == 0:
            return ""
        if self.skipped:
            return f"({self.completed}/{self.total}, {self.skipped} skipped)"
        return f"({self.completed}/{self.total})"


@dataclass
class TaskInfo:
    """Information about a task with metadata and validation.

    This class represents a task file with its metadata, content analysis,
    and validation status. It provides a unified interface for accessing
    task information across the codebase.

    Attributes:
        path: Path to the task file
        name: Filename without .md extension
        state: Current state from frontmatter (backlog, todo, active, waiting, done, cancelled)
        created: Creation timestamp
        modified: Last modification timestamp
        priority: Task priority (high, medium, low)
        tags: List of tags
        depends: List of task dependencies (first-class; requires is an accepted alias)
        requires: List of required task IDs or URLs (canonical for depends)
        related: List of related task IDs or URLs
        parent: Parent task ID or URL (for subtasks)
        discovered_from: List of task IDs this was discovered from
        subtasks: Count of completed and total subtasks
        issues: List of validation issues
        metadata: Raw frontmatter metadata
    """

    path: Path
    name: str
    state: str | None
    created: datetime
    modified: datetime
    priority: str | None
    tags: List[str]
    depends: List[str]  # First-class dependency field; requires is an accepted alias
    requires: List[str]  # Required dependencies (task IDs or URLs)
    related: List[str]  # Related items (informational)
    parent: str | None  # Parent task ID
    discovered_from: List[str]  # Tasks this was discovered from
    subtasks: SubtaskCount
    issues: List[str]
    metadata: Dict
    # Scheduling fields
    wait: Optional[date | datetime] = (
        None  # Hide from queue until this date (inclusive: task appears on this date)
    )
    recur: Optional[str] = None  # Recurrence interval: 7d, 24h, weekly, monthly, or cron expression
    # Multi-agent coordination fields (Phase 2)
    parallelizable: bool = False  # Can run concurrently with other work
    isolation: str | None = None  # none, worktree, container
    worktree_path: str | None = None  # If using worktree isolation
    assigned_to: str | None = None  # Which agent instance owns this
    assigned_at: datetime | None = None  # When assignment started
    lock_timeout_hours: int | None = None  # Legacy metadata; no effect on leases
    spawned_from: str | None = None  # Parent task that spawned this
    spawned_tasks: List[str] = field(default_factory=list)  # Child tasks
    coordination_mode: str | None = None  # sequential, parallel, fan-out-fan-in
    success_criterion: str | None = None  # Verifiable "done" gate (Outcomes-style)
    pool: str | None = (
        None  # Work pool: "frontier" for frontier-tier-only; None/"general" for general
    )
    # Named task store this task was read from (GPTODO_TASKS_PATH overlay).
    # None in the single-store case, which keeps its output unchanged.
    store: str | None = None

    @property
    def id(self) -> str:
        """Get task ID (filename without .md)."""
        return self.name

    @property
    def created_ago(self) -> str:
        """Get human-readable time since creation."""
        return format_time_ago(self.created)

    @property
    def modified_ago(self) -> str:
        """Get human-readable time since last modification."""
        return format_time_ago(self.modified)

    @property
    def has_issues(self) -> bool:
        """Check if task has any validation issues."""
        return len(self.issues) > 0

    @property
    def priority_rank(self) -> int:
        """Get numeric priority rank for sorting.

        Returns:
            int: Priority rank (3=high, 2=medium, 1=low, 0=none)
        """
        # Handle None case explicitly to satisfy type checker
        if self.priority is None:
            return PRIORITY_RANK[None]
        return PRIORITY_RANK.get(self.priority, 0)

    def __str__(self) -> str:
        """Return a human-readable string representation."""
        status = []
        if self.state:
            status.append(self.state)
        if self.priority:
            status.append(self.priority)
        if self.subtasks.total > 0:
            status.append(f"{self.subtasks.completed}/{self.subtasks.total}")

        status_str = f" ({', '.join(status)})" if status else ""
        return f"{self.name}{status_str}"


# =============================================================================
# Basic Utility Functions
# =============================================================================


def task_has_waiting_blocker(task: "TaskInfo") -> bool:
    """Return True when a task is explicitly waiting on an external condition."""
    state = normalize_state(task.state or "", warn=False) if task.state else ""
    waiting_for = str(task.metadata.get("waiting_for") or "").strip()
    # A machine time-gate that has already expired is not a blocker — the wait has passed.
    # Guards: task.wait is not None (probe-only tasks with no date stay blocked)
    #         and no probe field (probe+expired-date tasks still need probe resolution)
    #         and no waiting_for field (any waiting_for is a human-readable blocker).
    # recur: + wait: with no waiting_for is the recurrence gate gptodo writes.
    recur_gate = bool(task.metadata.get("recur"))
    if (
        (task.metadata.get("wait_kind") == "machine" or recur_gate)
        and task.wait is not None
        and not task_is_waiting_for_date(task)
        and not task.metadata.get("probe")
        and not waiting_for
    ):
        return False
    if state == "waiting":
        return True
    return bool(waiting_for)


def task_wait_gate_passed(task: "TaskInfo") -> bool:
    """Return True when a task is still blocked although its ``wait:`` date has passed.

    ``task_has_waiting_blocker`` treats any human ``waiting_for`` and any
    ``state: waiting`` as a blocker regardless of ``wait:``; only machine
    recurrence gates self-release. A ``wait:`` set as a re-check date therefore
    never re-surfaces the task. This predicate finds those tasks so they can be
    listed for re-checking (``gptodo ready --overdue``). It does not release
    them: a human ``waiting_for`` may still be a real, unresolved event gate.
    """
    if task.wait is None:
        return False
    state = normalize_state(task.state or "", warn=False) if task.state else ""
    if state in ("done", "cancelled", "expired", "someday", "draft"):
        return False
    return task_has_waiting_blocker(task) and not task_is_waiting_for_date(task)


def task_gate_deadline_passed(task: "TaskInfo", now: datetime | None = None) -> bool:
    """Return True when a task is still blocked although its typed ``gate.deadline`` passed.

    Same contract as ``task_wait_gate_passed``, for tasks gated by a typed
    ``gate:`` block instead of (or as well as) ``wait:``. Listing only: the
    deadline's ``on_timeout`` action belongs to the wait sweep.
    """
    gate = parse_gate(task.metadata)
    if gate is None or gate.deadline is None:
        return False
    state = normalize_state(task.state or "", warn=False) if task.state else ""
    if state in ("done", "cancelled", "expired", "someday", "draft"):
        return False
    deadline = gate.deadline
    current = now or datetime.now(tz=deadline.tzinfo)
    if deadline.tzinfo is None:
        current = current.replace(tzinfo=None)
    return deadline <= current and task_has_waiting_blocker(task)


def task_pool(task: "TaskInfo") -> str:
    """Return effective pool for a task: 'frontier' or 'general'.

    Mirrors the frontier-detection logic in scripts/claim-cascade-task.py
    (_task_is_frontier) so CLI pool filtering is consistent with claim-gate
    enforcement. Recognizes:
    - pool: frontier  (explicit frontmatter field)
    - frontier- id prefix  (back-compat naming convention)
    - frontier tag          (back-compat tag)
    """
    # Explicit frontmatter field wins over all implicit signals.
    if task.pool is not None:
        return "frontier" if task.pool == "frontier" else "general"
    # Back-compat implicit signals (no explicit pool field in frontmatter).
    if (task.name or "").lower().startswith("frontier-"):
        return "frontier"
    if "frontier" in (task.tags or []):
        return "frontier"
    return "general"


def task_matches_pool_filter(
    task: "TaskInfo",
    pool: str | None = None,
    exclude_pool: str | None = None,
) -> bool:
    """Return True if the task passes --pool / --exclude-pool filters.

    Special pool value ``"all"`` disables all filtering (shows every pool).
    Default (pool=None, exclude_pool=None) passes everything; selection
    commands default to pool="general" to hide non-default pools.

    Args:
        task: Task to evaluate.
        pool: If given, only tasks in this pool pass. Use ``"all"`` to
              bypass all pool filtering.
        exclude_pool: If given, tasks in this pool are excluded.
    """
    if pool == "all":
        return True
    effective = task_pool(task)
    if pool is not None and effective != pool:
        return False
    if exclude_pool is not None and effective == exclude_pool:
        return False
    return True


def find_repo_root(start_path: Path) -> Path:
    """Find the workspace root by looking for workspace markers.

    Priority order:
    1. GPTODO_TASKS_DIR environment variable (explicit tasks directory)
       - If set, returns its parent as the "repo root"
    2. TASKS_REPO_ROOT environment variable (legacy, explicit repo root)
    3. Auto-detect by walking up from start_path looking for:
       a. gptme.toml (gptme workspace config - strongest signal)
       b. .git directory with tasks/ sibling (git repo with tasks)
       c. .git directory alone (any git repo - fallback)
    4. start_path itself (ultimate fallback)

    Args:
        start_path: Directory to start searching from

    Returns:
        Path to the workspace root directory
    """
    import os

    # Priority 1: GPTODO_TASKS_DIR - explicit tasks directory
    if tasks_dir := os.environ.get("GPTODO_TASKS_DIR"):
        tasks_path = Path(tasks_dir).resolve()
        # Return parent of tasks dir as the "repo root"
        # so that repo_root / "tasks" works correctly
        if tasks_path.is_dir():
            return tasks_path.parent
        # If it's a path like /foo/bar/tasks, return /foo/bar
        # even if the directory doesn't exist yet
        return tasks_path.parent

    # Priority 2: TASKS_REPO_ROOT - legacy explicit repo root
    if env_root := os.environ.get("TASKS_REPO_ROOT"):
        start_path = Path(env_root)

    current = start_path.resolve()

    # First pass: look for strongest workspace markers (gptme.toml, tasks/)
    search = current
    while search != search.parent:
        # gptme.toml is the strongest signal for a gptme workspace
        if (search / "gptme.toml").exists():
            return search
        # .git with tasks/ directory is a strong signal for a task workspace
        if (search / ".git").exists() and (search / "tasks").is_dir():
            return search
        search = search.parent

    # Second pass: fall back to any .git directory
    search = current
    while search != search.parent:
        if (search / ".git").exists():
            return search
        search = search.parent

    # Ultimate fallback: return the start path
    return start_path.resolve()


def format_time_ago(dt: datetime) -> str:
    """Format a datetime as a human-readable time ago string.

    Date-only sources (midnight, i.e. no HH:MM:SS — the resolution most task
    frontmatter offers, e.g. ``created: 2026-07-02``) carry no sub-day
    precision, so rendering "16h ago" is spuriously precise. For those, report
    at day resolution (today / yesterday / Nd ago) — the actual resolution the
    value provides. Timestamps that include a time component keep the finer
    just-now / Nm / Nh precision.
    """
    # Convert to naive datetime if timezone-aware
    if dt.tzinfo:
        dt = dt.astimezone().replace(tzinfo=None)
    now = datetime.now()

    # Date-only (midnight) → calendar-day resolution, not fake hour precision.
    if dt.time() == time(0, 0, 0, 0):
        days = (now.date() - dt.date()).days
        if days < 0:
            return "future"
        elif days == 0:
            return "today"
        elif days == 1:
            return "yesterday"
        elif days < 30:
            return f"{days}d ago"
        else:
            return dt.strftime("%Y-%m-%d")

    delta = now - dt

    if delta < timedelta(minutes=1):
        return "just now"
    elif delta < timedelta(hours=1):
        minutes = int(delta.total_seconds() / 60)
        return f"{minutes}m ago"
    elif delta < timedelta(days=1):
        hours = int(delta.total_seconds() / 3600)
        return f"{hours}h ago"
    elif delta < timedelta(days=30):
        days = delta.days
        return f"{days}d ago"
    else:
        return dt.strftime("%Y-%m-%d")


def parse_wait(value: Any) -> date | datetime | None:
    """Parse a wait: field value into a date or datetime.

    Accepts: date objects, datetime objects, YYYY-MM-DD strings, ISO datetime strings.
    - YYYY-MM-DD (date-only) → date
    - YYYY-MM-DDTHH:MM or YYYY-MM-DD HH:MM (with time) → datetime
    - datetime objects preserved as-is
    - date objects preserved as-is (date-only = available any time on/after this date)
    Returns None if value is missing or unparseable.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            # Try full ISO datetime first (has T or time component)
            if "T" in value or " " in value:
                cleaned = value.replace(" ", "T")
                return datetime.fromisoformat(cleaned)
            # Fall back to date-only
            return date.fromisoformat(value[:10])
        except (ValueError, TypeError):
            return None
    return None


def parse_wait_date(value: Any) -> date | None:
    """Legacy wrapper — parse a wait: field value into a date.

    For backward compatibility: strips time info, returns only the date.
    New code should use parse_wait() instead.
    """
    result = parse_wait(value)
    if isinstance(result, datetime):
        return result.date()
    return result


def parse_recur_interval(recur: str) -> timedelta | None:
    """Parse a recur: field value into a timedelta (or None for unsupported formats).

    Supported formats:
    - "Nd"  / "Nh" — N days / N hours
    - "weekly" — 7 days
    - "monthly" — 30 days (calendar-approximate)
    - cron expressions are accepted as a string but return None (not yet computed here)
    """
    if not recur:
        return None
    recur = recur.strip().lower()
    if recur == "weekly":
        return timedelta(days=7)
    if recur == "monthly":
        return timedelta(days=30)
    m = re.fullmatch(r"(\d+)d", recur)
    if m:
        return timedelta(days=int(m.group(1)))
    m = re.fullmatch(r"(\d+)h", recur)
    if m:
        return timedelta(hours=int(m.group(1)))
    return None  # cron or unrecognised — caller decides


def resets_on_done(recur: object) -> bool:
    """Whether marking a task with this ``recur`` done resets it to waiting.

    The one predicate for both the reset in ``mutate_task`` and the done gates
    that exempt a resetting task. A cron or malformed recur parses to None, so
    the task stays in done and is gated like any other.
    """
    return bool(recur) and parse_recur_interval(str(recur)) is not None


def is_cron_recur_expression(recur: str) -> bool:
    """Return True for cron-like recur: strings we accept but do not yet compute.

    We intentionally keep this permissive: any 5- or 6-field whitespace-separated
    spec counts as cron-like so validation matches the documented contract.
    """
    if not recur:
        return False
    parts = recur.strip().split()
    return len(parts) in (5, 6) and all(parts)


def is_valid_recur_value(recur: str) -> bool:
    """Return True when recur: is either directly supported or cron-like."""
    if not recur:
        return False
    return parse_recur_interval(recur) is not None or is_cron_recur_expression(recur)


def advance_wait(
    current_wait: date | datetime | None, recur: str, *, now: datetime | None = None
) -> date | datetime:
    """Compute the next wait: value after completing a recurring task.

    Behaviour depends on the wait type and recur interval:
    - Sub-day intervals (e.g. "12h", "6h"): always return a datetime with exact
      precision, regardless of current_wait type. date-only can't represent sub-day.
    - Day+ intervals with a datetime current_wait: return datetime, preserving precision.
    - Day+ intervals with a date or None current_wait: return date (simpler, no TZ issues).
    - Lapsed tasks (current_wait in the past) re-schedule from now, not the stale date.
    """
    interval = parse_recur_interval(recur)

    if isinstance(current_wait, datetime):
        # Match tz-awareness to avoid TypeError when current_wait is tz-aware
        if now is None:
            now = datetime.now(tz=current_wait.tzinfo)
        elif current_wait.tzinfo is None:
            # Naive wait datetimes use local wall-clock time throughout gptodo.
            # Convert an injected aware instant before dropping tzinfo so a UTC
            # clock does not shift sub-day recurrence gates on non-UTC hosts.
            now = now.astimezone().replace(tzinfo=None)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=current_wait.tzinfo)
        else:
            now = now.astimezone(current_wait.tzinfo)
        base = now if current_wait < now else current_wait
        return (now + timedelta(days=7)) if interval is None else (base + interval)

    # Date-only or None path
    if now is None:
        now = datetime.now()
        today = date.today()
    else:
        # Legacy date-only recurrence uses local naive datetime for sub-day
        # waits. Preserve that encoding while sharing the supplied instant.
        if now.tzinfo is not None:
            now = now.astimezone().replace(tzinfo=None)
        today = now.date()
    if interval is None:
        return today + timedelta(days=7)
    # Sub-day interval: date arithmetic silently drops hours; return datetime instead
    if interval.days == 0:
        return now + interval
    date_base = max(current_wait or today, today)
    return date_base + timedelta(days=interval.days)


def task_is_waiting_for_date(task: "TaskInfo") -> bool:
    """Return True when a task has a wait: value that hasn't arrived yet.

    Compares datetime waits against the current datetime (sub-day precision),
    date-only waits against today's date.
    """
    if task.wait is None:
        return False
    if isinstance(task.wait, datetime):
        return task.wait > datetime.now(tz=task.wait.tzinfo)
    return task.wait > date.today()


def has_new_activity(updated_at: str | None, waiting_since: str | date | None) -> bool:
    """Check if there's been new activity since waiting_since.

    Args:
        updated_at: ISO format timestamp from GitHub/Linear (e.g., "2026-01-12T10:30:00Z")
        waiting_since: Date when task started waiting (from task frontmatter)

    Returns:
        True if updated_at is after waiting_since, False otherwise.
        Returns False if either value is None.
    """
    if not updated_at or not waiting_since:
        return False

    try:
        # Parse updated_at (ISO format with timezone)
        if isinstance(updated_at, str):
            # Handle both "2026-01-12T10:30:00Z" and "2026-01-12" formats
            if "T" in updated_at:
                updated_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            else:
                updated_dt = datetime.fromisoformat(updated_at)
        else:
            return False

        # Parse waiting_since. YAML loads an unquoted ISO timestamp as a
        # datetime and a bare date as a date, so accept both objects as well as
        # strings.
        if isinstance(waiting_since, datetime):
            waiting_dt = waiting_since
        elif isinstance(waiting_since, date):
            # Convert date to datetime at start of day
            waiting_dt = datetime.combine(waiting_since, datetime.min.time())
        elif isinstance(waiting_since, str):
            if "T" in waiting_since:
                waiting_dt = datetime.fromisoformat(waiting_since.replace("Z", "+00:00"))
            else:
                waiting_dt = datetime.fromisoformat(waiting_since)
        else:
            return False

        # Make both timezone-naive for comparison if needed.
        # Use astimezone() to convert to local time BEFORE stripping tzinfo,
        # otherwise we'd compare UTC times against local midnight incorrectly.
        if updated_dt.tzinfo and not waiting_dt.tzinfo:
            updated_dt = updated_dt.astimezone().replace(tzinfo=None)
        elif waiting_dt.tzinfo and not updated_dt.tzinfo:
            waiting_dt = waiting_dt.astimezone().replace(tzinfo=None)

        return updated_dt > waiting_dt
    except (ValueError, TypeError):
        return False


def check_links(content: str, task_path: Path, repo_root: Path) -> List[str]:
    """Check markdown links in task content for broken file references.

    Validates relative file paths referenced in markdown links.
    Skips URLs (http/https), anchors (#), and mailto links.

    Args:
        content: Markdown content of the task
        task_path: Path to the task file (for resolving relative links)
        repo_root: Repository root path (for resolving repo-relative links)

    Returns:
        List of broken link descriptions
    """
    broken: List[str] = []
    # Match markdown links: [text](path) — but not images ![...](...)
    link_pattern = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)]+)\)")
    for match in link_pattern.finditer(content):
        text, target = match.group(1), match.group(2)
        # Skip URLs, anchors, and mailto
        if target.startswith(("http://", "https://", "#", "mailto:")):
            continue
        # Strip anchor fragments from file paths (e.g., path/to/file.md#section)
        file_target = target.split("#")[0]
        if not file_target:
            continue
        # Resolve relative to task file's parent directory
        resolved = (task_path.parent / file_target).resolve()
        if not resolved.exists():
            # Also try relative to repo root
            resolved_from_root = (repo_root / file_target).resolve()
            if not resolved_from_root.exists():
                broken.append(f"Broken link: [{text}]({target})")
    return broken


# ``-`` stays unanchored (historical behaviour); ``*``/``+`` bullets and ordered
# markers (``3.``/``3)``) must start their line, so prose such as
# "version 2. [x]" or "a + [ ] b" never counts.
_BULLET_OR_NUMBER = r"(?:[-*+]|\d+[.)])"
# A checkbox may sit in a nested item on the same line: ``2. - [ ] step``.
_ITEM_PREFIX = rf"(?:{_BULLET_OR_NUMBER}[ \t]+)*{_BULLET_OR_NUMBER}"
_ITEM_MARKER = r"(?:-|(?m:^)[ \t]*(?:>[ \t]*)?(?:[*+]|\d+[.)]))"


def count_subtasks(content: str, *, checklist_only: bool = False) -> SubtaskCount:
    """Count completed, total, and intentionally-skipped subtasks.

    Looks for markdown task list items in the format:
    - [ ] Incomplete task
    - [x] Completed task
    - ✅ Completed task
    - 🏃 In-progress task
    1. [ ] Ordered-list item (``3.`` or ``3)`` at line start)

    Three interchangeable forms mean "intentionally skipped, and here is why":
    - [-] Wire GitHub issue indexing (deferred: cache mutates under you)
    - [ ] ~~Wire GitHub issue indexing~~ (deferred: spec'd separately)
    - [x] ~~Wire GitHub issue indexing~~ (decided against: superseded)

    GFM does not render ``- [-]`` as a checkbox, which is why the strikethrough
    forms exist; all three are treated identically.

    ``- [SKIP]`` is treated as skipped (same denominator rule) even though it
    is not a recommended form. The docstring previously advertised it as "not
    counted", which is precisely the laundering semantics rejected below. It is
    recognised defensively so that old content using it is counted correctly,
    but the three interchangeable forms above are the documented interface.

    ``checklist_only=True`` restricts counting to list entries outside fenced
    code examples, ignoring checkbox-like text embedded in prose or item titles.

    THE DENOMINATOR RULE: skipped items stay in ``total``.
    ``total = completed + pending + skipped``. Simply ignoring the ``[-]``
    marker would drop the item from *both* numerator and denominator, so a task
    whose hard criteria were all marked skipped would report 100% complete and
    sail through :func:`gptodo.checker.check_subtask_completion`. That turns the
    marker into a laundering mechanism. Skipped is counted separately and never
    inflates a completion ratio.

    Sibling implementation: Bob's ``metaproductivity.tasks.count_checkboxes``
    parses the same three forms with the same denominator rule, but anchors at
    line start (``^- ``) where this one does not, so the two are intentionally
    not shared. Keep the skipped-form definitions in sync when either changes.

    Returns:
        SubtaskCount with completed, total, and skipped counts
    """
    if checklist_only:
        # Completion gates count actual list entries, excluding prose and fenced
        # examples. Normalize titles so embedded checkbox examples do not count.
        entries = []
        # split("\n") like resolve_subtask_lines: splitlines() also breaks on \u2028 etc.,
        # which would count a checkbox the --set-subtask selector cannot find.
        lines = content.split("\n")
        for index, _, _ in unfenced_lines(lines):
            line = re.sub(r"^\s*(?:>\s*)?", "", lines[index])
            item = re.match(rf"{_ITEM_PREFIX} (\[[ x-]\]|\[SKIP\]|✅|🏃)\s*(.*)", line)
            if item:
                marker, title = item.groups()
                title = "~~skipped~~" if re.match(r"~~.+?~~", title) else "item"
                entries.append(f"- {marker} {title}")
        content = "\n".join(entries)

    # Strip bare-skip and [SKIP] lines before scanning for completed/pending
    # markers so a title like "- [-] Use - [ ] thing (deferred: X)" does not
    # produce a spurious pending count from the "- [ ]" inside the title.
    content_without_skips = re.sub(
        rf"^\s*(?:>\s*)?{_BULLET_OR_NUMBER} \[(?:-|SKIP)\].*$",
        "",
        content,
        flags=re.MULTILINE,
    )
    completed = len(re.findall(rf"{_ITEM_MARKER} (\[x\]|✅)", content_without_skips))
    pending = len(re.findall(rf"{_ITEM_MARKER} (\[ \]|🏃)", content_without_skips))
    # Strikethrough-form skips are already counted above (they use [x] / [ ]),
    # so move them out of completed/pending rather than double-counting.
    struck_done = len(re.findall(rf"{_ITEM_MARKER} \[x\]\s*~~.+?~~", content_without_skips))
    struck_pending = len(re.findall(rf"{_ITEM_MARKER} \[ \]\s*~~.+?~~", content_without_skips))
    completed -= struck_done
    pending -= struck_pending
    skipped = (
        len(re.findall(rf"^\s*(?:>\s*)?{_BULLET_OR_NUMBER} \[-\]", content, re.MULTILINE))
        + len(re.findall(rf"^\s*(?:>\s*)?{_BULLET_OR_NUMBER} \[SKIP\]", content, re.MULTILINE))
        + struck_done
        + struck_pending
    )
    return SubtaskCount(completed, completed + pending + skipped, skipped)


# A skipped item drops work from this task, so it must say where that work
# went: a link to the task or issue that now owns it, or an explicit decision
# not to do it. Anything else silently disappears when the task closes.
_FOLLOW_UP_LINK = re.compile(
    r"(?:\b[\w-]+/[\w.-]+#\d+\b|tasks/[\w./-]+|https?://|\[\[[^\]]+\]\]"
    r"|(?<!!)\[[^\]]*\]\([^\s()]+\.md(?:#[^\s()]*)?\))"
)
_DECLINED = re.compile(r"\b(?:declined|decided against)\s*:\s*[^\s)\]}.,;:!?]", re.IGNORECASE)


def skipped_subtask_items(content: str) -> list[tuple[str, bool]]:
    """Return ``(title, accounted_for)`` for each intentionally-skipped item.

    Recognises the same skipped forms as :func:`count_subtasks` (``[-]``,
    ``[SKIP]`` and the two strikethrough forms), outside fenced code blocks.
    ``accounted_for`` is true when the item links the task or issue that owns
    the dropped work, or records ``declined: <reason>`` (``decided against:``
    is accepted as the same decision). A wrapped item's indented continuation
    lines count as part of it; a blank line, a dedent or a nested list item
    ends it.
    """
    items: list[tuple[str, bool]] = []
    # The skipped item being read: (first-line title, its text so far, indent).
    current: tuple[str, list[str], int] | None = None

    def finish() -> None:
        nonlocal current
        if current is not None:
            title, parts, _ = current
            text = "\n".join(parts)
            accounted = bool(_FOLLOW_UP_LINK.search(text) or _DECLINED.search(text))
            items.append((title, accounted))
            current = None

    # split("\n") like count_subtasks: splitlines() would find a skipped item after a
    # \u2028 that --set-subtask cannot select.
    lines = content.split("\n")
    previous = -1
    for index, _, _ in unfenced_lines(lines):
        if index != previous + 1:
            finish()  # a fenced block ends the item
        previous = index
        unquoted = re.sub(r"^\s*>", "", lines[index], count=1)
        indent = len(unquoted) - len(unquoted.lstrip())
        line = unquoted.strip()
        item = re.match(rf"{_ITEM_PREFIX} (\[[ x-]\]|\[SKIP\]|✅|🏃)\s*(.*)", line)
        list_start = re.match(r"(?:[-+*]|\d+[.)])(?:\s|$)", line)
        if current is not None and line and not list_start and indent > current[2]:
            current[1].append(line)
            continue
        finish()
        if not item:
            continue
        marker, title = item.groups()
        if marker in ("[-]", "[SKIP]") or (
            marker in ("[ ]", "[x]") and re.match(r"~~.+?~~", title)
        ):
            current = (title.strip(), [title], indent)
    finish()
    return items


# =============================================================================
# Task Validation and Loading
# =============================================================================


def validate_task_file(file: Path, post: fmPost, *, type_name: str = "tasks") -> List[str]:
    """Validate a task file's format and required fields.

    Args:
        file: Path to the task file
        post: Loaded frontmatter post

    Returns:
        List of validation issues
    """
    issues = []
    metadata = post.metadata

    # Check required fields
    required_fields: Dict[str, type | tuple[type, ...]] = {
        "state": str,
        # Accept date too: an unquoted YAML date-only value (e.g. `created:
        # 2026-05-27`) parses to a datetime.date, which is NOT a datetime
        # instance — datetime subclasses date, not the reverse.
        "created": (str, date, datetime),
    }

    for field_name, expected_type in required_fields.items():
        if field_name not in metadata:
            issues.append(f"Missing required field: {field_name}")
        elif isinstance(expected_type, tuple):
            if not isinstance(metadata[field_name], expected_type):
                type_names = " or ".join(t.__name__ for t in expected_type)
                issues.append(f"Field {field_name} must be {type_names}")
        elif not isinstance(metadata[field_name], expected_type):
            issues.append(f"Field {field_name} must be {expected_type.__name__}")

    # Validate state value
    if "state" in metadata:
        state = metadata["state"]
        # Normalize deprecated states before validation
        normalized_state = (
            normalize_state(state, warn=False)
            if isinstance(state, str) and type_name == "tasks"
            else state
        )
        # Task aliases normalize to canonical states; other directory types do not.
        canonical_states = (
            get_canonical_states() if type_name == "tasks" else CONFIGS[type_name].states
        )
        if normalized_state not in canonical_states:
            issues.append(f"Invalid state: {state}")

    # Validate created date format if string (accepts date-only or full datetime)
    if "created" in metadata and isinstance(metadata["created"], str):
        try:
            datetime.fromisoformat(metadata["created"])
        except ValueError:
            # Try parsing as date-only
            try:
                date.fromisoformat(metadata["created"])
            except ValueError:
                issues.append("Created date must be ISO format (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)")

    # Optional field validation
    if "priority" in metadata:
        priority = metadata["priority"]
        if priority not in ("high", "medium", "low", None):
            issues.append("Priority must be 'high', 'medium', or 'low'")

    if "tags" in metadata and not isinstance(metadata["tags"], list):
        issues.append("Tags must be a list")

    if "depends" in metadata and not isinstance(metadata["depends"], list):
        issues.append("Dependencies must be a list")

    # Legacy tweet validation shares core fields, not task execution metadata.
    if type_name != "tasks":
        return issues

    if "pool" in metadata:
        pool = metadata["pool"]
        if pool not in ("general", "frontier", None):
            issues.append("pool must be 'general', 'frontier', or null")

    if "requires" in metadata and not isinstance(metadata["requires"], list):
        issues.append("Requires must be a list")

    # Also check deprecated blocks field
    if "blocks" in metadata and not isinstance(metadata["blocks"], list):
        issues.append("Blocks must be a list")

    if "related" in metadata and not isinstance(metadata["related"], list):
        issues.append("Related must be a list")

    if "discovered-from" in metadata and not isinstance(metadata["discovered-from"], list):
        issues.append("Discovered-from must be a list")

    # Validate wait: field (must be a parseable date or datetime)
    if "wait" in metadata:
        wait_val = metadata["wait"]
        if parse_wait(wait_val) is None:
            issues.append("wait must be a date (YYYY-MM-DD) or datetime (YYYY-MM-DDTHH:MM)")

    # Validate the typed wait gate (closed kind enum, required decision fields)
    issues.extend(validate_gate(metadata))
    issues.extend(validate_value(metadata))

    # Validate recur: field (must be a parseable interval if set)
    if "recur" in metadata:
        recur_val = metadata.get("recur")
        if recur_val and not is_valid_recur_value(str(recur_val)):
            issues.append(
                "recur must be a valid interval (e.g. 7d, 24h, weekly, monthly) "
                f"or a cron expression, got: {recur_val!r}"
            )

    return issues


def load_task(file: Path) -> Tuple[fmPost, SubtaskCount]:
    """Load a single task file and count its subtasks."""
    frontmatter = _get_frontmatter()
    post = frontmatter.load(file)
    subtasks = count_subtasks(post.content, checklist_only=True)
    return post, subtasks


def _as_list(value: Any, dep_field: bool = False) -> list:
    """Coerce a list-typed frontmatter value so one malformed file can't crash every consumer.

    ``validate_task_file`` already reports non-list values; this keeps the task loadable.
    Empty-string and whitespace-only values are treated like None.

    When ``dep_field=True`` (depends/requires/blocks), any non-list scalar is also
    coerced to [] — a scalar like ``depends: 7`` would otherwise create a real
    phantom dependency named "7" that permanently blocks the task.
    """
    if isinstance(value, list):
        return value
    if value is None:
        return []
    if isinstance(value, str) and not value.strip():
        return []
    if dep_field:
        return []
    return [str(value)]


def _task_path_order(path: Path) -> Tuple[Tuple[int, str], ...]:
    """Sort key: files before subdirectories at each level, then by name."""
    *dirs, name = path.parts
    return (*((1, d) for d in dirs), (0, name))


def fill_subtask_counts(tasks: Iterable[TaskInfo]) -> None:
    """Count the checkboxes of tasks loaded with ``include_subtasks=False``.

    For commands that load every task and show a few of them.
    """
    for task in tasks:
        try:
            task.subtasks = load_task(task.path)[1]
        except Exception:
            pass  # moved, deleted or half written since the listing was read


def load_tasks(
    tasks_dir: Path,
    recursive: bool = False,
    single_file: Path | None = None,
    errors_out: list[Tuple[Path, str]] | None = None,
    *,
    include_subtasks: bool = True,
) -> List[TaskInfo]:
    """Load tasks from directory or single file with metadata.

    Args:
        tasks_dir: Directory containing task files
        recursive: Whether to search subdirectories
        single_file: Optional specific file to load
        errors_out: Optional list to append (file, error_message) tuples for files
            that failed to load. When None (default), errors are only logged via
            ``logging.error`` — preserving the legacy behaviour. Pass a list to
            surface dropped files to the caller (e.g. for ``gptodo check``).
        include_subtasks: Count body checkboxes (default True). Dependency-only
            consumers can disable this unused scan; metadata and load errors
            are still processed normally, with zero subtask counts returned.

    Returns:
        List of TaskInfo objects
    """
    frontmatter = _get_frontmatter()
    tasks = []

    # Directories to exclude
    excluded_dirs = EXCLUDED_TASK_DIRS

    # Handle single file case
    if single_file:
        if not single_file.exists():
            logging.error(f"File not found: {single_file}")
            return []
        # An explicit README.md is still not a task (`gptodo check tasks/README.md`)
        if CONFIGS["tasks"].is_special(single_file):
            return []
        files = [single_file]
    else:
        # Determine glob pattern based on recursive flag
        pattern = "**/*.md" if recursive else "*.md"
        files = [
            f
            for f in tasks_dir.glob(pattern)
            # README.md and friends document the directory; they are not tasks
            if not CONFIGS["tasks"].is_special(f)
            and (not recursive or not any(d in f.parts for d in excluded_dirs))
        ]

    use_cache = (
        single_file is None and hasattr(os, "getuid") and not os.environ.get("GPTODO_NO_CACHE")
    )
    cache_path = cache_path_for(tasks_dir, recursive) if use_cache else None
    cache_zone = tz_identity() if cache_path is not None else None
    if cache_zone is None:
        cache_path = None  # Nothing could be read or written: skip hashing the files too.
    use_cache = cache_path is not None
    cache_entries = read_cache(cache_path, cache_zone) if cache_path is not None else {}
    new_cache_entries: CacheMap = {}
    cache_dirty = False

    # Directory order changes when a file is rewritten on some filesystems.
    # Callers sort by date and number the rows, so ties need a fixed order.
    # A directory's own files come before its subdirectories (what `**` yields),
    # so a live task still beats an archived copy of the same stem.
    for file in sorted(files, key=_task_path_order):
        try:
            stats = file.stat()
            raw = file.read_bytes() if use_cache else None
            identity = content_identity(raw, stats) if raw is not None else None
            # The cache file is shared by all spellings of this directory.
            cache_key = str(file.relative_to(tasks_dir)) if use_cache else ""
            if identity is not None:
                hit = fresh_hit(
                    cache_entries.get(cache_key),
                    identity,
                    include_subtasks=include_subtasks,
                )
                if hit is not None:
                    cached_entry, c_task, c_has_subtasks, c_multi_dep = hit
                    if c_multi_dep:
                        warnings.warn(
                            f"Task '{file.stem}' has multiple dependency fields: {c_multi_dep}. "
                            f"Using 'requires' (canonical). Note: 'blocks' has different semantics and is ignored.",
                            DeprecationWarning,
                            stacklevel=2,
                        )
                    task_out = replace(
                        c_task,
                        path=file,
                        subtasks=(
                            SubtaskCount(0, 0, 0)
                            if not include_subtasks and c_has_subtasks
                            else c_task.subtasks
                        ),
                    )
                    tasks.append(task_out)
                    new_cache_entries[cache_key] = cached_entry
                    continue

            # Parse the exact bytes hashed above, never a second file read that
            # could pair newer content with the old identity. TextIOWrapper
            # preserves the UTF-8/universal-newline behavior of Path.read_text.
            if raw is not None:
                with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8") as source:
                    post = frontmatter.load(source)
            else:
                post = frontmatter.load(file)
            metadata = post.metadata
            # Keep timestamp fallbacks as observed after the read, as without
            # the cache. A concurrent edit will miss on the next content check.
            stats = file.stat()

            # Validate file format and required fields
            issues = validate_task_file(file, post)

            # Dependency-only consumers do not need body checkbox counts.
            # Count like the done gate: fenced examples are not subtasks.
            subtasks = (
                count_subtasks(post.content, checklist_only=True)
                if include_subtasks
                else SubtaskCount(0, 0, 0)
            )

            # Get state (default to backlog if missing)
            state = metadata.get("state")
            if not state:
                issues.append("No state in frontmatter")
                state = "backlog"  # Default state (canonical)
            else:
                # Normalize deprecated states (new/paused → backlog)
                # Note: warnings suppressed during load, validated separately
                state = normalize_state(state, warn=False)

            # Parse timestamps
            # Helper to parse datetime fields (accepts date-only or full datetime)
            def parse_datetime_field(value) -> datetime:
                """Parse datetime field that could be date-only or full datetime."""
                if isinstance(value, datetime):
                    return value
                value_str = str(value)
                try:
                    return datetime.fromisoformat(value_str)
                except ValueError:
                    # Try parsing as date-only
                    date_obj = date.fromisoformat(value_str)
                    return datetime.combine(date_obj, datetime.min.time())

            # Parse created and modified independently to avoid git fallback
            # when only one field is missing (common: modified is rarely in frontmatter)

            # Parse created timestamp
            try:
                created = parse_datetime_field(metadata.get("created", ""))
            except (ValueError, TypeError):
                created = datetime.fromtimestamp(stats.st_ctime)

            # Parse modified timestamp — use file mtime as fast fallback
            # (avoids expensive git log subprocess per task)
            if "modified" in metadata:
                try:
                    modified = parse_datetime_field(metadata["modified"])
                except (ValueError, TypeError):
                    modified = datetime.fromtimestamp(stats.st_mtime)
            else:
                modified = datetime.fromtimestamp(stats.st_mtime)

            # Convert to naive datetime if timezone-aware
            if created.tzinfo:
                created = created.astimezone().replace(tzinfo=None)
            if modified.tzinfo:
                modified = modified.astimezone().replace(tzinfo=None)

            # Create TaskInfo object
            # Get relationship fields (new typed dependencies)
            # depends and requires are both accepted dependency fields (merged); blocks is NOT merged (different semantics)
            depends_list = _as_list(metadata.get("depends"), dep_field=True)
            requires_list = _as_list(metadata.get("requires"), dep_field=True)

            # Warn if multiple fields are present (potential confusion)
            fields_present = []
            if requires_list:
                fields_present.append("requires")
            if _as_list(metadata.get("blocks"), dep_field=True):
                fields_present.append("blocks")
            if depends_list:
                fields_present.append("depends")
            if len(fields_present) > 1:
                warnings.warn(
                    f"Task '{file.stem}' has multiple dependency fields: {fields_present}. "
                    f"Using 'requires' (canonical). Note: 'blocks' has different semantics and is ignored.",
                    DeprecationWarning,
                    stacklevel=2,
                )

            # Merge depends into requires (both are accepted dependency fields with the same semantics)
            # blocks is NOT merged because it has inverse semantics (this task blocks X, not X blocks this)
            # Priority: requires > depends (blocks is separate)
            effective_requires = requires_list if requires_list else depends_list

            # Parse assigned_at timestamp if present
            assigned_at = None
            if metadata.get("assigned_at"):
                try:
                    assigned_at = parse_datetime_field(metadata.get("assigned_at"))
                    if assigned_at and assigned_at.tzinfo:
                        assigned_at = assigned_at.astimezone().replace(tzinfo=None)
                except (ValueError, TypeError):
                    pass  # Leave as None if parsing fails

            task = TaskInfo(
                path=file,
                name=file.stem,
                state=state,
                created=created,
                modified=modified,
                priority=metadata.get("priority"),
                tags=_as_list(metadata.get("tags")),
                depends=depends_list,  # First-class dependency field; requires is an accepted alias
                requires=effective_requires,  # Canonical required deps
                related=_as_list(metadata.get("related")),
                parent=metadata.get("parent"),
                discovered_from=_as_list(metadata.get("discovered-from")),
                subtasks=subtasks,
                issues=issues,
                metadata=metadata,
                # Scheduling fields
                wait=parse_wait(metadata.get("wait")),
                recur=metadata.get("recur"),
                # Multi-agent coordination fields (Phase 2)
                parallelizable=bool(metadata.get("parallelizable", False)),
                isolation=metadata.get("isolation"),
                worktree_path=metadata.get("worktree_path"),
                assigned_to=metadata.get("assigned_to"),
                assigned_at=assigned_at,
                lock_timeout_hours=metadata.get("lock_timeout_hours"),
                spawned_from=metadata.get("spawned_from"),
                spawned_tasks=metadata.get("spawned_tasks", []),
                coordination_mode=metadata.get("coordination_mode"),
                success_criterion=metadata.get("success_criterion"),
                pool=metadata.get("pool"),
            )
            tasks.append(task)
            if identity is not None:
                new_cache_entries[cache_key] = make_entry(
                    identity,
                    task,
                    include_subtasks,
                    fields_present if len(fields_present) > 1 else [],
                )
                cache_dirty = True

        except Exception as e:
            logging.error(f"Error reading {file}: {e}")
            if errors_out is not None:
                errors_out.append((file, str(e)))

    if cache_path is not None and (cache_dirty or len(new_cache_entries) != len(cache_entries)):
        write_cache(cache_path, new_cache_entries, cache_zone)

    return tasks


# =============================================================================
# Task Resolution and Ready Check
# =============================================================================


def _meta_str(val: Any) -> Optional[str]:
    """Serialize a metadata field to a JSON-safe string (None pass-through)."""
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return str(val.isoformat())
    return val if isinstance(val, str) else str(val)


TASKS_PATH_ENV = "GPTODO_TASKS_PATH"


def parse_tasks_path(value: str) -> List[Tuple[str, Path]]:
    """Parse ``name1=dir1:name2=dir2`` (``os.pathsep``-separated) into named stores.

    Raises ValueError on a malformed entry, a duplicate store name, or a
    directory listed twice (by resolved path or filesystem identity), or a
    directory that cannot be resolved. A duplicate directory would list every
    task twice and make each id ambiguous against itself.
    """
    import os

    stores: List[Tuple[str, Path]] = []
    seen: set[str] = set()
    seen_dirs: dict[Path | tuple[int, int], str] = {}
    for entry in value.split(os.pathsep):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, directory = entry.partition("=")
        name, directory = name.strip(), directory.strip()
        if not sep or not name or not directory:
            raise ValueError(f"{TASKS_PATH_ENV} entry {entry!r} must be NAME=DIR")
        if ":" in name:
            raise ValueError(f"{TASKS_PATH_ENV} store name {name!r} must not contain ':'")
        if name in seen:
            raise ValueError(f"{TASKS_PATH_ENV} store name {name!r} is listed twice")
        seen.add(name)
        path = Path(directory).expanduser()
        try:
            resolved = path.resolve()
            try:
                info = resolved.stat()
            except OSError as stat_err:
                # Python 3.13+ Path.resolve(strict=False) no longer raises
                # RuntimeError on symlink loops; stat() surfaces ELOOP instead.
                if stat_err.errno == errno.ELOOP:
                    raise
                info = None
        except (OSError, RuntimeError) as e:
            raise ValueError(
                f"{TASKS_PATH_ENV} store {name!r} directory {directory!r} cannot be resolved: {e}"
            ) from e
        # Unavailable stat identity (including missing directories) uses realpaths.
        key = (info.st_dev, info.st_ino) if info and info.st_ino else resolved
        if key in seen_dirs:
            raise ValueError(
                f"{TASKS_PATH_ENV} stores {seen_dirs[key]!r} and {name!r} "
                f"name the same directory {str(resolved)!r}"
            )
        seen_dirs[key] = name
        stores.append((name, path))
    return stores


def get_task_stores() -> List[Tuple[str, Path]] | None:
    """Named task stores from ``GPTODO_TASKS_PATH``, or None for the single-store case.

    ``GPTODO_TASKS_DIR`` (also set by ``--tasks-dir``) keeps meaning "just this
    one store" and takes precedence.
    """
    import os

    if os.environ.get("GPTODO_TASKS_DIR"):
        return None
    value = os.environ.get(TASKS_PATH_ENV, "")
    stores = parse_tasks_path(value)
    return stores or None


def load_store_tasks(stores: List[Tuple[str, Path]]) -> List[TaskInfo]:
    """Read every store and tag each task with the store it came from.

    Read-only overlay: tasks are not copied or moved between stores.
    """
    tasks: List[TaskInfo] = []
    for name, directory in stores:
        for task in load_tasks(directory):
            task.store = name
            tasks.append(task)
    return tasks


def task_store_key(task: TaskInfo) -> str:
    """Address a task as ``store:id`` when it came from a named store."""
    return f"{task.store}:{task.name}" if task.store else task.name


def task_to_dict(task: TaskInfo) -> Dict[str, Any]:
    """Serialize TaskInfo to a JSON-compatible dictionary.

    Returns dict with:
    - id: task filename without .md
    - state: current state
    - priority: task priority
    - created: ISO timestamp
    - modified: ISO timestamp
    - tags: list of tags
    - requires: list of required dependencies (canonical)
    - related: list of related items
    - parent: parent task ID
    - discovered_from: list of tasks this was discovered from
    - depends: list of dependencies (first-class; requires is an accepted alias)
    - subtasks: {completed: int, total: int, skipped: int}
    - task_type: project | action
    - next_action: immediate concrete next step
    - waiting_for: blocker description (set when state=waiting)
    - waiting_since: ISO timestamp when waiting started
    - first_waiting_since: ISO timestamp of first waiting entry (never reset)
    - waiting_spell_count: number of distinct waiting spells
    - wait_kind: machine | human | external | hypothesis
    - probe: machine-checkable shell command for blocker resolution
    - symptom_probe: replay gate (exits non-zero before fix, zero after)
    - proceed_after: proceed-unless-objection gate ISO timestamp
    - review_by: review gate ISO timestamp
    - recheck_after: skip sweep until this ISO timestamp
    - tracking_issue: active issue/PR URL
    - upstream_coordination_id: machine claim key for upstream coordination
    - erik_gate_class: credential | spend | access | public | physical | irreversible
    - workaround_surface: what to do while waiting
    - store: owning store name (only present when GPTODO_TASKS_PATH is in use)
    """
    md = task.metadata
    result: Dict[str, Any] = {
        "id": task.id,
        "name": task.name,
        "state": task.state,
        "priority": task.priority,
        "created": task.created.isoformat() if task.created else None,
        "modified": task.modified.isoformat() if task.modified else None,
        "tags": task.tags,
        "requires": task.requires,  # Canonical required deps
        "related": task.related,
        "parent": task.parent,
        "discovered_from": task.discovered_from,
        "depends": task.depends,  # First-class dependency field; requires is an accepted alias
        "subtasks": {
            "completed": task.subtasks.completed,
            "total": task.subtasks.total,
            "skipped": task.subtasks.skipped,
        },
        "has_issues": task.has_issues,
        # Task classification
        "task_type": _meta_str(md.get("task_type")),
        "next_action": _meta_str(md.get("next_action")),
        # YAML can auto-parse dates in free-text fields as well as timestamp fields.
        "waiting_for": _meta_str(md.get("waiting_for")),
        "waiting_since": _meta_str(md.get("waiting_since")),
        "first_waiting_since": _meta_str(md.get("first_waiting_since")),
        "waiting_spell_count": (
            _meta_str(md.get("waiting_spell_count"))
            if isinstance(md.get("waiting_spell_count"), date)
            else md.get("waiting_spell_count")
        ),
        "wait_kind": _meta_str(md.get("wait_kind")),
        "probe": _meta_str(md.get("probe")),
        "symptom_probe": _meta_str(md.get("symptom_probe")),
        "proceed_after": _meta_str(md.get("proceed_after")),
        "review_by": _meta_str(md.get("review_by")),
        "recheck_after": _meta_str(md.get("recheck_after")),
        "tracking_issue": _meta_str(md.get("tracking_issue")),
        "upstream_coordination_id": _meta_str(md.get("upstream_coordination_id")),
        "erik_gate_class": _meta_str(md.get("erik_gate_class")),
        "workaround_surface": _meta_str(md.get("workaround_surface")),
        # Scheduling fields
        "wait": task.wait.isoformat() if task.wait else None,
        "recur": task.recur,
        # Multi-agent coordination fields
        "parallelizable": task.parallelizable,
        "isolation": task.isolation,
        "worktree_path": task.worktree_path,
        "assigned_to": task.assigned_to,
        "assigned_at": task.assigned_at.isoformat() if task.assigned_at else None,
        "lock_timeout_hours": task.lock_timeout_hours,
        "spawned_from": task.spawned_from,
        "spawned_tasks": task.spawned_tasks,
        "coordination_mode": task.coordination_mode,
        "pool": task_pool(task),
    }
    if task.store is not None:
        result["store"] = task.store
    return result


class _LazyArchiveTasks(Dict[str, TaskInfo]):
    """Task lookup that resolves archived tasks on demand.

    See :func:`build_dependency_universe` for why this exists. Live tasks are
    held directly; an archived task is parsed only when its name is looked up
    and is not already present.

    Contract: this is a *lookup* structure. ``get``/``[]``/``in`` resolve
    archived tasks on demand, but iteration, ``len()``, ``keys()`` and
    ``items()`` only report entries already resolved (the live tasks, plus any
    archived task fetched earlier). Consumers that need the full archived set
    must enumerate the archive themselves (``load_tasks(..., recursive=True)``)
    — the whole point here is to avoid that.
    """

    def __init__(
        self,
        live_tasks: Dict[str, TaskInfo],
        archive_dir: Path,
        errors_out: List[Tuple[Path, str]] | None = None,
        *,
        preserve_load_order: bool = False,
        lazy_live_dir: Optional[Path] = None,
    ) -> None:
        super().__init__(live_tasks)
        self._archive_dir = archive_dir
        self._errors_out = errors_out
        self._preserve_load_order = preserve_load_order
        self._lazy_live_dir = lazy_live_dir
        self._live_index = (  # Exact directory stems; task metadata stays lazy.
            {p.stem: p for p in lazy_live_dir.glob("*.md")} if lazy_live_dir is not None else {}
        )
        self._archive_index: Optional[Dict[str, List[Path]]] = None

    def _live_path(self, name: str) -> Optional[Path]:
        if not isinstance(name, str) or name not in self._live_index:
            return None
        p = self._live_index[name]
        try:
            return p if p.is_file() and not CONFIGS["tasks"].is_special(p) else None
        except OSError:
            return None

    def has_live(self, name: str) -> bool:
        return self._live_path(name) is not None

    def _archived_paths(self, name: str) -> List[Path]:
        """Return archived candidates for ``name``, indexing on first use."""
        if self._archive_index is None:
            index: Dict[str, List[Path]] = {}
            if self._archive_dir.is_dir():
                # Sorted like load_tasks, so duplicate stems resolve the same way
                # every time. Mirror its exclusion list, otherwise a file under
                # archive/templates/ could resolve a dependency here that
                # `gptodo check` (which uses load_tasks) reports as missing.
                for path in sorted(self._archive_dir.glob("**/*.md"), key=_task_path_order):
                    if any(d in path.parts for d in EXCLUDED_TASK_DIRS) or CONFIGS[
                        "tasks"
                    ].is_special(path):
                        continue
                    # Both modes walk the same sorted order; they differ only in
                    # which duplicate wins.
                    if self._preserve_load_order:
                        # check: the first successfully parsed duplicate wins,
                        # skipping malformed ones (matches load_tasks).
                        index.setdefault(path.stem, []).append(path)
                    else:
                        # ready/next: the last duplicate wins (dict.update).
                        index[path.stem] = [path]
            self._archive_index = index
        return self._archive_index.get(name, [])

    def has_archived(self, name: str) -> bool:
        """Whether an archived file exists for ``name``, even if it fails to parse."""
        return bool(self._archived_paths(name))

    def _load_from_paths(self, name: str, base_dir: Path, paths: List[Path]) -> Optional[TaskInfo]:
        for path in paths:
            for task in load_tasks(
                base_dir, single_file=path, errors_out=self._errors_out, include_subtasks=False
            ):
                if task.name == name:
                    self[name] = task
                    return task
        return None

    def _load_archived(self, name: str) -> Optional[TaskInfo]:
        return self._load_from_paths(name, self._archive_dir, self._archived_paths(name))

    def copy(self) -> "_LazyArchiveTasks":
        """Preserve lazy resolution through dict copies.

        ``simulate_sequence`` takes a plain-dict snapshot of the universe, so a
        plain ``dict(...)`` copy would silently drop lazy resolution: an
        archived dep that a blocked task never resolved pre-simulation would
        be missing from the snapshot and the task would stay falsely blocked
        after its live blocker is simulated done. ``copy()`` keeps the lazy
        behaviour (and shares the archive index, which is built at most once
        per source dict anyway).
        """
        dup = _LazyArchiveTasks(
            self,
            self._archive_dir,
            self._errors_out,
            preserve_load_order=self._preserve_load_order,
            lazy_live_dir=self._lazy_live_dir,
        )
        dup._archive_index = self._archive_index
        return dup

    def _load_lazy(self, name: str) -> Optional[TaskInfo]:
        path = self._live_path(name)
        if path is not None and self._lazy_live_dir is not None:
            task = self._load_from_paths(name, self._lazy_live_dir, [path])
            if task is not None:
                return task
        return self._load_archived(name)

    def get(self, name: str, default: Any = None) -> Any:
        existing = super().get(name)
        if existing is not None:
            return existing
        return self._load_lazy(name) or default

    def __getitem__(self, name: str) -> TaskInfo:
        try:
            return super().__getitem__(name)
        except KeyError:
            task = self._load_lazy(name)
            if task is None:
                raise
            return task

    def __contains__(self, name: object) -> bool:
        if super().__contains__(name):
            return True
        return isinstance(name, str) and self._load_lazy(name) is not None


def build_dependency_universe(
    live_tasks: Dict[str, TaskInfo],
    tasks_dir: Path,
    errors_out: List[Tuple[Path, str]] | None = None,
    *,
    preserve_load_order: bool = False,
    lazy_live_dir: Optional[Path] = None,
) -> _LazyArchiveTasks:
    """Build the dependency-lookup dict for a task tree, including archived tasks.

    ``load_tasks(tasks_dir)`` only globs the top level, so a task whose
    prerequisite was moved to ``tasks/archive/`` looks like it has a *missing*
    dependency and is permanently blocked (``is_task_ready`` treats a missing
    dependency as blocking). Archived tasks therefore have to be resolvable too.

    Parsing the whole archive up front costs ~0.8s on a large task tree
    (thousands of files), while only a handful of names are usually referenced.
    The returned mapping starts from the live tasks and, on a lookup miss,
    indexes the archive by filename stem and parses only the requested file.
    Live tasks always win over a same-named archived task. By default, the last
    sorted archived duplicate wins (ready/next's dict semantics). ``check`` uses
    ``preserve_load_order`` for its former first-parseable recursive lookup.
    """
    return _LazyArchiveTasks(
        live_tasks,
        tasks_dir / "archive",
        errors_out,
        preserve_load_order=preserve_load_order,
        lazy_live_dir=lazy_live_dir,
    )


def _dirty_task_names(tasks_dir: Path) -> frozenset[str] | None:
    """Dirty file names (empty outside git; None when the git check fails).

    Do not cache this across readiness checks: another session can change a
    previously clean dependency to terminal without committing it.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(tasks_dir), "diff", "--name-only", "--relative", "HEAD", "--", "."],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if result.returncode == 0:
            names: frozenset[str] | None = frozenset(
                line for line in result.stdout.splitlines() if line
            )
        else:
            # A diff failure is not proof that this is a non-git directory.
            # Only the repository probe's explicit non-git diagnostic permits
            # disk semantics; timeouts, corrupt repositories and missing HEAD
            # must not release uncommitted dependencies.
            probe = subprocess.run(
                ["git", "-C", str(tasks_dir), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                env={**os.environ, "LC_ALL": "C"},
            )
            if probe.returncode != 0:
                names = frozenset() if "not a git repository" in probe.stderr else None
            else:
                # A fresh `git init` has an unborn HEAD: `git diff HEAD` fails,
                # but the directory is a repository with no committed baseline,
                # so every task file is untracked. Keep the documented
                # untracked-file disk semantics instead of blocking forever.
                head = subprocess.run(
                    ["git", "-C", str(tasks_dir), "rev-parse", "--verify", "--quiet", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                    env={**os.environ, "LC_ALL": "C"},
                )
                names = frozenset() if head.returncode == 1 else None
    except (OSError, subprocess.TimeoutExpired):
        names = None
    return names


def _terminal_at_head(path: Path) -> bool:
    """False only when a task file is terminal on disk but not at HEAD.

    A session that times out can leave ``state: done`` uncommitted in a shared
    working tree next to its uncommitted work. A dependent task must not become
    ready on that. Outside git, or when the file is clean, disk state stands.
    """
    dirty = _dirty_task_names(path.parent)
    if dirty is None:
        return False
    if path.name not in dirty:
        return True
    try:
        shown = subprocess.run(
            ["git", "-C", str(path.parent), "show", f"HEAD:./{path.name}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if shown.returncode != 0:
            # `archive` stages renames before committing them. Follow the index
            # rename back to HEAD, not the index state (which may be uncommitted
            # completion). Do not restrict the diff to this directory: the old
            # path can be outside it, which would hide the rename.
            prefix = subprocess.run(
                ["git", "-C", str(path.parent), "rev-parse", "--show-prefix"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            renames = subprocess.run(
                [
                    "git",
                    "-C",
                    str(path.parent),
                    "diff",
                    "--cached",
                    "--name-status",
                    "-z",
                    "--find-renames",
                    "--no-relative",
                    "HEAD",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if prefix.returncode != 0 or renames.returncode != 0:
                return False
            destination = prefix.stdout.rstrip("\n") + path.name
            fields = iter(renames.stdout.split("\0"))
            for status in fields:
                if not status:
                    break
                source = next(fields)
                if status.startswith(("R", "C")):
                    target = next(fields)
                    if status.startswith("R") and target == destination:
                        shown = subprocess.run(
                            ["git", "-C", str(path.parent), "show", f"HEAD:{source}"],
                            capture_output=True,
                            text=True,
                            timeout=10,
                            check=False,
                        )
                        break
    except (OSError, subprocess.TimeoutExpired):
        return False
    if shown.returncode != 0:
        return False  # new task file, not committed yet
    try:
        state = _get_frontmatter().loads(shown.stdout).metadata.get("state")
    except Exception:
        # Malformed committed metadata cannot prove a terminal dependency.
        return False
    return state in ("done", "cancelled")


# States a task can be picked up from. `ready`, `next` and `loop` share this, so a
# state that `next` hides is never dispatched by `loop`.
SELECTABLE_STATES: tuple[str, ...] = ("backlog", "todo", "active")


def is_selectable(task: TaskInfo) -> bool:
    """Return True when the task's own state lets ``ready``, ``next`` and ``loop`` offer it.

    A waiting task counts once its machine time gate has passed: that is how a
    recurring task comes back.
    """
    return task.state in SELECTABLE_STATES or (
        task.state == "waiting" and not task_has_waiting_blocker(task)
    )


def is_task_ready(
    task: TaskInfo,
    all_tasks: Dict[str, TaskInfo],
    issue_cache: Dict[str, Any] | None = None,
) -> bool:
    """Check if a task is ready (unblocked) to work on.

    Only looks at blockers, waits and dependencies, not at the task's own state:
    a finished or deferred task can be "ready". Callers that select work must
    also check ``is_selectable``.

    A task is ready if:
    - It has no required dependencies, OR
    - All its required dependencies are in "done" or "cancelled" state, and
      a dependency whose file is dirty in git is also terminal at HEAD
    - All URL-based requires are CLOSED (if cache provided)

    Uses task.requires (canonical) which includes both explicit requires
    and depends/blocks entries.

    Args:
        task: Task to check
        all_tasks: Dictionary mapping task names to TaskInfo objects
        issue_cache: Optional cache of issue states for URL-based requires

    Returns:
        True if task is ready, False if blocked
    """
    if task_has_waiting_blocker(task):
        return False

    # Skip tasks whose wait: date hasn't arrived yet
    if task_is_waiting_for_date(task):
        return False

    # Use requires (includes depends/blocks)
    requires = task.requires
    if not requires:
        return True

    # Separate URL-based and task-based requires
    url_requires = []
    task_requires = []
    for req in requires:
        if isinstance(req, str) and req.startswith(("http://", "https://")):
            url_requires.append(req)
        else:
            task_requires.append(req)

    # Check task-based blocking dependencies
    for dep_name in task_requires:
        dep_task = all_tasks.get(dep_name)
        if dep_task is None:
            # Missing dependency = blocked (should be validated separately)
            return False
        if dep_task.state not in ["done", "cancelled"]:
            # Dependency not completed = blocked
            return False
        if dep_task.path is not None and not _terminal_at_head(Path(dep_task.path)):
            # Terminal only in the working tree, not committed = blocked
            return False

    # Check URL-based requires if cache provided
    if issue_cache and url_requires:
        for req_url in url_requires:
            cached = issue_cache.get(req_url)
            if cached:
                # If URL is OPEN, task is blocked
                if cached.get("state") == "OPEN":
                    return False
            # If not in cache, we can't determine - assume not blocked

    # All required dependencies resolved = ready
    return True


def compute_effective_state(
    task: TaskInfo,
    all_tasks: Dict[str, TaskInfo],
    issue_cache: Dict[str, Any] | None = None,
) -> str:
    """Compute the effective state of a task including virtual 'blocked' state.

    Effective state considers both the task's actual state AND its dependencies:
    - If task state is 'done', 'cancelled' or 'expired' → returns that state (terminal)
    - If ANY required dependency (task or URL) is not resolved → returns 'blocked'
      (an expired dependency was never finished, so it is not resolved)
    - Otherwise → returns the task's actual state

    'blocked' is a virtual state that is never written to frontmatter.
    It indicates the task cannot be worked on until dependencies resolve.

    Args:
        task: Task to compute effective state for
        all_tasks: Dictionary mapping task names to TaskInfo objects
        issue_cache: Optional cache of issue states for URL-based requires

    Returns:
        Effective state string (including virtual 'blocked' state)
    """
    # Terminal states are always returned as-is
    if task.state in ("done", "cancelled", "expired"):
        return task.state or "unknown"

    if task_has_waiting_blocker(task):
        return "waiting"

    # Check if task is blocked by dependencies
    requires = task.requires
    if not requires:
        # No dependencies = actual state
        return task.state or "unknown"

    # Check each dependency
    for req in requires:
        if isinstance(req, str) and req.startswith(("http://", "https://")):
            # URL-based dependency - check cache
            if issue_cache:
                cached = issue_cache.get(req)
                if cached:
                    # If URL is OPEN, task is blocked
                    if cached.get("state") == "OPEN":
                        return "blocked"
                # If not in cache, assume not blocked (can't determine)
            # Without cache, assume not blocked
        else:
            # Task-based dependency
            dep_task = all_tasks.get(req)
            if dep_task is None:
                # Missing dependency = blocked
                return "blocked"
            if dep_task.state not in ("done", "cancelled"):
                # Dependency not completed = blocked
                return "blocked"

    # All dependencies resolved = actual state
    return task.state or "unknown"


def get_blocking_reasons(
    task: TaskInfo,
    all_tasks: Dict[str, TaskInfo],
    issue_cache: Dict[str, Any] | None = None,
) -> List[str]:
    """Get list of reasons why a task is blocked.

    Returns empty list if task is not blocked.

    Args:
        task: Task to check
        all_tasks: Dictionary mapping task names to TaskInfo objects
        issue_cache: Optional cache of issue states

    Returns:
        List of blocking reason strings
    """
    # Terminal states are never blocked
    if task.state in ("done", "cancelled", "expired"):
        return []

    if task_has_waiting_blocker(task):
        waiting_for = task.metadata.get("waiting_for")
        if waiting_for:
            return [f"Waiting on: {waiting_for}"]
        return ["Waiting on external dependency"]

    requires = task.requires
    if not requires:
        return []

    reasons = []
    for req in requires:
        if isinstance(req, str) and req.startswith(("http://", "https://")):
            # URL-based dependency
            if issue_cache:
                cached = issue_cache.get(req)
                if cached and cached.get("state") == "OPEN":
                    reasons.append(f"Waiting on: {req}")
            # Without cache, can't determine
        else:
            # Task-based dependency
            dep_task = all_tasks.get(req)
            if dep_task is None:
                reasons.append(f"Missing task: {req}")
            elif dep_task.state not in ("done", "cancelled"):
                reasons.append(f"Blocked by: {req} ({dep_task.state})")

    return reasons


def resolve_tasks(task_ids: List[str], tasks: List[TaskInfo], tasks_dir: Path) -> List[TaskInfo]:
    """Resolve tasks by ID/path, supporting both task names and paths.

    Args:
        task_ids: List of task identifiers (names or paths)
        tasks: List of all tasks
        tasks_dir: Path to tasks directory

    Returns:
        List of matched tasks
    """
    matched_tasks = []
    for task_id in task_ids:
        # Handle both task names and paths
        task_path = Path(task_id)
        if task_path.suffix == ".md":
            # Compute repo root from tasks dir
            repo_root = tasks_dir.parent
            # Try different path resolutions
            paths_to_try = [
                task_path,  # As-is
                tasks_dir / task_path,  # Relative to tasks dir
                repo_root / task_path,  # Relative to repo root
            ]
            # Match by filename only for a bare filename. A path with a
            # directory (tasks/archive/x.md) names one file; matching the
            # live task of the same name would edit a different file.
            if task_path.parent == Path("."):
                paths_to_try.append(tasks_dir / task_path.name)
            # Try to find task by any of the paths
            task = None
            for path in paths_to_try:
                task = next((t for t in tasks if t.path == path.resolve()), None)
                if task:
                    break
        else:
            # Find task by name
            task = next((t for t in tasks if t.name == task_id), None)

        if not task:
            from gptodo.hints import not_found_detail  # hints imports this module

            detail = not_found_detail(task_id, tasks_dir)
            # Numbers shift when tasks are added, so only views accept them. With
            # several stores, list numbers all of them and *tasks* holds only one.
            one_store = not os.environ.get(TASKS_PATH_ENV)
            if one_store and task_id.isdigit() and 0 < int(task_id) <= len(tasks):
                listed = sorted(tasks, key=lambda t: t.created)[int(task_id) - 1]
                detail = f" (number {task_id} in gptodo list is {listed.name}; use the name)"
            raise ValueError(f"Task not found: {task_id}{detail}")
        matched_tasks.append(task)

    return matched_tasks


# =============================================================================
# State Checker Class
# =============================================================================


class StateChecker:
    """Check state directories for issues and status."""

    def __init__(self, repo_root: Path, config: DirectoryConfig, base_dir: Path | None = None):
        self.root = repo_root
        self.config = config
        self.base_dir = base_dir if base_dir is not None else repo_root / config.type_name

    def check_all(self, *, include_subtasks: bool = True) -> Dict[str, List[TaskInfo]]:
        """Check all files and categorize by state."""
        results: Dict[str, List[TaskInfo]] = {
            "untracked": [],  # Files with no state
            "issues": [],  # Files with problems
        }
        # Initialize state lists
        for state in self.config.states:
            results[state] = []

        # Load all tasks from base directory
        tasks = load_tasks(self.base_dir, include_subtasks=include_subtasks)

        # Categorize tasks based on state and issues
        for task in tasks:
            # Skip special files
            if self.config.is_special(task.path):
                continue

            # Categorize based on status
            if task.issues:
                results["issues"].append(task)
            elif not task.state:
                results["untracked"].append(task)
            else:
                results[task.state].append(task)

        return results


# =============================================================================
# GitHub API Helpers
# =============================================================================


def parse_tracking_ref(ref: str) -> Dict[str, str] | None:
    """Parse tracking reference to extract repo and issue number.

    Supports formats:
    - owner/repo#123
    - https://github.com/owner/repo/issues/123
    - https://github.com/owner/repo/pull/123
    - https://linear.app/TEAM/issue/IDENTIFIER/...
    """
    # Full GitHub URL format
    url_match = re.match(r"https://github\.com/([^/]+/[^/]+)/(issues|pull)/(\d+)", ref)
    if url_match:
        return {
            "repo": url_match.group(1),
            "number": url_match.group(3),
            "source": "github",
        }

    # Linear URL format
    linear_match = re.match(r"https://linear\.app/([^/]+)/issue/([^/]+)", ref)
    if linear_match:
        return {
            "team": linear_match.group(1),
            "identifier": linear_match.group(2),
            "source": "linear",
        }

    # Short format: owner/repo#123
    short_match = re.match(r"([^/]+/[^#]+)#(\d+)", ref)
    if short_match:
        return {
            "repo": short_match.group(1),
            "number": short_match.group(2),
            "source": "github",
        }

    return None


def fetch_github_issue_state(repo: str, number: str) -> str | None:
    """Fetch GitHub issue/PR state using gh CLI.

    Note: For state + updatedAt, use fetch_github_issue_details() instead.
    """
    details = fetch_github_issue_details(repo, number)
    if details:
        return details.get("state")
    return None


def fetch_github_issue_details(repo: str, number: str) -> Dict[str, Any] | None:
    """Fetch GitHub issue/PR state and metadata including updatedAt.

    Returns:
        Dict with 'state' and 'updatedAt' fields, or None on failure.
        updatedAt is ISO format string: "2026-01-12T10:30:00Z"
    """
    try:
        result = subprocess.run(
            [
                "gh",
                "issue",
                "view",
                number,
                "--repo",
                repo,
                "--json",
                "state,updatedAt",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            return {
                "state": data.get("state"),
                "updatedAt": data.get("updatedAt"),
            }
        # Try as PR if issue fails
        result = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                number,
                "--repo",
                repo,
                "--json",
                "state,updatedAt",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            data = json.loads(result.stdout)
            return {
                "state": data.get("state"),
                "updatedAt": data.get("updatedAt"),
            }
    except (subprocess.TimeoutExpired, json.JSONDecodeError, Exception):
        pass
    return None


def fetch_linear_issue_state(identifier: str) -> str | None:
    """Fetch Linear issue state using GraphQL API.

    Args:
        identifier: Linear issue identifier (e.g., 'SUDO-123')

    Returns:
        Issue state type (e.g., 'started', 'completed', 'canceled') or None if failed
    """
    import os
    import urllib.request

    token = os.environ.get("LINEAR_API_KEY")
    if not token:
        return None

    # GraphQL query to get issue state by identifier
    query = """
    query($filter: IssueFilter) {
        issues(filter: $filter, first: 1) {
            nodes {
                state { type }
            }
        }
    }
    """

    variables = {"filter": {"identifier": {"eq": identifier}}}

    try:
        req = urllib.request.Request(
            "https://api.linear.app/graphql",
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": token,
            },
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode())

        nodes = data.get("data", {}).get("issues", {}).get("nodes", [])
        if nodes and nodes[0].get("state"):
            state_type: str = nodes[0]["state"]["type"]
            return state_type
    except Exception:
        pass
    return None


def update_task_state(task_path: Path, new_state: str) -> bool:
    """Update task frontmatter state field.

    If new_state is a deprecated alias (new, paused),
    it will be normalized to the canonical state (backlog) with a warning.
    """
    from gptodo.lifecycle import mutate_task

    try:
        canonical_state = normalize_state(new_state, warn=True)
        mutate_task(task_path, patch={"state": canonical_state})
        return True
    except Exception:
        return False


# =============================================================================
# Cache Management
# =============================================================================


def get_cache_path(repo_root: Path) -> Path:
    """Get path to issue state cache file."""
    cache_dir = repo_root / "state"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / "issue-cache.json"


def load_cache(cache_path: Path) -> Dict[str, Any]:
    """Load existing cache or return empty dict."""
    if cache_path.exists():
        try:
            with open(cache_path, encoding="utf-8") as f:
                data = json.load(f)
                return dict(data) if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def _write_cache_atomic(cache_path: Path, cache: Dict[str, Any]) -> None:
    """Replace a cache file without exposing partial JSON to readers."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{cache_path.name}.", suffix=".tmp", dir=cache_path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(cache, f, indent=2)
        os.replace(temp_path, cache_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def update_cache(
    cache_path: Path,
    updates: Dict[str, Any] | None = None,
    remove: set[str] | None = None,
) -> Dict[str, Any]:
    """Apply a cache delta under a sidecar lock and return the merged state."""
    lock_path = cache_path.with_name(f".{cache_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            if _HAVE_FLOCK:
                _fcntl.flock(lock_file, _fcntl.LOCK_EX)
            merged = load_cache(cache_path)
            for key in remove or set():
                merged.pop(key, None)
            merged.update(updates or {})
            _write_cache_atomic(cache_path, merged)
            return merged
    except OSError as e:
        # Log but don't crash - cache is non-critical
        logger.warning("Could not update cache: %s", e)
        return load_cache(cache_path)


def save_cache(cache_path: Path, cache: Dict[str, Any]) -> None:
    """Replace the cache under a sidecar lock.

    Read-modify-write callers should use :func:`update_cache` so unrelated
    entries written by concurrent processes are preserved.
    """
    lock_path = cache_path.with_name(f".{cache_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            if _HAVE_FLOCK:
                _fcntl.flock(lock_file, _fcntl.LOCK_EX)
            _write_cache_atomic(cache_path, cache)
    except OSError as e:
        logger.warning("Could not save cache: %s", e)


def extract_tracking_urls(task: TaskInfo) -> List[str]:
    """Extract the external URLs a task *owns* through its ``tracking`` field.

    ``status --github`` and ``import`` decide by ownership whether an issue
    already has a task (see :func:`tracked_issue_keys`). A ``related`` or ``blocks`` URL is only a
    reference: a task that mentions issue #7 does not track it, so #7 still
    needs its own task.
    """
    urls = []
    tracking = task.metadata.get("tracking")
    if tracking:
        if isinstance(tracking, list):
            for item in tracking:
                if isinstance(item, str) and item.startswith(("http://", "https://")):
                    urls.append(item)
        elif isinstance(tracking, str) and tracking.startswith(("http://", "https://")):
            urls.append(tracking)
    return urls


def tracking_key(ref: str) -> str:
    """One key for every spelling of an issue: URL, ``owner/repo#7``, any case."""
    info = parse_tracking_ref(ref)
    if info is None:
        return ref
    if info["source"] == "linear":
        return f"linear:{info['identifier']}".lower()
    return f"{info['repo']}#{info['number']}".lower()


def tracked_issue_keys(tasks_dirs: Iterable[Path]) -> Set[str]:
    """Keys of all issues that a live or archived task in ``tasks_dirs`` tracks.

    Archived tasks count: an issue can stay open after its task was finished
    and archived, and it must not come back as new work.
    """
    keys: Set[str] = set()
    for tasks_dir in tasks_dirs:
        for task in load_tasks(tasks_dir, recursive=True, include_subtasks=False):
            tracking = task.metadata.get("tracking")
            refs = tracking if isinstance(tracking, list) else [tracking]
            keys.update(tracking_key(ref) for ref in refs if isinstance(ref, str))
    return keys


def extract_external_urls(task: TaskInfo) -> List[str]:
    """Extract external URLs from task's tracking, requires/depends, blocks and related fields."""
    urls = extract_tracking_urls(task)

    # What the task waits for: ``ready --use-cache`` reads these states
    urls.extend(
        req
        for req in task.requires or []
        if isinstance(req, str) and req.startswith(("http://", "https://"))
    )

    # Check blocks field
    blocks = task.metadata.get("blocks")
    if blocks:
        if isinstance(blocks, list):
            for item in blocks:
                if isinstance(item, str) and item.startswith(("http://", "https://")):
                    urls.append(item)
        elif isinstance(blocks, str) and blocks.startswith(("http://", "https://")):
            urls.append(blocks)

    # Check related field
    related = task.metadata.get("related")
    if related:
        if isinstance(related, list):
            for item in related:
                if isinstance(item, str) and item.startswith(("http://", "https://")):
                    urls.append(item)
        elif isinstance(related, str) and related.startswith(("http://", "https://")):
            urls.append(related)

    return urls


def fetch_url_state(url: str) -> Dict[str, Any] | None:
    """Fetch state and metadata for a GitHub/Linear URL.

    Returns:
        Dict with 'state', 'source', 'repo'/'team', 'number'/'identifier',
        and optionally 'updatedAt' for activity tracking.
    """
    # Parse GitHub URL
    gh_match = re.match(r"https://github\.com/([^/]+/[^/]+)/(issues|pull)/(\d+)", url)
    if gh_match:
        repo = gh_match.group(1)
        number = gh_match.group(3)
        details = fetch_github_issue_details(repo, number)
        if details:
            return {
                "state": details.get("state"),
                "updatedAt": details.get("updatedAt"),
                "source": "github",
                "repo": repo,
                "number": number,
            }
        return None

    # Parse Linear URL
    linear_match = re.match(r"https://linear\.app/([^/]+)/issue/([^/]+)", url)
    if linear_match:
        team = linear_match.group(1)
        identifier = linear_match.group(2)
        raw_state = fetch_linear_issue_state(identifier)
        if raw_state:
            # Normalize Linear states to OPEN/CLOSED format
            # Linear states like "completed", "canceled" → CLOSED
            # Other states like "started", "backlog", "in_progress" → OPEN
            normalized_state = (
                "CLOSED" if raw_state.lower() in ("completed", "canceled", "done") else "OPEN"
            )
            return {
                "state": normalized_state,
                "source": "linear",
                "team": team,
                "identifier": identifier,
            }
        return None

    return None
