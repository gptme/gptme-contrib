"""The ``run-item`` executor: run one PM work-file end-to-end (step 4).

Behavior-identical port of the ``PM_DETACHED=1`` slot path of ErikBjare/bob
``scripts/runs/github/project-monitoring.sh`` (lines 336-695) plus the sourced
``run_item_worker()`` (``project-monitoring-worker.sh``), composing the
step-1-3 modules into the uniform "run.sh-shaped" executor surface:

- **step 1** :mod:`gptme_runloops.merge_lifecycle` — self-merge gate +
  Greptile trigger/fix routing (``run_merge_lifecycle``);
- **step 2/4** :mod:`gptme_runloops.prompt_templates` — greptile fix
  instructions (``render_instruction``), per-type investigate arms
  (``build_investigate``), the main prompt skeleton (``render_main_prompt``);
- **step 3** :mod:`gptme_runloops.worker_records` — post-session bookkeeping
  (record write + fallback, PR-state diff, worker-result manifest, delivery
  fields, latency append, wait-merge gate log).

Interface design: ``knowledge/technical-designs/pm-run-item-executor-design.md``
(ErikBjare/bob). Bash source @ f95ccae920af0058c68c86083e9007be86710dc5.

Design rules (same as steps 1-3):

- **Plan/execute split** (§4.5): :func:`plan_item` is pure — everything
  decided before side effects (prompt bytes, timeout tier, session id,
  record/trajectory paths, claim key) — and :func:`run_work_file` /
  :func:`run_post_session` do the I/O through injected collaborators.
- **Policy injection** (§4.3): everything agent-specific (workspace path,
  identity strings, repo allowlists, helper paths, ledger paths) arrives via
  :class:`RunItemConfig` / :class:`RunItemHooks`; the CLI assembles defaults
  from workspace conventions and an optional TOML file. Nothing here points
  at ``/home/bob``.
- **run.sh stays the session runner** (§4.4): the native ``Executor``
  registry lacks codex/copilot and the trajectory-recovery machinery lives in
  run.sh; ``hooks.runner`` invokes it as a subprocess with the same argv/env
  contract. Native-executor adoption is an explicit later step.
- Where the bash behavior is quirky it is preserved and marked with
  ``# NOTE(parity):``. Brain-side concerns the step-5 switchover must wire
  (not half-implemented here) are marked ``# NOTE(step5):``.

# NOTE(step5): the step-5 slot-unit switchover must wire, around this
# executor, the pieces of the detached bash process that live OUTSIDE
# project-monitoring.sh:336-695 and are deliberately NOT absorbed here:
#
# 1. Pre-gates run at the top of project-monitoring.sh even when
#    PM_DETACHED=1: the maintenance-window gate, ``check_rate_limits``, the
#    memory-pressure gate (``_pm_check_memory_pressure``), the
#    auth-stale preflight, and ``ensure_graphql_attribution_wrapper``.
#    Either the dispatcher keeps running them pre-launch or the step-5
#    wrapper script runs them before exec'ing ``run-item``.
# 2. Backend incident guards (gptme memory-explosion, codex/copilot OOM,
#    gpt-5.4 NOOP) are re-applied INSIDE the detached bash process today;
#    ``run-item`` consumes ``--backend`` verbatim (routing stays out of the
#    executor), so until step 6 (incident block-files) the dispatcher must
#    enforce them before launch. Same for ``resolve-model.sh`` aliasing.
# 3. Post-run summary ``run_post_monitoring`` (run-type bandit update +
#    unified parent session record aggregating the per-item records) and the
#    cross-repo-supply-probe / resolver-outcome-recorder refreshes run after
#    the dispatch loop in the bash. ``hooks.post_run`` is the declared
#    subprocess seam for the summary (env contract documented on the field);
#    the brain needs a thin CLI wrapper over ``run_post_monitoring`` for it.
#    Without it, per-item records in a temp records dir are not aggregated
#    into the persistent session store (A/B cutover criterion 2).
# 4. Exit-code semantics: the bash detached path always exits 0 (worker
#    failures only feed the fail counter); per the interface design §4.1
#    ``run-item`` exits with the session's exit code instead, so the step-5
#    unit must add ``SuccessExitStatus=124`` (or accept unit-state changes)
#    before the vitals that read unit states compare A/B paths.
# 5. ``BOB_AMBIENT_HARNESS`` tagging: the brain config must set
#    ``ambient_harness_env = "BOB_AMBIENT_HARNESS"`` for ambient-memory
#    injection parity (the package default sets no env var).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gptme_runloops.merge_lifecycle import (
    ConvergenceVerdict,
    LifecycleConfig,
    LifecycleResult,
    MergeLifecycleIO,
    SelfMergeCheckResult,
    WorkItem,
    run_merge_lifecycle,
)
from gptme_runloops.pm_bandit import PmModelBandit
from gptme_runloops.pm_dispatch import (
    DISPATCH_COOLDOWN_DIR_ENV,
    EFFECT_NONE,
    EFFECT_OBSERVED,
    EFFECT_UNKNOWN,
    append_full_ledger_entry,
    classify_item_work_type,
    derive_slot_key,
    is_direct_mention,
    is_erik_agent_message,
)
from gptme_runloops.pr_resume import (
    ACTION_DEFER,
    ACTION_DELIVERED,
    ACTION_FRESH,
    ACTION_RESUME,
    Routing,
    log_route,
    policy_from,
    resume_gptme,
    route_item,
    transcript_uuids,
    with_prompt,
    write_delta,
)
from gptme_runloops.prompt_templates import (
    ItemPromptParams,
    build_investigate,
    render_arc_context,
    render_instruction,
    render_main_prompt,
    render_mention_constraint,
    render_preheld_claim_block,
)
from gptme_runloops.runner_env import (
    DOTENV_DISABLE_VAR,
    MissingRunnerEnv,
    runner_env_from_spec,
)
from gptme_runloops.utils.state import atomic_write_text, locked_state_file
from gptme_runloops.worker_records import (
    KNOWN_DELIVERY_OUTCOMES,
    append_wait_merge_gate_log,
    append_worker_latency_records,
    build_wait_merge_gate_entry,
    capture_pr_snapshot_json,
    compute_latency_outcome,
    contributor_review_skip_observed,
    extract_delivery_field,
    fallback_outcome,
    normalize_delivery_outcome,
    parse_rate_limit_rejection,
    read_record_effect_signal,
    read_record_pr_state_after,
    update_record_pr_state,
    viewer_activity_since,
    viewer_review_since,
    voice_postcall_effect_observed,
    write_fallback_session_record,
    write_post_session_record,
    write_worker_result_manifest,
)

# Item types that enable the PR-state diff / wait-merge / pr-before snapshot
# steps (worker.sh:72,379,555 — `grep -qwE "pr_update|merge_ready"`).
#
# This narrow pair is the *bash* gate. Keep it for parity with the shell
# executor's wait-and-merge step; it is deliberately NOT the observation gate.
PR_STATE_TYPES: frozenset[str] = frozenset({"pr_update", "merge_ready"})

# Deployment capability marker: normalization below runs before any lifecycle
# I/O, including mixed groups. The poller must not emit until this is deployed.
CONTRIBUTOR_REVIEW_ONLY_V1 = True

# Item types whose `number` addresses a real PR, so a before/after
# `gh pr view` snapshot is a meaningful observation of whether the dispatch
# moved anything. This is a strict superset of PR_STATE_TYPES.
#
# Every extra member here is emitted by the PR-health poller
# (scripts/github/pr-merge-health-poll.py -> project-monitoring-gate.sh) and
# addresses a pull request, but the bash-parity pair above excluded them from
# observation entirely. The cost is the same class of bug documented on
# THREAD_DELIVERABLE_TYPES below, one layer over: no snapshot means
# `run_post_session` returns EFFECT_UNKNOWN, `pm_dispatch_recovery`'s
# `classify_completion` maps unknown onto CLASS_INEFFECTIVE, the retry budget
# drains, and PM escalates "PM cannot drive OWNER/REPO#N" about a PR it was
# visibly driving.
#
# Measured on Bob's dispatch ledger 2026-08-20 (1,605 completed dispatches,
# 7 days), `unknown`-effect rate by item type:
#
#     pr_update                          3%   <- observed
#     merge_ready                        3%   <- observed
#     greptile_needs_fix                42%
#     merge_conflict                    68%
#     reviewer_needs_fix                69%
#     pr_changes_requested_stale        87%
#     reviewer_needs_improvement        87%
#     greptile_convergence_adjudication 93%
#
# The two observed types sit at 3%; everything the gate skipped runs 42-93%.
# gptme/gptme-contrib#1466 is the worked example: a
# `greptile_convergence_adjudication` item that PM pushed commits and posted
# review comments on for three rounds, escalated as
# `retry_budget_exhausted:ineffective`.
#
# Types with no PR behind `number` stay out: `master_ci_failure` (workflow run
# id), `agent_msg_reply` (synthesized 0), `notification` / `assigned_issue`
# (may address an issue), `erik_decision`, `voice_postcall`, `task_closeout`.
PR_OBSERVE_TYPES: frozenset[str] = PR_STATE_TYPES | frozenset(
    {
        "ci_failure",
        "contributor_ci_failure",
        "contributor_unreviewed",
        "greptile_convergence_adjudication",
        "merge_conflict",
        "pr_changes_requested_stale",
        "pr_never_checked",
        "reviewer_needs_fix",
        "reviewer_needs_improvement",
    }
)

# Item types whose `number` addresses a real issue/PR thread, so "did the
# session reply on the thread?" is a meaningful post-condition
# (worker.sh:453 — `grep -qwE "assigned_issue|pr_update|ci_failure|..."`).
#
# Types with no thread are deliberately absent. Two distinct symptom classes,
# both traced to this one missing gate:
#
# 1. `master_ci_failure` carries a workflow *run id* as `number`
#    (e.g. 31681387507), not an issue number, so `issues/{number}/comments`
#    404s, no comment is ever found, and the check returns
#    `orphan_no_delivery` → rollback → re-dispatch, forever. The PM prompt
#    tells those sessions to "exit cleanly without inventing a thread reply"
#    (runs/github/project-monitoring.sh), so the post-condition was punishing
#    sessions for obeying their own instructions.
# 2. `agent_msg_reply` (peer-agent message) has no issue at all and carries a
#    synthesized `number` of 0. Measured on Bob's dispatch ledger 2026-08-13:
#    every `number: 0` row was `agent_msg_reply`, and the two that reached the
#    ported executor both recorded `no_effect` despite the reply actually
#    being delivered — which drove `pm_dispatch_recovery.py` to exhaust the
#    retry budget and file a bogus "PM cannot drive ErikBjare/bob#0" stuck task.
THREAD_DELIVERABLE_TYPES: frozenset[str] = frozenset(
    {
        "assigned_issue",
        "pr_update",
        "ci_failure",
        "merge_ready",
        "reviewer_needs_improvement",
        "reviewer_needs_fix",
        "merge_conflict",
        "notification",
    }
)

# PR item types whose deliverable can legitimately be a PR comment alone, but
# which sit outside THREAD_DELIVERABLE_TYPES (no reply post-condition, no
# fallback reply). An adjudication session's verdict IS its merge
# recommendation comment; a fork PR with zero checks can only be unblocked by
# asking a human. Without this, both graded effect=none on a session that
# visibly posted, and recovery re-armed them as ineffective (gptme/gptme#4235,
# 2026-10-10: comment at 01:38, `none` at 01:40, second LLM session at 02:43).
# merge_ready stays out on purpose: a comment is not a merge (#3531).
COMMENT_DELIVERABLE_TYPES: frozenset[str] = frozenset(
    {
        "contributor_ci_failure",
        "greptile_convergence_adjudication",
        "pr_never_checked",
    }
)

# CC stream-json trajectory floor (worker.sh:205) and grok floor (worker.sh:218).
CC_TRAJECTORY_MIN_BYTES = 5000
GROK_TRAJECTORY_MIN_BYTES = 1000

_DIGITS_RE = re.compile(r"[0-9]+")


logger = logging.getLogger(__name__)


def _log(msg: str) -> None:
    # Progress/diagnostic lines mirror the bash echoes. They go through
    # logging (the CLI configures a plain stderr handler) so `--dry-run`
    # stdout stays pure ExecutionPlan JSON (the §5.1 plan-diff surface);
    # under a systemd slot unit both streams land in the journal.
    logger.info(msg)


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local_iso_seconds(dt: datetime) -> str:
    """``date --iso-8601=seconds`` equivalent (local time with UTC offset)."""
    return dt.astimezone().isoformat(timespec="seconds")


# --- Item schema (design §4.2) ---


@dataclass(frozen=True)
class RunItem:
    """One grouped work item — the slot JSONL shape ``build_grouped_jsonl`` emits.

    Fields mirror ``{repo, number, title, types[], type, detail,
    all_numbers[]}``; unknown fields are preserved in ``raw`` (the gate adds
    fields occasionally and the executor must not become a schema
    bottleneck). ``raw_line`` keeps the original JSON text for the latency
    ledger (worker.sh passes ``$item_json`` through verbatim).
    """

    repo: str
    number: int | str | None
    title: str
    detail: str
    types: tuple[str, ...]
    all_numbers: tuple[str, ...]
    type_label: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)
    raw_line: str = ""

    def __post_init__(self) -> None:
        # Grouping can combine this event with pr_update/merge_ready/repair.
        # Normalize at the schema boundary, before lifecycle I/O (which runs
        # before the coordination claim), prompt concat, and post-session gates.
        if "contributor_unreviewed" in self.types:
            object.__setattr__(self, "types", ("contributor_unreviewed",))
            object.__setattr__(self, "type_label", "contributor_unreviewed")

    @property
    def number_str(self) -> str:
        """The ``jq -r '.number'`` rendering (``null`` for a missing number)."""
        return "null" if self.number is None else str(self.number)

    @property
    def notification_states(self) -> tuple[dict[str, str], ...]:
        """Immutable notification watermarks carried by this work item."""
        raw_states = self.raw.get("notification_states")
        if not isinstance(raw_states, list):
            return ()
        states: list[dict[str, str]] = []
        for raw_state in raw_states:
            if not isinstance(raw_state, Mapping):
                continue
            notif_id = str(raw_state.get("id", ""))
            updated_at = str(raw_state.get("updated_at", ""))
            if notif_id.isdigit() and updated_at:
                states.append({"id": notif_id, "updated_at": updated_at})
        return tuple(states)

    @classmethod
    def from_grouped_json(cls, line: str) -> RunItem:
        """Parse one grouped-JSONL line; raises on invalid JSON/shape."""
        data = json.loads(line)
        if not isinstance(data, dict):
            raise ValueError("grouped item is not a JSON object")
        types_raw = data.get("types")
        if not isinstance(types_raw, list) or not types_raw:
            single = data.get("type")
            types_raw = [single] if isinstance(single, str) and single else []
        types = tuple(str(t) for t in types_raw)
        all_numbers_raw = data.get("all_numbers")
        if not isinstance(all_numbers_raw, list) or not all_numbers_raw:
            number = data.get("number")
            all_numbers_raw = [number] if number is not None else []
        return cls(
            repo=str(data.get("repo", "") or ""),
            number=data.get("number"),
            title=str(data.get("title", "") or ""),
            detail=str(data.get("detail", "") or ""),
            types=types,
            all_numbers=tuple(str(n) for n in all_numbers_raw),
            type_label=str(data.get("type") or "+".join(types)),
            raw=data,
            raw_line=line,
        )

    def to_merge_lifecycle_item(self) -> WorkItem:
        return WorkItem(
            repo=self.repo,
            number=self.number if self.number is not None else "",
            types=self.types,
            source=str(self.raw.get("source", "") or ""),
        )


# --- Config (design §4.3) ---


@dataclass(frozen=True)
class RunItemConfig:
    """Scalar policy for one run — agent identity, allowlists, paths, tiers.

    Everything defaults to the conventional (Bob-era) values so a missing
    config file produces exactly today's behavior; nothing requires the
    workspace to be Bob's (identity strings default to neutral values and
    MUST be set by the consuming agent's config for prompt parity).
    """

    workspace: Path

    # Identity / prompt parameters (see ItemPromptParams for what each maps to)
    author: str = ""
    agent_name: str = "Agent"
    operator_name: str = "the operator"
    twitter_handle: str = ""
    forum_handle: str = ""
    peer_agents: str = "other agents"
    agent_msg_policy_note: str = ""

    # Merge-lifecycle policy (step-1 LifecycleConfig values)
    primary_repo: str = ""
    greptile_repos_pattern: str = ""

    # Self-merge / wait-merge allowlists (space-separated repo words, the
    # env-var format the bash uses). Empty = fail-closed (the self-merge
    # check treats an empty WORKSPACE_REPO as no allowlist).
    self_merge_repos: str = ""
    self_merge_allowed_paths: str = ""
    wait_merge_auto_enabled_repos: str = ""

    # Timeout tiers (project-monitoring.sh:513-528)
    default_timeout: int = 900
    default_time_desc: str = "~10 minutes"
    assigned_issue_timeout: int = 1500
    assigned_issue_time_desc: str = "~20 minutes"
    # Greptile convergence adjudication (p-m.sh:507-511): no re-review wait.
    adjudication_timeout: int = 1500
    adjudication_time_desc: str = "~20 minutes"
    greptile_fix_timeout: int = 2700
    greptile_fix_time_desc: str = "~35 minutes"

    # Paths (workspace-relative defaults resolved by the CLI/loader)
    monitoring_rules_file: Path | None = None
    records_dir: Path | None = None  # None → per-run temp dir
    dispatch_ledger: Path | None = (
        None  # None → workspace/state/project-monitoring-dispatch.jsonl
    )
    wait_merge_gate_log: Path | None = (
        None  # None → workspace/state/pr-address-wait-and-merge/gates.jsonl
    )
    backend_quota_dir: Path | None = None  # None → workspace/state/backend-quota

    # Activity-gate state promotion dirs (project-monitoring.sh:234-235).
    # NOTE(parity): the /tmp/bob-* defaults match today's brain values so a
    # missing config file is behavior-identical; other agents override.
    state_dir: Path = Path("/tmp/bob-project-monitoring-state")
    pending_state_dir: Path = Path("/tmp/bob-project-monitoring-state-pending")

    # Slot lock (derive_lock_config; lib.sh:232-245). Same stem = same lock
    # files as the bash path, so bash and runloops slots for one slot key
    # serialize against each other during the step-5 A/B.
    lock_dir: Path = Path("/tmp")
    lock_stem: str = "bob-project-monitoring"
    lock_history: Path = Path("/tmp/gptme-lock-history.log")

    # Backend session-state roots (trajectory resolution; None → $HOME-derived)
    cc_projects_dir: Path | None = None
    cc_credentials_path: Path | None = None
    copilot_state_dir: Path | None = None
    codex_sessions_dir: Path | None = None
    gptme_log_root: Path | None = None

    # Ambient-harness env tagging (project-monitoring.sh:417-422). Empty =
    # set nothing; the brain config sets "BOB_AMBIENT_HARNESS".
    ambient_harness_env: str = ""

    # Explicit runner-environment contract (:mod:`gptme_runloops.runner_env`).
    # Empty = legacy inheritance of ``os.environ`` (default). A table must
    # declare ``mode``: ``legacy`` (explicit opt-out) or ``explicit`` (replace
    # the runner environment with the named contract). An unknown mode is a
    # configuration error, never a silent fallback.
    runner_env: dict[str, Any] = field(default_factory=dict)

    poll_budget_sec: int = 1800
    claim_ttl_minutes: int = 60

    # Route PR events to the session that owns the PR (:mod:`.pr_resume`).
    # "off" = always fresh; "shadow" = log the decision only; "on" = act, for
    # items whose types are all listed in ``pr_owner_event_types``.
    pr_owner_mode: str = "off"
    pr_owner_event_types: str = ""
    pr_owner_cache_ttl_sec: int = 300
    # 0 = only resume a cache-warm owner (no measured threshold).
    pr_owner_cold_max_context_tokens: int = 0
    # 0 = never message a running owner. Set only with the inbox hook installed.
    pr_owner_message_wait_sec: int = 0
    pr_owner_state_dir: Path | None = None  # None → workspace/state/pr-owner

    def resolved(self, name: str, default_rel: str) -> Path:
        value = getattr(self, name)
        if value is not None:
            return Path(value)
        return self.workspace / default_rel

    @property
    def resolved_pr_owner_state_dir(self) -> Path:
        return self.resolved("pr_owner_state_dir", "state/pr-owner")

    @property
    def resolved_dispatch_ledger(self) -> Path:
        return self.resolved(
            "dispatch_ledger", "state/project-monitoring-dispatch.jsonl"
        )

    @property
    def resolved_wait_merge_gate_log(self) -> Path:
        return self.resolved(
            "wait_merge_gate_log", "state/pr-address-wait-and-merge/gates.jsonl"
        )

    @property
    def resolved_backend_quota_dir(self) -> Path:
        return self.resolved("backend_quota_dir", "state/backend-quota")

    @property
    def resolved_monitoring_rules_file(self) -> Path:
        if self.monitoring_rules_file is not None:
            return Path(self.monitoring_rules_file)
        return self.workspace / "scripts/runs/github/monitoring-rules.md"

    @property
    def resolved_cc_projects_dir(self) -> Path:
        return Path(self.cc_projects_dir or (Path.home() / ".claude" / "projects"))

    @property
    def resolved_cc_credentials_path(self) -> Path:
        return Path(
            self.cc_credentials_path or (Path.home() / ".claude" / ".credentials.json")
        )

    @property
    def resolved_copilot_state_dir(self) -> Path:
        return Path(
            self.copilot_state_dir or (Path.home() / ".copilot" / "session-state")
        )

    @property
    def resolved_codex_sessions_dir(self) -> Path:
        return Path(self.codex_sessions_dir or (Path.home() / ".codex" / "sessions"))

    @property
    def resolved_gptme_log_root(self) -> Path:
        return Path(
            self.gptme_log_root
            or (Path.home() / "data" / "trajectories" / "gptme-runs")
        )

    def lifecycle_config(self) -> LifecycleConfig:
        return LifecycleConfig(
            primary_repo=self.primary_repo,
            greptile_repos_pattern=self.greptile_repos_pattern,
        )

    def prompt_params(self, item: RunItem) -> ItemPromptParams:
        return ItemPromptParams(
            repo=item.repo,
            number=item.number_str,
            workspace=str(self.workspace),
            detail=item.detail,
            all_numbers=item.all_numbers,
            author=self.author,
            agent_name=self.agent_name,
            operator_name=self.operator_name,
            twitter_handle=self.twitter_handle,
            forum_handle=self.forum_handle,
            peer_agents=self.peer_agents,
            agent_msg_policy_note=self.agent_msg_policy_note,
            poll_budget_sec=self.poll_budget_sec,
            source=str(item.raw.get("source") or ""),
        )


# --- Hooks (design §4.3: brain-side scripts + injected collaborators) ---


@dataclass
class RunItemHooks:
    """Injectable side-effect boundary.

    Command hooks (``Sequence[str]`` argv prefixes) wrap agent-side scripts;
    every one is optional-with-degradation matching the bash ``[ -f ]`` /
    ``[ -x ]`` guards — a missing hook skips that step. Callable hooks are
    the same collaborators the step-3 worker_records shims inject
    (``post_session``, ``make_record``, worker-result builders, latency
    recorder); the CLI assembles them by dynamic import with graceful
    degradation, mirroring the heredocs' import-failure semantics.
    """

    runner: Sequence[str] = ()
    merge_lifecycle_io: MergeLifecycleIO | None = None
    sysprompt_builder: Sequence[str] | None = None
    delivery_check: Sequence[str] | None = None
    wait_merge_gate: Sequence[str] | None = None
    wait_merge_helper: Sequence[str] | None = None
    arc_manager: Sequence[str] | None = None
    assigned_issue_ack: Sequence[str] | None = None
    claim_tool: Sequence[str] | None = None
    legacy_record_append: Sequence[str] | None = None
    # Post-run summary seam (# NOTE(step5) item 3): invoked once after the
    # item loop with env PM_ITEM_COUNT/PM_ITEM_SUCCESSES/PM_ITEM_FAILURES/
    # PM_RATE_LIMITED/PM_RECORDS_DIR/PM_START_COMMIT/PM_DURATION_SECONDS/
    # PM_BACKEND/PM_MODEL/PM_LANE.
    post_run: Sequence[str] | None = None

    git_pull: Callable[[], Any] | None = None
    self_merge_gate_available: bool = True
    greptile_helper_available: bool = True

    # In-process collaborators (worker_records injection points)
    post_session: Callable[..., Any] | None = None
    make_store: Callable[[Path], Any] | None = None
    make_record: Callable[..., Mapping[str, Any]] | None = None
    build_worker_result: Callable[..., dict[str, Any]] | None = None
    write_worker_result: Callable[[Path, Mapping[str, Any]], Any] | None = None
    load_worker_result: Callable[[Path], Mapping[str, Any] | None] | None = None
    append_latency_records: Callable[..., Any] | None = None
    upgrade_outcome: Callable[[dict[str, Any]], Any] | None = None
    capture_latency_context: Callable[..., Any] | None = None
    # ``(ref, ResumePolicy) -> RouteDecision``; None disables owner routing.
    resolve_pr_owner: Callable[[str, Any], Any] | None = None
    fetch_pr_snapshot: Callable[[str, int], dict[str, str]] | None = None

    # Subprocess seam (tests replace with a fake dispatcher)
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run


# --- Pure helpers ---

_SLUG_TRANS = str.maketrans("/# :", "----")


def item_slug(repo: str, number_str: str, index: int) -> str:
    """``printf '%s_%s_%s' repo number idx | tr '/# :' '----'`` (p-m.sh:590)."""
    return f"{repo}_{number_str}_{index}".translate(_SLUG_TRANS)


def derive_session_id(slug: str, run_salt: int | str) -> str:
    """UUID v5 with run-level salt (p-m.sh:592-597) — stable within a run,
    distinct across overlapping runs."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"monitor-{slug}-{run_salt}"))


def predict_cc_trajectory_path(
    projects_dir: Path, workspace: Path | str, session_id: str
) -> str:
    """The deterministic per-item CC trajectory path (p-m.sh:601-606).

    ``~/.claude/projects/-<workspace with / → ->/<session>.jsonl``.
    """
    ws = str(workspace)
    ws = ws.removeprefix("/").replace("/", "-")
    return str(projects_dir / f"-{ws}" / f"{session_id}.jsonl")


def timeout_tier(
    types: Sequence[str],
    has_greptile_fix: bool,
    config: RunItemConfig,
    *,
    instruction_kind: str | None = None,
    is_mention: bool = False,
) -> tuple[int, str]:
    """Complexity-based timeout tiers (p-m.sh:494-514); order matters:
    assigned_issue wins over adjudication, which wins over the greptile-fix
    tier.  Direct @mentions are floored at the assigned_issue tier so that a
    complex "please fix X" ask is not killed at 15 min (AW#1402 incident).

    Adjudication reads findings, classifies them, possibly fixes one blocking
    issue and posts a structured recommendation — it never waits on a Greptile
    re-review, so it takes the 1500s tier rather than the 2700s fix tier.
    Contributor reviews share that budget for investigation, tests and review
    submission; normalized mixed groups never perform repair or wait for re-review.

    ``instruction_kind`` lets callers route to the adjudication tier when the
    lifecycle decision drove the session to adjudication (Phase-A2 early
    exit on convergence, etc.) without modifying ``item.types``. Without
    that, backoff-spawned adjudication sessions would land on the 900s
    default tier because their item still classifies as ``greptile_needs_improvement``.
    """
    if "assigned_issue" in types:
        return config.assigned_issue_timeout, config.assigned_issue_time_desc
    if (
        "contributor_unreviewed" in types
        or "greptile_convergence_adjudication" in types
        or instruction_kind == "GREPTILE_CONVERGENCE"
    ):
        return config.adjudication_timeout, config.adjudication_time_desc
    if "reviewer_needs_fix" in types or ("pr_update" in types and has_greptile_fix):
        return config.greptile_fix_timeout, config.greptile_fix_time_desc
    # Direct @mentions need at least the assigned_issue budget — a 900s fast-lane
    # session was killed at ~14 min before completing (AW#1402, 2026-08-20).
    if is_mention:
        return config.assigned_issue_timeout, config.assigned_issue_time_desc
    return config.default_timeout, config.default_time_desc


def issue_coordination_key(
    types: Sequence[str], repo: str, number: int | str | None
) -> str | None:
    """``pm_issue_coordination_key_for_item`` (lib.sh:150-166).

    Only thread-mutating handoffs with a positive all-digits number get a
    ``github:REPO#NUM`` key; everything else returns ``None`` (master-CI
    synthetic run ids are excluded by type).
    """
    if not (
        {
            "assigned_issue",
            "contributor_ci_failure",
            "contributor_unreviewed",
            "pr_update",
        }
        & set(types)
    ):
        return None
    if not repo or number is None:
        return None
    s = str(number)
    if not _DIGITS_RE.fullmatch(s):
        return None
    if int(s) <= 0:
        return None
    return f"github:{repo}#{s}"


def derive_lock_paths(config: RunItemConfig, slot_key: str | None) -> tuple[Path, str]:
    """``derive_lock_config`` (lib.sh:232-245): per-slot lockfile when a slot
    key is present (run-item is always the detached role), else global."""
    if slot_key:
        safe = slot_key.translate(str.maketrans("/#:", "---"))
        return config.lock_dir / f"{config.lock_stem}-{safe}.lock", f"slot:{slot_key}"
    return config.lock_dir / f"{config.lock_stem}.lock", "global"


def resolve_cc_sub_suffix(credentials_path: Path) -> str:
    """Per-sub block-file suffix from the credentials symlink (worker.sh:168-169).

    ``readlink ~/.claude/.credentials.json | sed 's/.*\\.credentials\\.json\\.//'``
    → ``"<sub>-"`` when the symlink target carries a ``.credentials.json.<sub>``
    suffix, else ``""``.
    """
    try:
        target = os.readlink(credentials_path)
    except OSError:
        return ""
    marker = ".credentials.json."
    idx = target.rfind(marker)
    if idx < 0:
        # NOTE(parity): the bash sed leaves the input unchanged when the
        # pattern misses, making the "sub" the whole readlink output — but a
        # non-suffixed symlink target always contains ".credentials.json"
        # without the trailing dot, so in practice the bash produces the
        # basename-ish string only for exotic layouts. Treat no-marker as
        # no-suffix (the observable behavior for real layouts).
        return ""
    sub = target[idx + len(marker) :]
    return f"{sub}-" if sub else ""


def _default_profile_suffix() -> str:
    """Profile suffix when the credential symlink carries none.

    One account per container (2026-11-17): the live credentials are a regular
    file, so there is no ``.credentials.json.<sub>`` suffix to read. Writing the
    unscoped ``claude-code-rate-limited-until.txt`` made readers treat the block
    as fleet-global and parked every overflow profile (2026-11-30). Fall back to
    the configured container slot, matching ``cc-rate-limit-block-file.py``.
    """
    slot = (os.environ.get("BOB_SINGLE_SLOT_NAME") or "").strip() or "bob"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slot):
        slot = "bob"
    return f"{slot}-"


def write_rate_limit_block_file(
    quota_dir: Path,
    rate_limit_type: str,
    resets_at: str,
    sub_suffix: str,
    *,
    now: datetime | None = None,
) -> tuple[Path, str]:
    """Write the per-sub claude-code block file (worker.sh:159-185).

    ``seven_day_sonnet`` is model-scoped → separate ``...sonnet-rate-limited``
    file preserves opus access. A parseable epoch ``resets_at`` writes that
    time; otherwise +6 hours. Returns ``(path, human message)``.

    An empty ``sub_suffix`` never produces the unscoped fleet-global name: it
    resolves to the configured container slot (see ``_default_profile_suffix``).
    """
    now = now or datetime.now(timezone.utc)
    quota_dir.mkdir(parents=True, exist_ok=True)
    sub_suffix = sub_suffix or _default_profile_suffix()
    if rate_limit_type == "seven_day_sonnet":
        block_file = (
            quota_dir / f"claude-code-{sub_suffix}sonnet-rate-limited-until.txt"
        )
    else:
        block_file = quota_dir / f"claude-code-{sub_suffix}rate-limited-until.txt"
    epoch: int | None = None
    if resets_at and resets_at != "0":
        try:
            epoch = int(float(resets_at))
        except ValueError:
            epoch = None
    if epoch:
        until = datetime.fromtimestamp(epoch, tz=timezone.utc)
        block_file.write_text(_local_iso_seconds(until) + "\n", encoding="utf-8")
        human = until.strftime("%Y-%m-%d %H:%M UTC")
        msg = f"RATE LIMIT: wrote block file — blocked until {human}"
    else:
        until = now + timedelta(hours=6)
        block_file.write_text(_local_iso_seconds(until) + "\n", encoding="utf-8")
        msg = "RATE LIMIT: wrote block file — blocked 6h (reset time unknown)"
    return block_file, msg


# --- Slot lock (bash-parity flock; lib.sh:639-664) ---


class SlotLock:
    """Kernel flock on the exact bash lockfile path, with the bash history format.

    Deliberately NOT :class:`~gptme_runloops.utils.lock.RunLoopLock`: that
    class derives its own ``gptme-<name>.lock`` filename and history format,
    while the step-5 A/B needs bash and runloops slots for the same slot key
    to contend on the *same* ``/tmp/<stem>[-<slot>].lock`` file.
    """

    def __init__(self, lockfile: Path, scope: str, history: Path, backend: str):
        self.lockfile = lockfile
        self.scope = scope
        self.history = history
        self.backend = backend
        self._fd: int | None = None
        self._acquired_at = 0

    def acquire(self) -> bool:
        fd = os.open(self.lockfile, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        self._acquired_at = int(time.time())
        self._append_history(
            f"{self._acquired_at}|ACQUIRED|{os.getpid()}|project-monitoring|{self.backend}|"
        )
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        duration = int(time.time()) - self._acquired_at
        self._append_history(
            f"{int(time.time())}|RELEASED|{os.getpid()}|project-monitoring|{self.backend}|{duration}"
        )
        try:
            os.ftruncate(self._fd, 0)
        except OSError:
            pass
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None

    def _append_history(self, line: str) -> None:
        try:
            with self.history.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


# --- State promotion (lib.sh:611-631; p-m.sh:695-704) ---


# --- Dispatch cooldown / redelivery bookkeeping (lib.sh:928-1005) ---


def slot_safe_candidates(slot_key: str) -> list[str]:
    """Every filename spelling a ``.event`` marker for *slot_key* could have.

    The writers disagree, and the disagreement is load-bearing:

    - the dispatcher stamps with ``tr '/#:' '---'``
      (project-monitoring-dispatch.sh:563) — colons included;
    - bash's own rollback strips only ``/`` and ``#``
      (project-monitoring-lib.sh:985-986, and again at :1031-1032).

    So for any slot key containing a colon — every CI-check slot, e.g.
    ``ActivityWatch/aw-server-rust#master-ci:dependabot-auto-merge`` — bash's
    rollback computes a path the dispatcher never wrote, its ``rm -f``
    silently no-ops, and the item stays suppressed for the full 6h TTL. That
    is an upstream bug, not something to port faithfully.

    Rather than pick a side and risk being wrong for some key shape, clear
    every spelling. Unlinking a path that does not exist is free.
    """
    dispatcher = slot_key.translate(str.maketrans("/#:", "---")).replace(" ", "-")
    bash_rollback = slot_key.replace("/", "-").replace("#", "-")
    no_space = slot_key.translate(str.maketrans("/#:", "---"))
    seen: list[str] = []
    for candidate in (dispatcher, bash_rollback, no_space):
        if candidate and candidate not in seen:
            seen.append(candidate)
    return seen


def resolve_slot_key(config: RunItemConfig, item: RunItem, fallback: str = "") -> str:
    """The slot key for an item — bash's ``${3:-${PM_SLOT_KEY:-}}`` (lib.sh:958).

    The dispatcher exports ``PM_SLOT_KEY`` for the slot it launched, which is
    authoritative. Falling back to deriving it from the item keeps the
    rollback working when run outside a dispatched slot (tests, manual runs).
    """
    env_key = os.environ.get("PM_SLOT_KEY") or ""
    if env_key:
        return env_key
    if fallback:
        return fallback
    if not item.repo:
        return ""
    # derive_slot_key is typed `number: int | None`, but RunItem.number is
    # `int | str | None`. For master-CI items the number is unused (the key
    # comes from the check slug), so delegate; otherwise the key is a plain
    # interpolation that works for str numbers too — do it directly rather
    # than coerce a str to None and silently derive `#unknown`.
    if "master_ci_failure" in item.types:
        return derive_slot_key(item.repo, None, list(item.types), item.title)
    if item.number is None:
        return f"{item.repo}#unknown"
    return f"{item.repo}#{item.number}"


def resolve_cooldown_dir(config: RunItemConfig) -> Path | None:
    """The dispatch cooldown dir, or None when unset.

    bash treats an unset ``PM_DISPATCH_COOLDOWN_DIR`` as "nowhere durable to
    count" and fails *toward* redelivery (lib.sh:961-962, the
    ErikBjare/bob#1127 behavior). None here reproduces that.
    """
    raw = os.environ.get(DISPATCH_COOLDOWN_DIR_ENV)
    return Path(raw) if raw else None


def clear_slot_event_markers(config: RunItemConfig, slot_key: str) -> bool:
    """Delete a slot's ``.event``/``.event_logged`` fingerprints (lib.sh:983-989).

    The dispatcher stamps the fingerprint at LAUNCH. If the launch then
    delivers nothing, leaving the stamp suppresses the item for the 6h TTL —
    so a fresh human mention that arrives at the wrong moment is silently
    consumed and never answered. Clearing lets the next cycle re-evaluate;
    the 10-minute ``.ts`` cooldown still bounds re-dispatch churn.

    Returns True when a marker was actually removed.
    """
    cooldown = resolve_cooldown_dir(config)
    if not slot_key or cooldown is None:
        return False
    removed = False
    for stem in slot_safe_candidates(slot_key):
        for suffix in (".event", ".event_logged"):
            try:
                (cooldown / f"{stem}{suffix}").unlink()
                removed = True
            except OSError:
                pass
    return removed


def redelivery_attempts_file(
    config: RunItemConfig, repo: str, number: int | str | None
) -> Path | None:
    """bash ``_redelivery_attempts_file`` (lib.sh:934-939).

    MUST live in the dispatch cooldown dir under the bash filename, or the
    bash and runloops executors keep *separate* counters and an item gets up
    to 2x its redelivery budget while both paths serve traffic.
    """
    cooldown = resolve_cooldown_dir(config)
    if cooldown is None:
        return None
    return cooldown / f"redeliver-{str(repo).replace('/', '-')}-{number}.attempts"


def max_redelivery_attempts() -> int:
    """bash ``${PM_MAX_REDELIVERY_ATTEMPTS:-2}`` (lib.sh:959)."""
    try:
        return int(os.environ.get("PM_MAX_REDELIVERY_ATTEMPTS") or 2)
    except ValueError:
        return 2


def purge_pending_notif_state(
    config: RunItemConfig, repo: str, number: int | str | None
) -> int:
    """Delete this item's pending ``notif-*.map``/``.state`` (lib.sh:991-1004).

    Notification state is keyed by GitHub API id, not ``repo#number``, so a
    ``.map`` sidecar carries the association. Leaving these pending is NOT
    enough to roll back: ``promote_notification_states()`` promotes *every*
    pending ``notif-*.state`` at end of run, which would consume exactly what
    the rollback just claimed to preserve. They must be removed.

    Returns the number of ``.map`` files purged.
    """
    pending = config.pending_state_dir
    if not pending.is_dir():
        return 0
    target = f"{repo}#{number}"
    purged = 0
    for map_file in pending.glob("notif-*.map"):
        if not map_file.is_file():
            continue
        try:
            content = map_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        # bash matches the anchored regex ^repo#number$ against the file body.
        if content != target:
            continue
        for path in (map_file, map_file.with_suffix(".state")):
            try:
                path.unlink()
            except OSError:
                pass
        purged += 1
    return purged


def rollback_failed_delivery(
    config: RunItemConfig,
    repo: str,
    number: int | str | None,
    slot_key: str,
) -> bool:
    """Bound and apply a failed-delivery rollback.

    1. Count the attempt; past ``PM_MAX_REDELIVERY_ATTEMPTS`` reset the
       counter and return False, telling the caller to promote instead (this
       is what stops the re-dispatch treadmill on items where no reply is
       ever appropriate).
    2. Clear the slot's ``.event``/``.event_logged`` fingerprints so the item
       can re-enter after the dispatcher's normal ``.ts`` cooldown.
    3. Purge this item's pending ``notif-*`` state so the end-of-run blanket
       promotion cannot consume it.

    Returns True when the state was rolled back (caller must NOT promote),
    False when the redelivery cap was reached (caller SHOULD promote).
    """
    attempts_file = redelivery_attempts_file(config, repo, number)
    if attempts_file is not None:
        try:
            raw = attempts_file.read_text(encoding="utf-8").strip()
        except OSError:
            raw = ""
        attempts = int(raw) + 1 if raw.isdigit() else 1
        if attempts > max_redelivery_attempts():
            try:
                attempts_file.unlink()
            except OSError:
                pass
            return False
        try:
            attempts_file.parent.mkdir(parents=True, exist_ok=True)
            attempts_file.write_text(str(attempts), encoding="utf-8")
        except OSError:
            pass

    clear_slot_event_markers(config, slot_key)
    purge_pending_notif_state(config, repo, number)
    return True


def _mapped_notif_state_files(pending: Path, repo: str, number: int | str | None):
    """Yield ``(map_file, state_file)`` for pending notif state mapped to this item.

    Notification state is keyed by GitHub API id (``notif-<id>.state``); the
    ``.map`` sidecar written by ``activity-gate.sh`` carries the ``repo#number``
    association. This is the only way to attribute a notif state to an item.
    """
    if not pending.is_dir():
        return
    target = f"{repo}#{number}"
    for map_file in pending.glob("notif-*.map"):
        if not map_file.is_file():
            continue
        try:
            content = map_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if content == target:
            yield map_file, map_file.with_suffix(".state")


def promote_item_state(
    config: RunItemConfig,
    repo: str,
    number: int | str | None,
    *,
    reset_redelivery_counter: bool = True,
    include_master_ci: bool = False,
    include_issue: bool = True,
    include_pr: bool = True,
    include_notifications: bool = True,
) -> None:
    """Copy the item's pending activity-gate state files to the real state dir.

    Includes the item's *mapped* ``notif-*.state`` (via the ``.map`` sidecar):
    notification state is owned by the outcome of the worker that handled the
    item, not by whichever worker happens to finish next — see
    :func:`promote_notification_states`. A bounded notification retry may set
    ``reset_redelivery_counter=False`` while still promoting valid PR-side state.
    """
    import shutil

    # The item advanced, so any redelivery treadmill for it is over — restore
    # its full retry budget for a future, genuine delivery failure (lib.sh:915-919).
    # Done before the pending-dir guard so the reset is unconditional, as in bash.
    # bash promote_item_state resets the redelivery counter (lib.sh:928-929)
    # so a later genuine failure gets a full retry budget. Without this the
    # budget degrades monotonically until every failure promotes immediately.
    attempts_file = redelivery_attempts_file(config, repo, number)
    if reset_redelivery_counter and attempts_file is not None:
        try:
            attempts_file.unlink()
        except OSError:
            pass

    pending = config.pending_state_dir
    state = config.state_dir
    if not pending.is_dir():
        return
    state.mkdir(parents=True, exist_ok=True)
    repo_safe = str(repo).replace("/", "-")
    is_zero = str(number) == "0"
    if is_zero:
        # A number-0 item cannot own a mapped thread (the gate only writes a
        # `.map` for number > 0), so it promotes only the unmapped remainder —
        # the same rule as promote_notification_states(). Copying every
        # notif-*.state here would consume siblings' emitted-but-unhandled
        # threads through a side door. It cannot own repo-level master-CI
        # state either.
        patterns = []
        for f in pending.glob("notif-*.state"):
            if f.is_file() and not f.with_suffix(".map").is_file():
                shutil.copy(f, state / f.name)
    else:
        # Anchor the number: a bare ``pr-{number}*`` also matches PR #1234's
        # state when promoting #12, consuming another item's pending event.
        patterns = (
            [f"{repo_safe}-pr-{number}.state", f"{repo_safe}-pr-{number}-*.state"]
            if include_pr
            else []
        )
        if include_issue:
            patterns += [
                f"{repo_safe}-issue-{number}.state",
                f"{repo_safe}-issue-{number}-*.state",
            ]
        if include_master_ci:
            patterns.append(f"{repo_safe}-master-ci.state")
    for pattern in patterns:
        for f in pending.glob(pattern):
            if f.is_file():
                shutil.copy(f, state / f.name)
    if not is_zero and include_notifications:
        for map_file, state_file in _mapped_notif_state_files(pending, repo, number):
            for f in (map_file, state_file):
                if f.is_file():
                    shutil.copy(f, state / f.name)


def promote_carried_notification_states(
    config: RunItemConfig,
    item: RunItem,
) -> None:
    """Promote this worker's immutable notification watermarks monotonically.

    Parent monitoring cycles replace the shared pending directory while workers
    are still in flight. The carried snapshots remain owned by the dispatched
    item and therefore survive that reset. A per-notification sidecar lock makes
    the compare-and-write monotonic across workers finishing out of order.
    """
    if not item.notification_states:
        return
    config.state_dir.mkdir(parents=True, exist_ok=True)
    owner = f"{item.repo}#{item.number_str}"
    for snapshot in item.notification_states:
        notif_id = snapshot["id"]
        updated_at = snapshot["updated_at"]
        state_file = config.state_dir / f"notif-{notif_id}.state"
        with locked_state_file(state_file):
            try:
                current = state_file.read_text(encoding="utf-8").strip()
            except OSError:
                current = ""
            if current and current >= updated_at:
                continue
            atomic_write_text(state_file, updated_at)
            atomic_write_text(state_file.with_suffix(".map"), owner)


def promote_notification_states(config: RunItemConfig) -> None:
    """Promote pending notif state that no item owns, at end of run (p-m.sh:695-704).

    Notification state files use GitHub API ids, not repo#number, so the
    per-item promotion cannot find them by name; the gate writes a ``.map``
    sidecar (``repo#number``) for every thread it can attribute. Only the
    *unmapped* remainder is promoted here. A readable empty map is unmapped;
    an unreadable map remains pending because its ownership is unknown and
    promoting it could silently consume an unhandled notification.

    History: this used to promote EVERY pending ``notif-*.state`` under the
    assumption "sessions already ran for every emitted notification". That
    held when one monolithic session handled the whole sweep. With per-slot
    transient units it does not: the pending dir is shared, so a sibling
    worker finishing while another item sits emitted-but-skipped
    (``skipped_active`` / cooldown / recovery backoff) promoted that item's
    state too — and a worker that *timed out* promoted its own. Either way
    the gate never re-emitted the thread (it dedupes on ``updated_at``) and
    ``pm_dispatch_recovery`` was never consulted, because it only runs for
    emitted items. ActivityWatch/activitywatch#1402 (2026-08-20): an Erik
    @mention, one 900s worker killed at exit 124, then silence.

    Mapped state is promoted by :func:`promote_item_state` on the handling
    worker's success path and purged by :func:`purge_pending_notif_state` on
    its failure path, so the thread re-emits and the bounded recovery retry
    applies. Skipped items' pending state is simply left for the next sweep's
    ``rsync --delete`` to discard, so they re-emit and are re-evaluated.
    """
    import shutil

    pending = config.pending_state_dir
    if not pending.is_dir():
        return
    config.state_dir.mkdir(parents=True, exist_ok=True)
    for f in pending.glob("notif-*.state"):
        if not f.is_file():
            continue
        map_file = f.with_suffix(".map")
        if map_file.is_file():
            try:
                owner = map_file.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                continue  # unknown ownership: fail closed and retry next sweep
            if owner:
                continue  # owned by an item; its worker's outcome decides
        shutil.copy(f, config.state_dir / f.name)


# --- Trajectory resolution (worker.sh:196-300; design §4.4) ---


def snapshot_copilot_dirs(state_dir: Path) -> set[str] | None:
    """Snapshot session dirs; a missing root is an empty first-run baseline."""
    if not state_dir.exists():
        return set()
    if not state_dir.is_dir():
        return None
    return {p.name for p in state_dir.iterdir()}


def snapshot_codex_rollouts(sessions_dir: Path) -> set[str] | None:
    """Snapshot rollouts; a missing root is an empty first-run baseline."""
    if not sessions_dir.exists():
        return set()
    if not sessions_dir.is_dir():
        return None
    return {str(p) for p in sessions_dir.rglob("rollout-*.jsonl")}


def snapshot_cc_predicted(predicted: str) -> tuple[int, int] | None:
    """Pre-dispatch ``(mtime_ns, size)`` of the predicted CC JSONL, or None if missing."""
    if not predicted:
        return None
    path = Path(predicted)
    if not path.is_file():
        return None
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _cc_predicted_written_this_run(
    path: Path,
    started_epoch: int,
    cc_predicted_pre: tuple[int, int] | None,
    cc_snapshotted: bool,
) -> bool:
    """True when the predicted JSONL is this run's durable transcript.

    A pre-run snapshot (the copilot-style approach) distinguishes a leftover
    file from a same-second write. With a baseline present, an unchanged
    ``(mtime_ns, size)`` is stale while a mutation is this run's write — even
    when it lands in the start second, since a legitimate session may finish
    fast. Without a baseline the file surfaced after the snapshot, so require
    it to be newer than the run start: an older leftover that appeared in the
    window must not be recorded as this run's transcript. Without a snapshot
    at all, fall back to ``mtime > started_epoch``.
    """
    st = path.stat()
    if st.st_size <= CC_TRAJECTORY_MIN_BYTES:
        return False
    if cc_snapshotted:
        if cc_predicted_pre is None:
            return int(st.st_mtime) > started_epoch
        return (st.st_mtime_ns, st.st_size) != cc_predicted_pre
    return int(st.st_mtime) > started_epoch


def snapshot_gptme_trajectories(
    session_id: str, log_root: Path, *, tmp_dir: Path = Path("/tmp")
) -> dict[str, tuple[int, int]] | None:
    """Snapshot transcripts; unreadable evidence uses the conservative time guard."""
    try:
        paths = set(
            (log_root / f"gptme-logs-{session_id}").glob("*/conversation.jsonl")
        )
        ref = tmp_dir / f"gptme-traj-{session_id}.path"
        if ref.is_file():
            target = ref.read_text(encoding="utf-8", errors="replace").strip()
            if target:
                paths.add(Path(target))
        return {
            str(path.resolve()): (st.st_mtime_ns, st.st_size)
            for path in paths
            if path.is_file()
            for st in [path.stat()]
        }
    except OSError as exc:
        # A stale discovery artifact must not prevent the runner replacing it.
        # None means unknown, not an empty baseline that would admit leftovers.
        _log(f"WARN: could not snapshot gptme trajectories: {exc}")
        return None


def resolve_backend_trajectory(
    backend: str,
    session_id: str,
    *,
    predicted: str,
    started_epoch: int,
    copilot_state_dir: Path,
    codex_sessions_dir: Path,
    copilot_pre: set[str] | None,
    codex_pre: set[str] | None,
    tmp_dir: Path = Path("/tmp"),
    gptme_log_root: Path | None = None,
    cc_predicted_pre: tuple[int, int] | None = None,
    cc_snapshotted: bool = False,
    gptme_pre: dict[str, tuple[int, int]] | None = None,
) -> str:
    """Resolve the session's real trajectory after the runner returns.

    Behavior-identical to worker.sh:196-300 for all four backends; returns
    the (possibly unchanged) trajectory path string.
    """
    trajectory = predicted

    # Claude Code: the predicted ~/.claude/projects/<slug>/<session>.jsonl is the
    # canonical, durable transcript (the runner passes --session-id, so the name
    # is the proof). The tee'd /tmp stream log is only the fallback for the
    # nested/no-persistence stub case: preferring it recorded an ephemeral /tmp
    # path for every runloops PM session, which rots once /tmp is cleaned — the
    # same order the bash worker already uses (project-monitoring-worker.sh).
    #
    # Session ids are uuid5(slug, run_salt) with run_salt=int(time.time()), so a
    # leftover JSONL from a same-second retry can sit on disk. execute_plan
    # snapshots (mtime_ns, size) before the runner; an unchanged file is stale
    # even when its mtime is in this run's start second, while a file created
    # or mutated during the run is this run — including a legitimate session
    # that finishes in the same second. Callers that skip the snapshot fall
    # back to mtime > started_epoch (safe direction: stream log, not leftover).
    predicted_path = Path(predicted) if predicted else None
    cc_predicted_ok = (
        predicted_path is not None
        and predicted_path.is_file()
        and _cc_predicted_written_this_run(
            predicted_path, started_epoch, cc_predicted_pre, cc_snapshotted
        )
    )
    if backend == "claude-code" and cc_predicted_ok:
        _log(
            f"Found monitoring trajectory (JSONL by session id, {predicted_path.stat().st_size}B): {predicted}"  # type: ignore[union-attr]
        )
    elif backend == "claude-code" and session_id:
        ref = tmp_dir / f"cc-session-log-ref-{session_id}.txt"
        if ref.is_file():
            stream_log = ref.read_text(encoding="utf-8", errors="replace").strip()
            stream_path = Path(stream_log) if stream_log else None
            if (
                stream_path
                and stream_path.is_file()
                and stream_path.stat().st_size > CC_TRAJECTORY_MIN_BYTES
            ):
                trajectory = str(stream_path)
                _log(
                    f"Found monitoring trajectory (stream-json, {stream_path.stat().st_size}B): {trajectory}"
                )

    def gptme_written_this_run(path: Path) -> bool:
        st = path.stat()
        if gptme_pre is not None:
            previous = gptme_pre.get(str(path.resolve()))
            if previous is None:
                return st.st_mtime >= started_epoch
            return previous != (st.st_mtime_ns, st.st_size)
        # Callers without a snapshot retain the conservative time boundary.
        return int(st.st_mtime) > started_epoch

    if backend == "gptme" and not trajectory and session_id:
        ref = tmp_dir / f"gptme-traj-{session_id}.path"
        if ref.is_file():
            trajectory_text = ref.read_text(encoding="utf-8", errors="replace").strip()
            trajectory_path = Path(trajectory_text) if trajectory_text else None
            if (
                trajectory_path
                and trajectory_path.is_file()
                and gptme_written_this_run(trajectory_path)
            ):
                trajectory = str(trajectory_path)
                _log(
                    "Found monitoring trajectory "
                    f"(gptme, {trajectory_path.stat().st_size}B): {trajectory}"
                )
        # Fallback: sentinel missing (ephemeral /tmp cleaned, noop exit).
        # Search the durable gptme-runs directory for this session's
        # conversation.jsonl — the dir name is deterministic even though
        # the session-name subdir inside it is not.
        if not trajectory and gptme_log_root is not None:
            session_dir = gptme_log_root / f"gptme-logs-{session_id}"
            if session_dir.is_dir():
                # A same-second retry reuses the session directory. Compare
                # against the pre-run snapshot, just as for the reference
                # target above: unchanged leftovers are not this invocation.
                candidates = sorted(
                    (
                        p
                        for p in session_dir.glob("*/conversation.jsonl")
                        if p.is_file() and gptme_written_this_run(p)
                    ),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if candidates:
                    trajectory = str(candidates[0])
                    _log(
                        "Found monitoring trajectory (gptme durable fallback, "
                        f"{candidates[0].stat().st_size}B): {trajectory}"
                    )

    if backend == "grok-build" and not trajectory and session_id:
        ref = tmp_dir / f"grok-build-session-log-ref-{session_id}.txt"
        if ref.is_file():
            stream_log = ref.read_text(encoding="utf-8", errors="replace").strip()
            stream_path = Path(stream_log) if stream_log else None
            if (
                stream_path
                and stream_path.is_file()
                and stream_path.stat().st_size > GROK_TRAJECTORY_MIN_BYTES
            ):
                trajectory = str(stream_path)
                _log(
                    f"Found monitoring trajectory (grok-build, {stream_path.stat().st_size}B): {trajectory}"
                )
            try:
                ref.unlink()
            except OSError:
                pass

    if backend == "copilot-cli" and not trajectory and copilot_pre is not None:
        post = snapshot_copilot_dirs(copilot_state_dir) or set()
        best: Path | None = None
        best_mtime = -1
        for name in sorted(post - copilot_pre):
            candidate = copilot_state_dir / name / "events.jsonl"
            if not candidate.is_file():
                continue
            mtime = int(candidate.stat().st_mtime)
            if mtime >= started_epoch and mtime > best_mtime:
                best = candidate
                best_mtime = mtime
        if best is not None:
            trajectory = str(best)
            _log(
                f"Found monitoring trajectory (copilot, {best.stat().st_size}B): {trajectory}"
            )

    if backend == "codex" and not trajectory and codex_pre is not None:
        post = snapshot_codex_rollouts(codex_sessions_dir) or set()
        best = None
        best_mtime = -1
        for path_str in sorted(post - codex_pre):
            candidate = Path(path_str)
            if not candidate.is_file():
                continue
            mtime = int(candidate.stat().st_mtime)
            if mtime > best_mtime:
                best = candidate
                best_mtime = mtime
        if best is not None:
            trajectory = str(best)
            _log(
                f"Found monitoring trajectory (codex, {best.stat().st_size}B): {trajectory}"
            )

    return trajectory


# --- Plan (pure; design §4.5) ---


@dataclass(frozen=True)
class ArcInfo:
    arc_id: str
    hint: str
    sessions: int


@dataclass
class ItemPlan:
    """Everything decided before side effects, for one item."""

    index: int
    repo: str
    number: str
    title: str
    types: tuple[str, ...]
    skip_item: bool
    lifecycle_decisions: list[dict[str, Any]]
    dry_run_intents: list[str]
    instruction_kind: str | None
    prompt: str
    timeout: int
    time_desc: str
    backend: str
    model: str
    record_model: str
    slug: str
    session_id: str
    record_file: str
    trajectory_path: str
    claim_mode: str
    claim_key: str | None
    claim_agent: str | None
    ack_intent: bool
    arc_id: str | None
    runner_argv: list[str]
    runner_env: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "repo": self.repo,
            "number": self.number,
            "title": self.title,
            "types": list(self.types),
            "skip_item": self.skip_item,
            "lifecycle_decisions": self.lifecycle_decisions,
            "dry_run_intents": self.dry_run_intents,
            "instruction_kind": self.instruction_kind,
            "timeout": self.timeout,
            "time_desc": self.time_desc,
            "backend": self.backend,
            "model": self.model,
            "slug": self.slug,
            "session_id": self.session_id,
            "record_file": self.record_file,
            "trajectory_path": self.trajectory_path,
            "claim_mode": self.claim_mode,
            "claim_key": self.claim_key,
            "claim_agent": self.claim_agent,
            "ack_intent": self.ack_intent,
            "arc_id": self.arc_id,
            "runner_argv": self.runner_argv,
            "runner_env": sorted(self.runner_env),
            "prompt_chars": len(self.prompt),
            "prompt": self.prompt,
        }


@dataclass
class ExecutionPlan:
    """The full ``--dry-run`` output — the §5.1 static-parity surface."""

    workspace: str
    work_file: str
    lane: str
    dispatch_id: str
    slot_key: str
    backend: str
    model: str
    claim_mode: str
    lock_file: str
    lock_scope: str
    sysprompt_argv: list[str] | None
    items: list[ItemPlan] = field(default_factory=list)

    def to_json(self) -> str:
        payload = {
            "workspace": self.workspace,
            "work_file": self.work_file,
            "lane": self.lane,
            "dispatch_id": self.dispatch_id,
            "slot_key": self.slot_key,
            "backend": self.backend,
            "model": self.model,
            "claim_mode": self.claim_mode,
            "lock_file": self.lock_file,
            "lock_scope": self.lock_scope,
            "sysprompt_argv": self.sysprompt_argv,
            "items": [item.to_dict() for item in self.items],
        }
        return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)


def plan_item(
    item: RunItem,
    *,
    index: int,
    config: RunItemConfig,
    backend: str,
    model: str,
    monitoring_rules: str,
    lifecycle: LifecycleResult,
    arc: ArcInfo | None,
    run_salt: int | str,
    records_dir: str | Path,
    claim_mode: str = "acquire",
    runner: Sequence[str] = (),
    sysprompt_file: str = "",
    dry_run_intents: Sequence[str] = (),
) -> ItemPlan:
    """PURE: fold the item + observed lifecycle/arc state into an ItemPlan.

    Subsumes inventory rows 6-10: investigate instructions, main prompt
    skeleton, timeout tiers, uuid5 session id, mention constraint, claim key,
    record/trajectory paths, runner argv.
    """
    params = config.prompt_params(item)

    greptile_fix = ""
    instruction_kind = lifecycle.instructions.value if lifecycle.instructions else None
    if lifecycle.instructions is not None:
        greptile_fix = render_instruction(
            lifecycle.instructions, params.to_prompt_context()
        ).rstrip("\n")

    timeout, time_desc = timeout_tier(
        item.types,
        bool(greptile_fix),
        config,
        instruction_kind=instruction_kind,
        is_mention=is_direct_mention(item.detail) or is_erik_agent_message(item.detail),
    )

    mention = ""
    if is_direct_mention(item.detail):
        mention = render_mention_constraint(params)

    arc_context = ""
    if arc is not None:
        arc_context = render_arc_context(
            params, arc_id=arc.arc_id, arc_hint=arc.hint, arc_sessions=arc.sessions
        )

    claim_key = issue_coordination_key(item.types, item.repo, item.number)
    slug = item_slug(item.repo, item.number_str, index)
    session_id = derive_session_id(slug, run_salt)
    # The supervisor acquires the claim before launching the runner and retains
    # it through post-session processing. Neither the outer session nor the
    # runner child spans that lifetime. Use coordination's existing
    # *-preselect-PID contract: this process already exists at acquisition and
    # stays alive until _abandon_claim(), including when the runner has exited.
    claim_agent = f"project-monitoring-{backend or 'unknown'}-preselect-{os.getpid()}"
    # agent_msg has no github: claim_key, so plan.claim_agent stays None; the
    # in-prompt claim still needs this supervisor id interpolated now. Leaving
    # ``pm-agent-msg-$$`` for the LLM to expand uses a PID that dies immediately.
    params = replace(params, claim_agent=claim_agent)

    preheld_block = ""
    if claim_mode == "preheld" and claim_key:
        preheld_block = render_preheld_claim_block(claim_key)

    investigate = build_investigate(item.types, params)
    prompt = render_main_prompt(
        params,
        item_type=item.type_label or "+".join(item.types),
        title=item.title,
        investigate=investigate,
        monitoring_rules=monitoring_rules,
        time_desc=time_desc,
        greptile_fix_instructions=greptile_fix,
        arc_context=arc_context,
        mention_constraint=mention,
        preheld_block=preheld_block,
    )

    record_file = str(Path(records_dir) / f"{slug}.json")
    trajectory_path = ""
    if backend == "claude-code":
        trajectory_path = predict_cc_trajectory_path(
            config.resolved_cc_projects_dir, config.workspace, session_id
        )

    runner_argv = [
        *runner,
        "--backend",
        backend,
        "--no-lock",
        "--no-pull",
        "--no-grade",
        "--sysprompt-file",
        sysprompt_file,
        "--timeout",
        str(timeout),
    ]
    if model:
        runner_argv += ["--model", model]
    runner_argv.append(prompt)

    # Every backend shares the recorded id with launch receipts and nested
    # dispatchers; retain backend-specific aliases for trajectory discovery.
    # Occupancy uses a separate executor-scoped identity added by execute_plan.
    # Both spellings are written: the neutral AGENT_* protocol name is
    # canonical, BOB_* stays as the working legacy alias, and dual-writing
    # means an inherited neutral value cannot shadow the id assigned here.
    runner_env: dict[str, str] = {
        "AGENT_SESSION_ID": session_id,
        "BOB_SESSION_ID": session_id,
    }

    if backend == "claude-code":
        runner_env["CC_SESSION_ID"] = session_id
    elif backend == "grok-build":
        runner_env["GROK_BUILD_SESSION_ID"] = session_id

    return ItemPlan(
        index=index,
        repo=item.repo,
        number=item.number_str,
        title=item.title,
        types=item.types,
        skip_item=lifecycle.skip_item,
        lifecycle_decisions=[
            {
                "action": d.action.value,
                "reason": d.reason,
                "instructions": d.instructions.value if d.instructions else None,
            }
            for d in lifecycle.decisions
        ],
        dry_run_intents=list(dry_run_intents),
        instruction_kind=instruction_kind,
        prompt=prompt,
        timeout=timeout,
        time_desc=time_desc,
        backend=backend,
        model=model,
        record_model=model or "unknown",
        slug=slug,
        session_id=session_id,
        record_file=record_file,
        trajectory_path=trajectory_path,
        claim_mode=claim_mode,
        claim_key=claim_key,
        claim_agent=claim_agent if claim_key else None,
        ack_intent=(
            "assigned_issue" in item.types
            and "pending_reply_followup" not in item.detail
        ),
        arc_id=arc.arc_id if arc else None,
        runner_argv=runner_argv,
        runner_env=runner_env,
    )


# --- Dry-run lifecycle IO (reads pass through, writes become intents) ---


@dataclass
class DryRunMergeLifecycleIO:
    """Wraps a real IO: read-only calls pass through; mutations are recorded.

    ``self_merge`` optimistically returns True so the plan reflects the
    skip-session outcome an eligible gate verdict leads to in a real run.
    """

    inner: MergeLifecycleIO
    intents: list[str] = field(default_factory=list)

    def self_merge_check(self, repo: str, number: int | str) -> SelfMergeCheckResult:
        return self.inner.self_merge_check(repo, number)

    def self_merge(self, repo: str, number: int | str) -> bool:
        self.intents.append(f"would self-merge {repo}#{number}")
        return True

    def greptile_status(self, repo: str, number: int | str) -> str:
        return self.inner.greptile_status(repo, number)

    def convergence_verdict(self, repo: str, number: int | str) -> ConvergenceVerdict:
        # Read-only like greptile_status — safe to pass through in dry-run, and
        # passing through is what makes the dry run predict the real skip.
        return self.inner.convergence_verdict(repo, number)

    def trigger_review(self, repo: str, number: int | str) -> None:
        self.intents.append(f"would trigger Greptile review on {repo}#{number}")

    def promote_item_state(self, repo: str, number: int | str) -> None:
        self.intents.append(f"would promote item state for {repo}#{number}")


# --- Execution (I/O) ---


@dataclass
class RunItemOutcome:
    """Observed results of one executed item (input to run_post_session)."""

    exit_code: int
    duration_seconds: int
    started_epoch: int
    started_iso: str
    trajectory_path: str
    pr_before_json: str
    latency_context_json: str
    ack_result_json: str
    rate_limited: bool = False
    counted_failure: bool = False
    #: The harness could not start because its scoped lock was busy (75/76).
    #: No work ran, so post-session finalization must not consume item state.
    deferred: bool = False
    #: Exit 75/76 with evidence a session ran (gptme wrote a terminal error to
    #: its trajectory): a rate limit / auth failure, not a lock-busy defer.
    #: Same codes, opposite meaning — only this cause signal tells them apart.
    session_ran: bool = False
    #: Worker was hard-killed at its time budget (exit 124). Deliberately NOT a
    #: ``counted_failure`` — an infra timeout must not contaminate the quality
    #: signal — but it is emphatically not a success either, so it is tracked
    #: separately and subtracted from the ledger's ``successes``.
    timed_out: bool = False
    #: Why the worker died, when the cause is infrastructure rather than the
    #: work: ``cc_rate_limit`` (confirmed rejected rate_limit_event) or
    #: ``cc_auth`` (OAuth session expired / could not be refreshed). Recorded
    #: on the completed ledger row as ``infra_failure`` so
    #: ``pm_dispatch_recovery`` re-arms it for free instead of charging the
    #: retry budget (gptme/gptme#3531, 2026-08-17: three auth deaths in 50min
    #: burned the budget and each restart began from scratch).
    infra_failure: str | None = None


def _find_arc(
    item: RunItem, config: RunItemConfig, hooks: RunItemHooks
) -> ArcInfo | None:
    """``build_arc_context``'s arc lookup (lib.sh:82-113) via the arc_manager hook."""
    if hooks.arc_manager is None:
        return None
    upstream_id = f"github:{item.repo}#{item.number_str}"
    try:
        proc = hooks.run_cmd(
            [*hooks.arc_manager, "find", upstream_id],
            capture_output=True,
            text=True,
            cwd=str(config.workspace),
        )
        raw = (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        raw = ""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None
        arc_id = str(data.get("arc_id", "") or "")
        hint = str(data.get("next_step_hint", "") or "")
        sessions = len(data.get("sessions", []) or [])
    except (json.JSONDecodeError, TypeError):
        return None
    if not arc_id:
        # NOTE(parity): the bash keeps an empty-arc_id result (ARC_CONTEXT
        # renders with '' in the arc_manager write example); an arc find that
        # returns JSON without arc_id is a broken record — treat as no arc.
        return None
    _log(f"  Arc found for {upstream_id} ({sessions} sessions, hint: {hint[:60]}...)")
    return ArcInfo(arc_id=arc_id, hint=hint, sessions=sessions)


def _capture_latency_context(
    item: RunItem, config: RunItemConfig, hooks: RunItemHooks
) -> str:
    """p-m.sh:614-638 — capture latency context; any failure → ``"[]"``."""
    if hooks.capture_latency_context is None:
        return "[]"
    try:
        context = hooks.capture_latency_context(
            repo_root=Path(config.workspace), item=dict(item.raw)
        )
        return json.dumps(context, ensure_ascii=False)
    except Exception:
        return "[]"


def _run_assigned_issue_ack(
    item: RunItem,
    plan: ItemPlan,
    config: RunItemConfig,
    hooks: RunItemHooks,
    latency_context_json: str,
) -> str:
    """p-m.sh:645-665 — early ack for assigned issues; failures tolerated."""
    if not plan.ack_intent or hooks.assigned_issue_ack is None:
        return ""
    try:
        proc = hooks.run_cmd(
            [
                *hooks.assigned_issue_ack,
                "--repo-root",
                str(config.workspace),
                "--repo",
                item.repo,
                "--number",
                item.number_str,
                "--title",
                item.title,
                "--author",
                config.author,
                "--latency-context-json",
                latency_context_json,
            ],
            capture_output=True,
            text=True,
            cwd=str(config.workspace),
        )
        result = (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        result = ""
    if result:
        _log(f"Assigned-issue ack: {result}")
    return result


def _acquire_claim(plan: ItemPlan, config: RunItemConfig, hooks: RunItemHooks) -> bool:
    """``claim_project_monitoring_issue_work`` (lib.sh:168-188).

    Returns True when the item may proceed. ``preheld``/``none`` modes and
    non-claimable items always proceed; ``acquire`` mode runs the claim tool
    and treats ANY failure as denied (fail-closed, like the bash ``if``).
    """
    if plan.claim_mode != "acquire" or plan.claim_key is None:
        return True
    if hooks.claim_tool is None:
        _log(
            f"WARN: no claim tool configured — proceeding unclaimed for {plan.claim_key}"
        )
        return True
    try:
        proc = hooks.run_cmd(
            [
                *hooks.claim_tool,
                "work-claim",
                plan.claim_agent or "project-monitoring-unknown",
                plan.claim_key,
                "--ttl",
                str(config.claim_ttl_minutes),
            ],
            capture_output=True,
            text=True,
            cwd=str(config.workspace),
        )
        granted = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        granted = False
    if granted:
        _log(f"Claimed upstream issue work: {plan.claim_key}")
    else:
        _log(
            f"Skipping item {plan.index}: coordination claim denied for {plan.claim_key}"
        )
    return granted


def _abandon_claim(plan: ItemPlan, config: RunItemConfig, hooks: RunItemHooks) -> None:
    """``abandon_project_monitoring_issue_work_claim`` (lib.sh:190-201)."""
    if (
        plan.claim_mode != "acquire"
        or plan.claim_key is None
        or hooks.claim_tool is None
    ):
        return
    try:
        hooks.run_cmd(
            [
                *hooks.claim_tool,
                "work-abandon",
                plan.claim_agent or "project-monitoring-unknown",
                plan.claim_key,
            ],
            capture_output=True,
            text=True,
            cwd=str(config.workspace),
        )
    except (OSError, subprocess.SubprocessError):
        pass


def execute_plan(
    plan: ItemPlan,
    item: RunItem,
    config: RunItemConfig,
    hooks: RunItemHooks,
    *,
    ambient_env: dict[str, str] | None = None,
    runner_base_env: Mapping[str, str] | None = None,
    latency_context_json: str = "[]",
    ack_result_json: str = "",
) -> RunItemOutcome:
    """Run the session for one planned item (worker.sh:41-96 + 100-190).

    Executes the runner subprocess, interprets the exit code, parses a
    confirmed rate-limit rejection (writing the per-sub block file only on a
    confirmed *rejected* event — the 2026-06-14 401-misclassification guard),
    and resolves the backend trajectory.

    ``runner_base_env=None`` preserves the legacy merge of ``os.environ`` and
    ``ambient_env``. A supplied mapping (including an empty one) replaces both
    for the runner subprocess. Plan metadata is then overlaid, followed by the
    executor-owned occupancy identity. The supplied mapping is not mutated;
    callers must explicitly include needed credentials and execution settings.
    Other hooks and subprocesses are outside this runner-only boundary.

    ``latency_context_json`` / ``ack_result_json`` are captured by the caller
    BEFORE the coordination claim, preserving the bash ordering
    (p-m.sh:614-676: latency capture → ack → claim → worker).
    """
    started_epoch = int(time.time())
    started_iso = _local_iso_seconds(datetime.now())

    copilot_pre = None
    codex_pre = None
    cc_predicted_pre = None
    cc_snapshotted = False
    gptme_pre = None
    if plan.backend == "copilot-cli":
        copilot_pre = snapshot_copilot_dirs(config.resolved_copilot_state_dir)
    elif plan.backend == "codex":
        codex_pre = snapshot_codex_rollouts(config.resolved_codex_sessions_dir)
    elif plan.backend == "claude-code":
        cc_predicted_pre = snapshot_cc_predicted(plan.trajectory_path)
        cc_snapshotted = True
    elif plan.backend == "gptme":
        gptme_pre = snapshot_gptme_trajectories(
            plan.session_id, config.resolved_gptme_log_root
        )

    pr_before_json = ""
    if PR_OBSERVE_TYPES & set(item.types):
        try:
            # Captured via the shared helper so the before snapshot carries
            # the unresolved-thread count the after snapshot also collects —
            # a count on only one side is never compared.
            pr_before_json = capture_pr_snapshot_json(
                plan.repo,
                plan.number,
                cwd=str(config.workspace),
                runner=hooks.run_cmd,
            )
        except (OSError, subprocess.SubprocessError):
            pr_before_json = ""

    if runner_base_env is None:
        env = os.environ.copy()
        env.update(ambient_env or {})
    else:
        env = dict(runner_base_env)
    env.update(plan.runner_env)
    # The project-monitoring executor owns one item at a time. Give occupancy
    # one executor-scoped identity while preserving the per-item session id
    # (AGENT_SESSION_ID / BOB_SESSION_ID) used by trajectories and receipts.
    # Sequential items therefore refresh the same marker holder instead of
    # seeing a live foreign holder.
    env["BOB_AUTONOMOUS_AGENT_ID"] = f"project-monitoring-{os.getpid()}"
    env["BOB_SESSION_PID"] = str(os.getpid())
    exit_code = 0
    try:
        proc = hooks.run_cmd(
            plan.runner_argv,
            cwd=str(config.workspace),
            env=env,
            stdin=subprocess.DEVNULL,
        )
        exit_code = proc.returncode
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"WARN: runner invocation failed for item {plan.index}: {exc}")
        exit_code = 1

    duration = int(time.time()) - started_epoch

    # Resolve gptme evidence before interpreting ambiguous exit codes. The
    # /tmp pointer may be gone while a fresh durable trajectory still exists.
    # Other backends retain their inspection-before-resolution ordering below
    # (CC/grok inspection can consume their temporary log references).
    trajectory = plan.trajectory_path
    if plan.backend == "gptme":
        trajectory = resolve_backend_trajectory(
            plan.backend,
            plan.session_id,
            predicted=plan.trajectory_path,
            started_epoch=started_epoch,
            copilot_state_dir=config.resolved_copilot_state_dir,
            codex_sessions_dir=config.resolved_codex_sessions_dir,
            copilot_pre=copilot_pre,
            codex_pre=codex_pre,
            gptme_log_root=config.resolved_gptme_log_root,
            gptme_pre=gptme_pre,
        )

    rate_limited = False
    counted_failure = False
    deferred = False
    session_ran = False
    timed_out = False
    infra_failure: str | None = None
    # 75/76 are both the lock-busy defer codes AND gptme's rate-limit/auth
    # exits (EXIT_RATE_LIMIT / EXIT_AUTH_ERROR), visible since
    # gptme/gptme-contrib#2084 stopped `| tee` masking the status. A lock-busy
    # launch never starts gptme, so it leaves no trajectory; a throttled run
    # does. The trajectory's terminal error is the cause signal.
    if exit_code in (75, 76) and plan.backend == "gptme":
        infra_failure = _inspect_gptme_failure(plan, trajectory=trajectory)
        session_ran = infra_failure is not None
    if exit_code == 124:
        _log(
            f"WARN: Item {plan.index} timed out after {plan.timeout}s ({plan.time_desc})"
        )
        timed_out = True
    elif exit_code in (75, 76) and not session_ran:
        # 75/76 are the fleet's scoped-lock / lock-busy conventions (declared
        # SuccessExitStatus in project-monitoring-lib.sh): a transient defer,
        # not a failure. Mark it explicitly so callers skip consuming
        # post-session finalization (state promotion, delivery checks) while
        # still writing the lock-busy arc hint, and leave the item re-emittable.
        _log(f"Item {plan.index} lock-busy defer (exit {exit_code}) — not a failure")
        deferred = True
    elif exit_code != 0:
        _log(f"WARN: Item {plan.index} exited with code {exit_code}")
        counted_failure = True
        if plan.backend == "claude-code":
            rate_limited, infra_failure = _inspect_cc_failure(plan, config)
        elif plan.backend == "grok-build":
            # Must inspect BEFORE resolve_backend_trajectory deletes the ref.
            infra_failure = _inspect_grok_failure(plan)
        elif plan.backend == "gptme" and not session_ran:
            # (already inspected above when the exit was 75/76)
            infra_failure = _inspect_gptme_failure(plan, trajectory=trajectory)

    if not rate_limited and plan.backend != "gptme":
        trajectory = resolve_backend_trajectory(
            plan.backend,
            plan.session_id,
            predicted=plan.trajectory_path,
            started_epoch=started_epoch,
            copilot_state_dir=config.resolved_copilot_state_dir,
            codex_sessions_dir=config.resolved_codex_sessions_dir,
            copilot_pre=copilot_pre,
            codex_pre=codex_pre,
            gptme_log_root=config.resolved_gptme_log_root,
            cc_predicted_pre=cc_predicted_pre,
            cc_snapshotted=cc_snapshotted,
        )
    # NOTE(parity): the rate-limit branch deletes the CC stream log + ref
    # (worker.sh:186), so keep the predicted stub path in that case.

    return RunItemOutcome(
        exit_code=exit_code,
        duration_seconds=duration,
        started_epoch=started_epoch,
        started_iso=started_iso,
        trajectory_path=trajectory,
        pr_before_json=pr_before_json,
        latency_context_json=latency_context_json,
        ack_result_json=ack_result_json,
        rate_limited=rate_limited,
        counted_failure=counted_failure,
        deferred=deferred,
        session_ran=session_ran,
        timed_out=timed_out,
        infra_failure=infra_failure,
    )


#: Substrings in a CC stream log that mean the session died on credentials,
#: not on the work. Observed verbatim 2026-08-17 15:06/15:31/15:45 on
#: gptme/gptme#3531: ``Failed to authenticate: OAuth session expired and could
#: not be refreshed`` — three dispatches in 50 minutes, each charged to the
#: retry budget, the first one 35 turns into implementing the maintainer's ask.
CC_AUTH_FAILURE_MARKERS: tuple[str, ...] = (
    "OAuth session expired",
    "Failed to authenticate",
    "could not be refreshed",
    "disabled Claude subscription access",
)

INFRA_FAILURE_CC_RATE_LIMIT = "cc_rate_limit"
INFRA_FAILURE_CC_AUTH = "cc_auth"

# --- Non-CC backend infra failure detection ---
#
# CC has a structured stream-json log with rate_limit_event / result entries;
# other backends expose failure causes only in free-form text (their session log
# or trajectory).  The patterns below catch the known quota/auth/rate-limit
# shapes without being so broad they mislabel ordinary work errors.

#: Substrings indicating a quota / payment failure (HTTP 402 or balance-exhausted).
#: Observed 2026-09-03: "API error (status 402 Payment Required):
#: Grok Build usage balance exhausted" in the grok-build session log.
BACKEND_QUOTA_MARKERS: tuple[str, ...] = (
    "status 402",
    "Error code: 402",
    "Insufficient credits",
    "Payment Required",
    "usage balance exhausted",
    "balance exhausted",
    "quota exceeded",
    "out of credits",
    "insufficient_quota",
)

#: Substrings indicating an authentication failure (HTTP 401 / bad key).
#: ``auth_error`` is gptme's own terminal-error class name (exit 76,
#: ``EXIT_AUTH_ERROR``), written to ``conversation.jsonl`` as
#: ``error: auth_error`` by ``gptme.cli.main._write_terminal_error_to_log``.
#: The provider text uses ``Error code: 401`` rather than ``status 401``, so
#: the structured class name is the reliable signal on the gptme path.
BACKEND_AUTH_MARKERS: tuple[str, ...] = (
    "status 401",
    "Unauthorized",
    "invalid api key",
    "invalid_api_key",
    "authentication failed",
    "unauthenticated",
    # gptme's structured auth class: match the content prefix gptme writes
    # ("error: auth_error"), NOT the bare class name — same reasoning as
    # BACKEND_MODEL_UNAVAIL_MARKERS (bare names can appear in ordinary prose
    # and would grant a free re-arm to a genuine failure).
    "error: auth_error",
)

#: Substrings indicating a rate-limit rejection (HTTP 429 / too many requests).
BACKEND_RATE_LIMIT_MARKERS: tuple[str, ...] = (
    "status 429",
    "Too Many Requests",
    "rate limit",
    "rate_limit",
    "RateLimitError",
    "too many requests",
)

#: Substrings indicating the model/service was unreachable (HTTP 404/503).
#: gptme exits 77 (``EXIT_MODEL_UNAVAIL``) and records ``error: model_unavailable``
#: in the trajectory. Observed 2026-09-30: a PM slot died at 68s on
#: ``Error code: 404 - No endpoints found for deepseek/deepseek-v4.1-flash``;
#: without this marker the row carried ``infra_failure: null`` and burned the
#: retry budget as an ordinary failure instead of re-arming for free.
#:
#: Deliberately NOT the bare class name: classification is raw substring
#: matching over the trajectory tail, and a bare ``model_unavailable`` can
#: appear in ordinary prose (user/tool text). That false positive would grant
#: a free re-arm to a deterministic genuine failure, retrying forever. Both
#: markers are the structured forms gptme itself writes (content prefix and
#: the metadata field as it appears in the raw JSONL line — json.dumps only
#: escapes quotes inside string *values*, so ``"error_class": "..."`` is
#: stored plain).
BACKEND_MODEL_UNAVAIL_MARKERS: tuple[str, ...] = (
    "error: model_unavailable",
    '"error_class": "model_unavailable"',
)


def _parse_jsonl_records(text: str) -> list[dict] | None:
    """Return the JSON objects in a JSONL ``text`` tail, or ``None`` if it is not JSONL.

    A gptme trajectory is one JSON object per line. Callers read only the last
    few KiB, so the first line is usually a fragment cut mid-record; that
    leading fragment is tolerated (and dropped). Any later unparseable line
    means the text is a free-form log, not a trajectory.
    """
    lines = [line for line in text.split("\n") if line.strip()]
    if not lines:
        return None
    records: list[dict] = []
    for index, line in enumerate(lines):
        try:
            record = json.loads(line)
        except ValueError:
            if index == 0:
                continue
            return None
        if not isinstance(record, dict):
            return None
        records.append(record)
    return records or None


def _terminal_error_evidence(records: list[dict]) -> str:
    """Text from the trajectory records that are gptme's own terminal-error events.

    gptme writes one structured record when a session dies on a classified
    provider failure (``gptme/cli/main.py::_write_terminal_error_to_log``):
    ``role: "system"`` with ``metadata.error`` / ``metadata.error_class`` and an
    ``"error: <class>\\n<message>"`` content prefix. Legacy ``role: "error"``
    records carry the same evidence in ``content``.

    Tool output, user prompts and assistant prose are deliberately excluded: a
    failed shell command printing ``Authentication failed`` or source code
    defining ``RateLimitError`` is ordinary work failure, not provider infra.
    """
    parts: list[str] = []
    for record in records:
        metadata = record.get("metadata")
        error_class: str | None = None
        is_terminal = record.get("role") == "error"
        if record.get("role") == "system" and isinstance(metadata, dict):
            if metadata.get("error") is True:
                is_terminal = True
            candidate = metadata.get("error_class")
            if isinstance(candidate, str) and candidate:
                error_class = candidate
                is_terminal = True
        if not is_terminal:
            continue
        content = record.get("content")
        if isinstance(content, str) and content:
            parts.append(content)
        if error_class:
            parts.append(f"error: {error_class}")
    return "\n".join(parts)


def _classify_backend_error_text(text: str, backend: str) -> str | None:
    """Classify an infra error from backend log / trajectory text.

    Returns ``"<backend>_quota"``, ``"<backend>_auth"``, ``"<backend>_rate_limit"``,
    or ``"<backend>_model_unavailable"`` when a known infrastructure error is found;
    ``None`` when the text carries no recognisable infra signal.

    A structured JSONL trajectory (the gptme path) is classified only from
    gptme's own terminal-error records; ordinary tool output and prose in the
    same trajectory are not provider-failure evidence. Free-form text — the
    Grok Build session log and callers passing a raw message — keeps the marker
    scan.

    ``backend`` is the raw backend name (``"grok-build"``, ``"gptme"``);
    hyphens are replaced with underscores in the returned key so the result
    is valid as a JSONL field fragment.
    """
    if backend.replace("-", "_") == "gptme":
        records = _parse_jsonl_records(text)
        if records is not None:
            text = _terminal_error_evidence(records)
            if not text:
                return None
    return _classify_backend_error_markers(text, backend)


def _classify_backend_error_markers(text: str, backend: str) -> str | None:
    """Scan already-selected evidence without interpreting it as a trajectory."""
    lower = text.lower()
    backend_slug = backend.replace("-", "_")
    # Quota/payment takes priority (more specific than auth).
    if any(m.lower() in lower for m in BACKEND_QUOTA_MARKERS):
        return f"{backend_slug}_quota"
    if any(m.lower() in lower for m in BACKEND_AUTH_MARKERS):
        return f"{backend_slug}_auth"
    if any(m.lower() in lower for m in BACKEND_RATE_LIMIT_MARKERS):
        return f"{backend_slug}_rate_limit"
    if any(m.lower() in lower for m in BACKEND_MODEL_UNAVAIL_MARKERS):
        return f"{backend_slug}_model_unavailable"
    return None


def _inspect_grok_failure(
    plan: ItemPlan, *, tmp_dir: Path = Path("/tmp")
) -> str | None:
    """Read the grok-build session log and classify any infra failure.

    Must be called **before** :func:`resolve_backend_trajectory`, which
    deletes the ref file.  Returns an infra_failure key or ``None``.
    """
    if not plan.session_id:
        return None
    ref = tmp_dir / f"grok-build-session-log-ref-{plan.session_id}.txt"
    if not ref.is_file():
        return None
    log_path_str = ref.read_text(encoding="utf-8", errors="replace").strip()
    log_path = Path(log_path_str) if log_path_str else None
    if log_path is None or not log_path.is_file():
        return None
    try:
        # Read the last 4 KiB — quota/auth errors appear in the terminal
        # error message, which is always at the end of the session log.
        with log_path.open(encoding="utf-8", errors="replace") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            tail = fh.read(4096)
    except OSError:
        return None
    result = _classify_backend_error_text(tail, "grok_build")
    if result:
        _log(f"ERROR: Grok Build infra failure detected: {result}")
    return result


def _inspect_gptme_failure(
    plan: ItemPlan, *, trajectory: str | None = None, tmp_dir: Path = Path("/tmp")
) -> str | None:
    """Read the gptme trajectory and classify any infra failure.

    Prefer the caller's resolved trajectory, including the freshness-checked
    durable fallback. Without one, read ``gptme-traj-{session_id}.path`` for
    compatibility with standalone callers. An explicitly empty trajectory
    means resolution found no evidence; do not re-read a stale reference.
    Returns an infra_failure key or ``None``.
    """
    traj_str = trajectory
    if traj_str is None:
        if not plan.session_id:
            return None
        ref = tmp_dir / f"gptme-traj-{plan.session_id}.path"
        if not ref.is_file():
            return None
        traj_str = ref.read_text(encoding="utf-8", errors="replace").strip()
    traj_path = Path(traj_str) if traj_str else None
    if traj_path is None or not traj_path.is_file():
        return None
    try:
        with traj_path.open("rb") as fh:
            fh.seek(0, 2)
            start = max(0, fh.tell() - 4096)
            fh.seek(start)
            chunks = [fh.read()]
            # Expand back to a record boundary: provider error bodies can be
            # longer than 4 KiB, but their structured metadata must survive.
            while start:
                previous = max(0, start - 4096)
                fh.seek(previous)
                prefix = fh.read(start - previous)
                if b"\n" in prefix:
                    chunks.append(prefix.rsplit(b"\n", 1)[-1])
                    break
                chunks.append(prefix)
                start = previous
            tail = b"".join(reversed(chunks)).decode("utf-8", errors="replace")
    except OSError:
        return None
    # This input is known to be a trajectory, even when the entire tail is
    # one incomplete record. Never let an unparseable tool-output fragment
    # fall back to the free-form provider-error scan.
    records = _parse_jsonl_records(tail)
    evidence = _terminal_error_evidence(records or [])
    result = _classify_backend_error_markers(evidence, "gptme") if evidence else None
    if result:
        _log(f"ERROR: gptme infra failure detected: {result}")
    return result


def cc_stream_died_on_auth(text: str) -> bool:
    """True when the CC stream-json log *terminated* on an auth failure.

    Matches :data:`CC_AUTH_FAILURE_MARKERS` only against the terminal
    ``result`` event (the last ``{"type": "result", ...}`` line — its
    ``result`` text is what the CLI printed as the fatal error). No result
    event → False, conservatively: a log truncated by a hard kill whose last
    tool output happened to say "Failed to authenticate" (a git 401) must not
    relabel an ordinary failure as infra and hand it a free re-arm. Both
    observed auth deaths (gptme/gptme#3531, 2026-08-17 15:06/15:31) carried a
    ``result`` event with the marker in ``result``.
    """
    for raw in reversed(text.splitlines()):
        if not raw.strip():
            continue
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "result":
            continue
        blob = " ".join(
            str(ev.get(k) or "") for k in ("result", "error", "message", "subtype")
        )
        return any(marker in blob for marker in CC_AUTH_FAILURE_MARKERS)
    return False


def _handle_cc_rate_limit(
    plan: ItemPlan, config: RunItemConfig, *, tmp_dir: Path = Path("/tmp")
) -> bool:
    """Bool-only wrapper kept for callers/tests; see :func:`_inspect_cc_failure`."""
    rate_limited, _kind = _inspect_cc_failure(plan, config, tmp_dir=tmp_dir)
    return rate_limited


def _inspect_cc_failure(
    plan: ItemPlan, config: RunItemConfig, *, tmp_dir: Path = Path("/tmp")
) -> tuple[bool, str | None]:
    """worker.sh:107-189 — CC rate-limit detection on a failed session.

    Prefers the session-specific log ref (#543); requires a CONFIRMED
    *rejected* rate_limit_event before blocking (never a bare
    ``rateLimitType`` grep — a 401 stream mentions the field too).
    Removes the log + ref when the field was present at all, like the bash.

    Returns ``(rate_limited, infra_failure_kind)``. ``infra_failure_kind`` is
    :data:`INFRA_FAILURE_CC_RATE_LIMIT` on a confirmed rejection,
    :data:`INFRA_FAILURE_CC_AUTH` when the stream carries one of
    :data:`CC_AUTH_FAILURE_MARKERS` (no block file — the watchdog self-reauth
    is the recovery path, and the next dispatch may already succeed), else
    ``None``.
    """
    ref = tmp_dir / f"cc-session-log-ref-{plan.session_id}.txt"
    if not (plan.session_id and ref.is_file()):
        ref = tmp_dir / "cc-last-session-log.txt"
    if not ref.is_file():
        return False, None
    log_path_str = ref.read_text(encoding="utf-8", errors="replace").strip()
    log_path = Path(log_path_str) if log_path_str else None
    if log_path is None or not log_path.is_file():
        return False, None
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, None
    auth_failed = cc_stream_died_on_auth(text)
    if '"rateLimitType"' not in text:
        if auth_failed:
            _log("ERROR: Claude Code auth failure (OAuth expired) — infra, not work")
            return False, INFRA_FAILURE_CC_AUTH
        return False, None

    rejection = None
    try:
        rejection = parse_rate_limit_rejection(text.splitlines())
    except Exception:
        _log(
            "WARN: worker_records rate-limit parser failed (log parse) — "
            "treating as no confirmed rejection"
        )

    rate_limited = False
    if rejection is not None:
        _log("ERROR: Claude Code subscription rate-limited")
        rate_limited = True
        sub_suffix = resolve_cc_sub_suffix(config.resolved_cc_credentials_path)
        _, msg = write_rate_limit_block_file(
            config.resolved_backend_quota_dir,
            str(rejection.rate_limit_type),
            str(rejection.resets_at),
            sub_suffix,
        )
        sub = sub_suffix.rstrip("-") or "unknown"
        _log(f"{msg} (sub: {sub})")
    elif auth_failed:
        _log(
            "ERROR: Claude Code auth failure (OAuth expired) — infra, not work; "
            "not writing a rate-limit block file"
        )
    else:
        _log(
            "NOTE: log mentioned rateLimitType but no REJECTED rate_limit_event — "
            "not blocking (likely a 401/auth failure, not a rate limit)"
        )
    for p in (log_path, ref):
        try:
            p.unlink()
        except OSError:
            pass
    if rate_limited:
        return True, INFRA_FAILURE_CC_RATE_LIMIT
    if auth_failed:
        return False, INFRA_FAILURE_CC_AUTH
    return False, None


# --- Post-session bookkeeping (worker.sh:192-664; composes worker_records) ---


def _arc_continuation_messages(
    exit_code: int, types: Sequence[str], repo: str, number: str
) -> tuple[str, str]:
    """Progress delta and next-step hint for one item's arc update."""
    types_text = "\n".join(types)
    if exit_code == 124:
        return (
            f"project-monitoring timed out on {types_text} for {repo}#{number}",
            f"Re-run the monitoring lane for {repo}#{number} after "
            "checking the timeout cause.",
        )
    if exit_code in (75, 76):
        # 75/76 are the fleet's scoped-lock / lock-busy conventions
        # (declared SuccessExitStatus in project-monitoring-lib.sh), so the
        # slot never shows as failed. Recording them as "failed" writes a
        # misleading "inspect the failed run" hint that sends the next
        # session chasing a non-failure (observed on gptme-contrib#1692,
        # 2026-09-19).
        return (
            f"project-monitoring hit a lock-busy defer (exit {exit_code}) on "
            f"{types_text} for {repo}#{number}",
            f"Transient lock collision (exit {exit_code}) for {repo}#{number}; "
            "the dispatcher retries on its own — no investigation needed.",
        )
    if exit_code != 0:
        return (
            f"project-monitoring failed on {types_text} for {repo}#{number}",
            f"Inspect the failed monitoring run for {repo}#{number} "
            "and retry once the cause is clear.",
        )
    return (
        f"project-monitoring handled {types_text} for {repo}#{number}",
        f"Review the latest monitoring result for {repo}#{number} "
        "and continue from there.",
    )


def _update_arc_continuation(
    plan: ItemPlan,
    item: RunItem,
    exit_code: int,
    config: RunItemConfig,
    hooks: RunItemHooks,
) -> None:
    """Write the arc progress/hint for this item. Non-fatal; no auto-close."""
    if not plan.arc_id or hooks.arc_manager is None:
        return
    progress, hint = _arc_continuation_messages(
        exit_code, item.types, plan.repo, plan.number
    )
    try:
        hooks.run_cmd(
            [
                *hooks.arc_manager,
                "update",
                plan.arc_id,
                "--session-id",
                plan.session_id,
                "--progress-delta",
                progress,
                "--next-step-hint",
                hint,
                "--owner-lane",
                "pm-react",
            ],
            capture_output=True,
            text=True,
            cwd=str(config.workspace),
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _exit_severity(code: int) -> int:
    """Rank a worker exit so a later timeout/failure can override a lock-busy.

    0 success < 1 lock-busy defer (75/76) < 2 timeout (124) < 3 failure.
    ``overall_exit`` used to keep the first non-zero code, so a 75/76 defer
    before a 124 timeout made ``derive_dispatch_outcome`` report ``deferred``
    and hide the timeout.
    """
    if code == 0:
        return 0
    if code in (75, 76):
        return 1
    if code == 124:
        return 2
    return 3


def run_post_session(
    plan: ItemPlan,
    item: RunItem,
    outcome: RunItemOutcome,
    config: RunItemConfig,
    hooks: RunItemHooks,
) -> str:
    """One Python composition of the six worker.sh heredoc shims, in order.

    Every step is non-fatal (WARN + continue), matching the bash ``|| true``
    tolerance — EXCEPT delivery-extraction total death, which records the
    delivery outcome as ``failed`` (never ``handled``; the step-3 divergence,
    kept).

    Returns the observable-effect signal for this item (``observed`` /
    ``none`` / ``unknown``) — see :func:`derive_effect_signal`.
    """
    record_file = Path(plan.record_file)
    exit_code = outcome.exit_code
    duration = outcome.duration_seconds

    # 1. Primary record write; legacy fallback on any failure (worker.sh:303-377)
    try:
        if hooks.post_session is None or hooks.make_store is None:
            raise RuntimeError("post_session collaborators unavailable")
        write_post_session_record(
            record_file,
            harness=plan.backend,
            model=plan.record_model,
            session_id=plan.session_id,
            exit_code=exit_code,
            duration_seconds=duration,
            item_timeout=plan.timeout,
            trajectory_path=outcome.trajectory_path,
            post_session=hooks.post_session,
            make_store=hooks.make_store,
            session_ran=outcome.session_ran,
        )
    except Exception:
        _log(f"WARN: post_session failed for item {plan.index}, using legacy fallback")
        outcome_str = fallback_outcome(exit_code, session_ran=outcome.session_ran)
        if hooks.legacy_record_append is not None:
            try:
                hooks.run_cmd(
                    [
                        *hooks.legacy_record_append,
                        "append",
                        "--harness",
                        plan.backend,
                        "--model",
                        plan.record_model,
                        "--run-type",
                        "monitoring",
                        "--category",
                        "pm-react",
                        "--outcome",
                        outcome_str,
                        "--duration",
                        str(duration),
                    ],
                    capture_output=True,
                    text=True,
                    cwd=str(config.workspace),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if hooks.make_record is None:
                raise RuntimeError("make_record collaborator unavailable")
            write_fallback_session_record(
                record_file,
                harness=plan.backend,
                model=plan.record_model,
                outcome=outcome_str,
                session_id=plan.session_id,
                exit_code=exit_code,
                duration_seconds=duration,
                item_timeout=plan.timeout,
                trajectory_path=outcome.trajectory_path,
                make_record=hooks.make_record,
            )
        except Exception:
            _log(
                "WARN: worker_records fallback session-record write step failed "
                f"for {plan.repo}#{plan.number}"
            )

    is_pr_item = bool(PR_STATE_TYPES & set(item.types))
    is_pr_observe_item = bool(PR_OBSERVE_TYPES & set(item.types))
    review_only = "contributor_unreviewed" in item.types

    # 2. PR-state diff (worker.sh:379-408)
    # Review-only sessions cannot author branch changes. Do not attribute the
    # contributor's concurrent push/merge as our deliverable or upgrade outcome.
    if is_pr_observe_item and not review_only:
        try:
            update_record_pr_state(
                record_file,
                repo=plan.repo,
                number=int(plan.number),
                before_json=outcome.pr_before_json,
                cwd=str(config.workspace),
                fetch=hooks.fetch_pr_snapshot,
                upgrade_outcome=hooks.upgrade_outcome,
            )
        except Exception:
            _log(
                f"WARN: worker_records PR-state diff step failed for {plan.repo}#{plan.number}"
            )

    # 3. Worker-result manifest (worker.sh:410-438)
    try:
        if (
            hooks.build_worker_result is None
            or hooks.write_worker_result is None
            or hooks.load_worker_result is None
        ):
            raise RuntimeError("worker-result collaborators unavailable")
        write_worker_result_manifest(
            record_file,
            repo=plan.repo,
            number=int(plan.number),
            session_id=plan.session_id,
            exit_code=exit_code,
            duration_seconds=duration,
            model=plan.record_model,
            item_types=list(item.types),
            build_worker_result=hooks.build_worker_result,
            write_worker_result=hooks.write_worker_result,
            load_worker_result=hooks.load_worker_result,
        )
    except Exception:
        _log(
            f"WARN: worker_records worker-result manifest step failed for {plan.repo}#{plan.number}"
        )

    # 4. Delivery post-condition (worker.sh:440-515)
    # NOTE: "handled" is the permissive DEFAULT, not an observation — it is
    # what the outcome stays at when no delivery check runs at all. Only a
    # check that actually ran produces evidence, so the effect signal is fed
    # `delivery_outcome` solely when `delivery_verified` is True. Treating the
    # default as evidence of effect would re-create the exact lie this whole
    # mechanism exists to prevent.
    delivery_outcome = "handled"
    delivery_verified = False  # True only when the check exited 0 with parseable output
    needs_fallback = "false"
    fallback_posted = "false"
    if (
        item.repo
        and item.number is not None
        # 0 is a sentinel for items with no real GitHub thread. Compared via
        # `number_str` because `number` is an `int | str | None` union taken
        # verbatim from the grouped JSON (`from_grouped_json`) — a sentinel
        # arriving as the string "0" must be excluded exactly as the int is,
        # or the check queries `issues/0/comments`, 404s, and reports
        # `orphan_no_delivery`, re-creating the re-dispatch loop this gates.
        and item.number_str != "0"
        and hooks.delivery_check is not None
        and THREAD_DELIVERABLE_TYPES & set(item.types)
        # A pure merge_ready item's deliverable is the MERGE, not a comment —
        # the reply post-condition does not apply. Running it anyway caused
        # both halves of the gptme/gptme#3531 spam: --post-fallback-reply
        # posted "Automated placeholder" comments for silent merges, and
        # orphan_no_delivery rolled the item back into the queue. Skipping
        # leaves delivery_verified False, so the effect signal (step 9) grades
        # purely on the PR-state diff and pm_dispatch_recovery owns retries.
        and set(item.types) != {"merge_ready"}
    ):
        try:
            try:
                proc = hooks.run_cmd(
                    [
                        *hooks.delivery_check,
                        "--repo",
                        plan.repo,
                        "--number",
                        plan.number,
                        "--since",
                        outcome.started_iso,
                        "--require-thread-reply",
                        # `--require-thread-reply` reads issues/{n}/comments,
                        # which contains no inline review replies at all — so a
                        # worker that posted one "fixed it" comment and left
                        # every finding thread open scored `handled` while the
                        # merge gate (which counts unresolved threads) still
                        # blocked the PR. Unconditional here because the strict
                        # check is self-scoping: it only tightens when our
                        # reviewer actually has open findings on the item, and
                        # is a no-op otherwise.
                        "--require-inline-thread-reply",
                        "--post-fallback-reply",
                        "--session-id",
                        plan.session_id,
                    ],
                    capture_output=True,
                    text=True,
                    cwd=str(config.workspace),
                )
                check_succeeded = proc.returncode == 0
                if check_succeeded:
                    raw = proc.stdout
                else:
                    raw = '{"outcome":"handled"}'
            except (OSError, subprocess.SubprocessError):
                check_succeeded = False
                raw = '{"outcome":"handled"}'
            raw_outcome = extract_delivery_field(raw, "outcome")
            delivery_outcome = normalize_delivery_outcome(raw_outcome)
            needs_fallback = re.sub(
                r"[ \t\n\r\f\v]+",
                "",
                extract_delivery_field(raw, "needs_fallback_reply"),
            )
            fallback_posted = re.sub(
                r"[ \t\n\r\f\v]+",
                "",
                extract_delivery_field(raw, "fallback_reply_posted"),
            )
            # normalize_delivery_outcome deliberately maps malformed/unknown
            # values to the permissive "handled" default. That is safe for
            # compatibility, but it is not evidence that delivery was observed.
            delivery_verified = (
                check_succeeded and raw_outcome.strip() in KNOWN_DELIVERY_OUTCOMES
            )
        except Exception:
            # NOTE(divergence, kept from step 3): total extractor death fails
            # LOUD as outcome "failed" (never "handled") so a broken delivery
            # path surfaces in the latency ledger.
            _log(
                "WARN: delivery-field extraction failed entirely — recording "
                "delivery outcome 'failed' (not 'handled')"
            )
            delivery_outcome = "failed"
            needs_fallback = "false"
            fallback_posted = "false"
        if delivery_outcome == "orphan_no_delivery":
            _log(
                f"WARN: PM delivery post-condition FAILED — {plan.repo}#{plan.number}: "
                "session exited without a thread reply"
            )

    latency_outcome = compute_latency_outcome(
        delivery_outcome,
        exit_code,
        needs_fallback_reply=needs_fallback,
        fallback_reply_posted=fallback_posted,
    )

    # 5. Latency-ledger append (worker.sh:526-550)
    # The original payload can contain suppressed mentions/notifications. A
    # review-only exit provides no handling receipt for those events.
    if not review_only:
        try:
            if hooks.append_latency_records is None:
                raise RuntimeError("append_latency_records collaborator unavailable")
            append_worker_latency_records(
                repo_root=config.workspace,
                item_json=item.raw_line
                or json.dumps(dict(item.raw), ensure_ascii=False),
                latency_context_json=outcome.latency_context_json,
                ack_result_json=outcome.ack_result_json,
                handled_at=outcome.started_iso,
                session_id=plan.session_id,
                outcome=latency_outcome,
                append_latency_records=hooks.append_latency_records,
            )
        except Exception:
            _log(
                f"WARN: worker_records latency-ledger append step failed for {plan.repo}#{plan.number}"
            )

    # 6. Wait-and-merge gate (worker.sh:552-616)
    if is_pr_item and exit_code == 0 and hooks.wait_merge_gate is not None:
        auto_repos = [r for r in config.wait_merge_auto_enabled_repos.split() if r]
        gate_args = [
            *hooks.wait_merge_gate,
            "--repo",
            plan.repo,
            "--pr",
            plan.number,
            "--record",
            str(record_file),
            "--session-start",
            outcome.started_iso,
        ]
        for repo_word in auto_repos:
            gate_args += ["--auto-enabled-repo", repo_word]
        gate_json = ""
        gate_status = 0
        try:
            proc = hooks.run_cmd(
                gate_args, capture_output=True, text=True, cwd=str(config.workspace)
            )
            gate_json = proc.stdout or ""
            gate_status = proc.returncode
        except (OSError, subprocess.SubprocessError):
            gate_status = 2
        try:
            entry = build_wait_merge_gate_entry(
                gate_json,
                timestamp=_now_utc_iso(),
                repo=plan.repo,
                pr_number=int(plan.number),
                item_types=list(item.types),
                session_id=plan.session_id,
                session_start=outcome.started_iso,
                gate_exit_code=gate_status,
            )
            append_wait_merge_gate_log(config.resolved_wait_merge_gate_log, entry)
        except Exception:
            _log(
                f"WARN: worker_records wait-and-merge gate log step failed for {plan.repo}#{plan.number}"
            )
        if gate_status == 0:
            _log(f"Auto wait-and-merge gate passed: {gate_json}")
            if hooks.wait_merge_helper is not None:
                helper_env = os.environ.copy()
                helper_env.update(
                    {
                        "WORKSPACE_REPO": config.self_merge_repos,
                        "SELF_MERGE_ALLOWED_PATHS": config.self_merge_allowed_paths,
                        "PR_ADDRESS_TRIGGER": "auto-monitoring",
                    }
                )
                helper_exit = 0
                try:
                    proc = hooks.run_cmd(
                        [*hooks.wait_merge_helper, "--repo", plan.repo, plan.number],
                        cwd=str(config.workspace),
                        env=helper_env,
                    )
                    helper_exit = proc.returncode
                except (OSError, subprocess.SubprocessError):
                    helper_exit = 1
                if helper_exit in (2, 3):
                    _log(
                        f"Auto wait-and-merge helper exited {helper_exit}; leaving "
                        "follow-up to the next monitoring cycle."
                    )
                elif helper_exit != 0:
                    _log(
                        f"WARN: auto wait-and-merge helper exited {helper_exit} "
                        f"for {plan.repo}#{plan.number}"
                    )
        elif gate_status == 2:
            _log(
                f"WARN: auto wait-and-merge gate lookup failed for "
                f"{plan.repo}#{plan.number}: {gate_json}"
            )

    # 7. Arc continuation record + auto-close (worker.sh:618-659)
    if plan.arc_id and hooks.arc_manager is not None:
        # A 75/76 that reached post-session with session evidence is a
        # throttle/auth failure; don't let the arc hint call it a lock collision.
        _update_arc_continuation(
            plan,
            item,
            1 if outcome.session_ran and exit_code in (75, 76) else exit_code,
            config,
            hooks,
        )

        pr_state_after = ""
        if record_file.is_file():
            pr_state_after = read_record_pr_state_after(record_file)
        if (
            not pr_state_after and item.repo and item.number is not None
            # No THREAD_DELIVERABLE_TYPES filter here: arc auto-close must run
            # for any item type that carries an arc_id and a plausible PR number.
            # For non-PR numbers (workflow run ids, synthesized 0 for
            # agent_msg_reply) `gh pr view` fails naturally and pr_state_after
            # stays empty — no type filter needed.
        ):
            try:
                proc = hooks.run_cmd(
                    [
                        "gh",
                        "pr",
                        "view",
                        plan.number,
                        "--repo",
                        plan.repo,
                        "--json",
                        "state",
                        "--jq",
                        ".state",
                    ],
                    capture_output=True,
                    text=True,
                    cwd=str(config.workspace),
                )
                if proc.returncode == 0:
                    pr_state_after = (proc.stdout or "").strip().upper()
            except (OSError, subprocess.SubprocessError):
                pass
        if pr_state_after == "MERGED":
            _log(
                f"  PR {plan.repo}#{plan.number} is MERGED — auto-closing arc {plan.arc_id}"
            )
            try:
                hooks.run_cmd(
                    [*hooks.arc_manager, "close", plan.arc_id],
                    capture_output=True,
                    text=True,
                    cwd=str(config.workspace),
                )
            except (OSError, subprocess.SubprocessError):
                pass

    # 8. State promotion (worker.sh:661-676)
    # If delivery failed (orphan_no_delivery), roll back so the item re-enters
    # the dispatch queue next cycle — capped by PM_MAX_REDELIVERY_ATTEMPTS.
    #
    # NOTE(history): the first port of this did only *part* of the rollback —
    # it counted attempts and skipped promote_item_state, but left the slot's
    # .event fingerprint stamped and left pending notif-* state in place. Both
    # omissions independently defeat the rollback: the fingerprint suppresses
    # the item for 6h, and promote_notification_states() at end of run promotes
    # every pending notif-*.state, consuming exactly what was "rolled back".
    # The result was a fix that passed its tests and changed nothing. Keep all
    # three effects together in rollback_failed_delivery().
    if "contributor_unreviewed" in item.types:
        # Review-only normalization suppresses co-grouped PR/notification work.
        # A submitted review does not handle that work: leave both pending and
        # carried watermarks unconsumed so the gate can emit it again.
        pass
    elif delivery_verified and fallback_posted == "true":
        # The checker posted the owed reply even if the worker/check outcome
        # still says orphan. Do not queue another reply through the orphan cap.
        promote_item_state(
            config,
            item.repo,
            item.number,
            include_master_ci="master_ci_failure" in item.types,
        )
        promote_carried_notification_states(config, item)
    elif (
        exit_code != 0
        and hooks.delivery_check is not None
        and THREAD_DELIVERABLE_TYPES & set(item.types)
        and set(item.types) != {"merge_ready"}
        and not (delivery_verified and delivery_outcome == "handled")
        and not (delivery_verified and fallback_posted == "true")
    ):
        # Execution failure is not a no-reply disposition. Dispatch recovery
        # owns its bounded retries/escalation; the delivery cap must not consume
        # an unanswered human event, including an immutable carried watermark.
        clear_slot_event_markers(config, resolve_slot_key(config, item))
        purge_pending_notif_state(config, item.repo, item.number)
        # PR/master-CI observations remain valid independently of a reply;
        # an unanswered issue assignment's activity watermark does not.
        promote_item_state(
            config,
            item.repo,
            item.number,
            reset_redelivery_counter=False,
            include_master_ci="master_ci_failure" in item.types,
            include_issue=False,
            include_pr=delivery_outcome != "orphan_no_delivery",
            include_notifications=False,
        )
        _log(
            f"WARN: failed execution without verified delivery for {item.repo}#{item.number} "
            f"(exit {exit_code}); leaving notification unhandled for dispatch recovery"
        )
    elif delivery_outcome == "orphan_no_delivery":
        rollback_slot_key = resolve_slot_key(config, item)
        if rollback_failed_delivery(config, item.repo, item.number, rollback_slot_key):
            _log(
                "WARN: PM delivery post-condition FAILED — rolled back state, "
                f"event marker, and pending notif state for {plan.repo}#{plan.number} "
                "(item re-enters the dispatch queue next cycle)"
            )
        else:
            _log(
                f"WARN: PM redelivery cap reached for {item.repo}#{item.number} — "
                "promoting state to end re-dispatch churn (no reply is likely correct here)"
            )
            promote_item_state(
                config,
                item.repo,
                item.number,
                include_master_ci="master_ci_failure" in item.types,
            )
            promote_carried_notification_states(config, item)
    elif (
        hooks.delivery_check is not None
        and resolve_cooldown_dir(config) is not None
        and item.repo
        and item.number is not None
        and item.number_str != "0"
        and THREAD_DELIVERABLE_TYPES & set(item.types)
        and set(item.types) != {"merge_ready"}
        and not (delivery_verified and delivery_outcome == "handled")
    ):
        # The delivery check did not verify a reply. Count this through the
        # same bounded rollback as orphan_no_delivery so a permanently broken
        # check cannot re-emit this thread forever. Clear the launch marker so
        # the item can re-enter after the dispatcher's normal .ts cooldown;
        # leaving it stamped suppresses a genuinely unanswered mention for the
        # full event TTL. PR-side state is still valid and promotes on every
        # pass; only mapped notification state is purged while the retry budget
        # remains.
        #
        # PM_DISPATCH_COOLDOWN_DIR guard: we only enter this branch when a
        # durable attempts counter is available. Without it, redelivery_attempts_file()
        # returns None and rollback_failed_delivery() would retry without any cap.
        # When the cooldown dir is unset (misconfigured environment), we fall
        # through to the else branch and promote state directly — safe and bounded.
        rollback_slot_key = resolve_slot_key(config, item)
        if rollback_failed_delivery(
            config,
            item.repo,
            item.number,
            rollback_slot_key,
        ):
            promote_item_state(
                config,
                item.repo,
                item.number,
                reset_redelivery_counter=False,
                include_master_ci="master_ci_failure" in item.types,
            )
            _log(
                "WARN: PM delivery post-condition was not verified — rolled back "
                f"pending notif state and event marker for {plan.repo}#{plan.number} "
                "(item re-enters after the dispatch cooldown)"
            )
        else:
            _log(
                f"WARN: PM redelivery cap reached for {item.repo}#{item.number} — "
                "promoting state to end re-dispatch churn"
            )
            promote_item_state(
                config,
                item.repo,
                item.number,
                include_master_ci="master_ci_failure" in item.types,
            )
            promote_carried_notification_states(config, item)
    else:
        promote_item_state(
            config,
            item.repo,
            item.number,
            include_master_ci="master_ci_failure" in item.types,
        )
        promote_carried_notification_states(config, item)

    # 9. Observable-effect signal.
    # A clean exit is not evidence the work landed: a worker can commit a fix
    # and have every `git push` rejected, exiting 0 with a log that says it
    # succeeded (gptme/gptme#3468, 2026-08-10). Derived from the before/after
    # PR snapshot step 2 already fetched, so this costs no extra API call.
    #
    # For a PURE merge_ready item the delivery check never runs (step 4), so
    # delivery_verified is False and the signal below is the PR-state diff
    # alone (merged/closed transition, merge commit, head advance). A comment
    # is NOT effect for merge_ready: 2 of the 10 gptme/gptme#3531 spam replies
    # came from merge_ready dispatches graded observed/succeeded via the
    # delivery signal, which kept the loop invisible to pm_dispatch_recovery.
    # A comment-only session now grades effect=none → outcome=no_effect → the
    # bounded ineffective retry path. Mixed items (e.g. ci_failure+merge_ready)
    # keep the delivery signal — a reply there can be the legitimate
    # deliverable of the other type.
    #
    # A failed session (exit_code != 0) must NOT report effect=observed solely
    # from a "handled" delivery outcome. The delivery check looks for any
    # comment posted since session start — it can find a comment from a
    # *previous* dispatch or a fallback reply that pre-dates the actual work.
    # This produced the exact churn documented in gptme/gptme-contrib#1601: a
    # 23s grok-build 402 death that exited 1 carried effect=observed in the
    # ledger, which caused pm_dispatch_recovery to treat it as "progressing"
    # and re-arm it 10 times on an unchanged head. Suppress the delivery signal
    # when the session failed; the PR snapshot diff (head/state/threads) is
    # sufficient and is not affected by this gate.
    effect_delivery = (
        (delivery_outcome if delivery_verified else "") if exit_code == 0 else ""
    )
    effect = read_record_effect_signal(
        record_file,
        delivery_outcome=effect_delivery,
    )
    # Comment-deliverable items: a clean exit that posted on the PR is an
    # effect even though the head, state and threads did not move. Pure sets
    # only, so mixed items keep their own (stricter) signals.
    if (
        effect != EFFECT_OBSERVED
        and exit_code == 0
        and item.types
        and set(item.types) <= COMMENT_DELIVERABLE_TYPES
        and item.repo
        and item.number is not None
        and item.number_str != "0"
    ):
        try:
            commented = viewer_activity_since(
                plan.repo,
                plan.number,
                outcome.started_iso,
                cwd=config.workspace,
                runner=hooks.run_cmd,
            )
        except Exception:
            commented = None
        if commented:
            effect = EFFECT_OBSERVED
    # A pure voice_postcall item has no PR and no thread, so the signal above
    # grades it ``unknown`` even when the generic notification-triage route
    # completed the call (post-call.sh wrote a terminal trace row + journal).
    # The native pm-run-item-slot path grades that ``observed`` explicitly;
    # do the same here so the dispatch row carries one authoritative signal
    # instead of leaving the actuation verifier to re-derive it from journal
    # markers.
    if effect != EFFECT_OBSERVED and "voice_postcall" in item.types:
        session_start: datetime | None = None
        try:
            session_start = datetime.fromisoformat(outcome.started_iso)
        except ValueError:
            pass
        if voice_postcall_effect_observed(
            item.detail, config.workspace, now=session_start
        ):
            effect = EFFECT_OBSERVED
    if "contributor_unreviewed" in item.types:
        # PR movement, comments and generic delivery receipts are NOT review
        # success. Require our new submitted review on the exact live head.
        reviewed = None
        if exit_code == 0:
            try:
                reviewed = viewer_review_since(
                    plan.repo,
                    plan.number,
                    outcome.started_iso,
                    cwd=config.workspace,
                    runner=hooks.run_cmd,
                )
            except Exception:
                pass
        effect = (
            EFFECT_OBSERVED
            if reviewed is True
            else EFFECT_NONE
            if reviewed is False or exit_code != 0
            else EFFECT_UNKNOWN
        )
        if reviewed is not True and exit_code == 0:
            # Prompt-mandated skips (draft/closed/managed-author/non-green/
            # sibling already reviewed) can explain a missing review. Missing
            # login evidence proves a local skip even if review observation
            # failed. Grade confirmed skips observed so recovery does not
            # drain the ineffective budget, but
            # still clear the launch fingerprint below: the slot key is shared
            # with mentions/CI, and eligibility can return on a later poll.
            skipped = None
            try:
                skipped = contributor_review_skip_observed(
                    plan.repo,
                    plan.number,
                    managed_logins=config.prompt_params(
                        item
                    ).contributor_managed_logins,
                    cwd=config.workspace,
                    runner=hooks.run_cmd,
                )
            except Exception:
                skipped = None
            if skipped is True:
                effect = EFFECT_OBSERVED
        if reviewed is not True:
            # Keep suppressed activity pending, but remove the launch-only
            # fingerprint so absent/unobservable reviews can retry next poll.
            clear_slot_event_markers(config, resolve_slot_key(config, item))
    if effect == EFFECT_NONE:
        _log(
            f"WARN: PM dispatch produced NO observable effect on {plan.repo}#{plan.number} "
            "— nothing pushed, posted, or resolved (exit status alone is not success)"
        )

    _log(f"=== Item {plan.index} complete ===")
    return effect


# --- Ledger ---


def _append_ledger(
    config: RunItemConfig,
    phase: str,
    lane: str,
    dispatch_id: str,
    work_file: str,
    note: str,
    *,
    successes: int | None = None,
    failures: int | None = None,
    timeouts: int | None = None,
    duration_seconds: int | None = None,
    exit_code: int | None = None,
    effect: str | None = None,
    infra_failure: str | None = None,
) -> None:
    try:
        append_full_ledger_entry(
            config.resolved_dispatch_ledger,
            phase=phase,
            lane=lane,
            dispatch_id=dispatch_id or None,
            unit_name=dispatch_id or None,
            work_file=work_file or None,
            note=note or None,
            successes=successes,
            failures=failures,
            timeouts=timeouts,
            duration_seconds=duration_seconds,
            exit_code=exit_code,
            effect=effect,
            infra_failure=infra_failure,
        )
    except Exception as exc:
        _log(f"WARN: dispatch-ledger append failed ({phase}): {exc}")


# --- Orchestrator ---


def read_work_items(work_file: Path) -> list[RunItem]:
    """Parse the grouped-item JSONL; malformed lines WARN + skip (never crash
    the slot — design §8)."""
    items: list[RunItem] = []
    for raw in work_file.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        try:
            items.append(RunItem.from_grouped_json(raw))
        except (json.JSONDecodeError, ValueError) as exc:
            _log(f"WARN: skipping malformed work item ({exc}): {raw[:200]}")
    return items


def build_execution_plan(
    work_file: Path,
    config: RunItemConfig,
    hooks: RunItemHooks,
    *,
    backend: str,
    model: str = "",
    lane: str = "mixed",
    dispatch_id: str = "",
    slot_key: str = "",
    claim_mode: str = "acquire",
) -> ExecutionPlan:
    """Resolve decisions + render prompts + assemble the full plan; execute
    nothing (the ``--dry-run`` surface, design §5.1).

    Mutating lifecycle I/O is wrapped in :class:`DryRunMergeLifecycleIO`
    (read-only gate/status calls still run; merge/trigger become recorded
    intents, with self-merge assumed to succeed).
    """
    runner_base_env = _resolve_runner_base_env(config, backend)
    config = _config_for_runner_home(config, runner_base_env)
    items = read_work_items(work_file)
    lock_file, lock_scope = derive_lock_paths(config, slot_key or None)
    monitoring_rules = _read_monitoring_rules(config)
    records_dir = str(config.records_dir or Path("/tmp") / "run-item-records")

    plan = ExecutionPlan(
        workspace=str(config.workspace),
        work_file=str(work_file),
        lane=lane,
        dispatch_id=dispatch_id,
        slot_key=slot_key,
        backend=backend,
        model=model,
        claim_mode=claim_mode,
        lock_file=str(lock_file),
        lock_scope=lock_scope,
        sysprompt_argv=list(hooks.sysprompt_builder)
        if hooks.sysprompt_builder
        else None,
    )
    run_salt = int(time.time())
    for index, item in enumerate(items, start=1):
        intents: list[str] = []
        lifecycle = LifecycleResult()
        if hooks.merge_lifecycle_io is not None:
            dry_io = DryRunMergeLifecycleIO(hooks.merge_lifecycle_io)
            lifecycle = run_merge_lifecycle(
                item.to_merge_lifecycle_item(),
                config.lifecycle_config(),
                dry_io,
                gate_available=hooks.self_merge_gate_available,
                helper_available=hooks.greptile_helper_available,
                log=_log,
            )
            intents = dry_io.intents
        arc = _find_arc(item, config, hooks)
        plan.items.append(
            plan_item(
                item,
                index=index,
                config=config,
                backend=backend,
                model=model,
                monitoring_rules=monitoring_rules,
                lifecycle=lifecycle,
                arc=arc,
                run_salt=run_salt,
                records_dir=records_dir,
                claim_mode=claim_mode,
                runner=hooks.runner,
                sysprompt_file="<sysprompt>",
                dry_run_intents=intents,
            )
        )
    return plan


def _read_monitoring_rules(config: RunItemConfig) -> str:
    rules_file = config.resolved_monitoring_rules_file
    if rules_file.is_file():
        return rules_file.read_text(encoding="utf-8")
    _log("WARN: monitoring-rules.md not found, using inline fallback")
    return ""


def _shadow_bandit_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True when Stage 1 shadow observations are requested.

    Live slots only see this if the launcher forwards ``AGENT_PM_BANDIT_SHADOW``
    via ``systemd-run --setenv``. An orchestrator ``Environment=`` line is
    inert for transient workers unless forwarded — that is how gptme-contrib
    #1506/#1504 landed, accumulated zero observations, and were stripped as
    dead code by #1519.

    The neutral ``AGENT_PM_BANDIT_SHADOW`` is canonical; ``BOB_PM_BANDIT_SHADOW``
    stays as the working legacy alias. The slot launcher dual-writes both, so
    preferring the neutral name cannot resolve a stale inherited value.
    Presence-based (not truthiness): an explicitly-set AGENT_* value — even
    empty, meaning disabled — wins over a stale BOB_* inherited from the
    parent env.
    """
    source = env if env is not None else os.environ
    neutral = source.get("AGENT_PM_BANDIT_SHADOW")
    value = neutral if neutral is not None else source.get("BOB_PM_BANDIT_SHADOW", "")
    return value.strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _load_shadow_bandit(config: RunItemConfig) -> PmModelBandit | None:
    """Load PmModelBandit for observation-only recording. Never changes routing."""
    if not _shadow_bandit_enabled():
        return None
    try:
        pm_state_dir = Path(config.state_dir) / "pm-dispatch"
        bandit = PmModelBandit(state_dir=str(pm_state_dir))
        _log("AGENT_PM_BANDIT_SHADOW=1: bandit loaded (recording observations only)")
        return bandit
    except Exception as exc:
        _log(f"WARN: failed to load bandit: {exc}")
        return None


def _log_shadow_bandit_choice(
    bandit: PmModelBandit,
    *,
    item_types: Sequence[str],
    repo: str,
    model: str,
) -> None:
    """Log what the bandit would pick. Does not override the dispatched model."""
    try:
        work_type = classify_item_work_type(list(item_types), repo=repo)
        available = [
            m for m in (model, os.environ.get("BOB_PM_FAST_LANE_MODEL", "")) if m
        ]
        if not available:
            return
        bandit_model = bandit.resolve_model(work_type, available)
        _log(
            f"AGENT_PM_BANDIT_SHADOW: work_type={work_type} "
            f"actual_model={model or '-'} bandit_model={bandit_model}"
        )
    except Exception as exc:
        _log(f"WARN: bandit shadow logging failed: {exc}")


def _record_shadow_bandit_outcome(
    bandit: PmModelBandit,
    *,
    item_types: Sequence[str],
    repo: str,
    model: str,
    item_effect: str,
) -> None:
    """Record a Stage 1 outcome for the model that actually ran.

    Skip ``EFFECT_UNKNOWN``: a biased zero is worse than no signal for work
    types (e.g. master_ci_failure) where observability is structurally absent.
    """
    try:
        work_type = classify_item_work_type(list(item_types), repo=repo)
        if item_effect == EFFECT_UNKNOWN:
            _log(
                "AGENT_PM_BANDIT_SHADOW: outcome skipped (unknown effect): "
                f"work_type={work_type}, model={model}"
            )
            return
        if not model:
            _log(
                "AGENT_PM_BANDIT_SHADOW: outcome skipped (no model): "
                f"work_type={work_type}, effect={item_effect}"
            )
            return
        reward = 1.0 if item_effect == EFFECT_OBSERVED else 0.0
        bandit.record_outcome(work_type, model, reward)
        _log(
            f"AGENT_PM_BANDIT_SHADOW: recorded outcome {work_type} -> {model} = {reward}"
        )
    except Exception as exc:
        _log(f"WARN: bandit outcome recording failed: {exc}")


def _ambient_env(config: RunItemConfig, backend: str, model: str) -> dict[str, str]:
    """p-m.sh:417-422 — harness tag for ambient-memory injections."""
    if not config.ambient_harness_env:
        return {}
    if backend == "gptme":
        value = f"gptme:{model or os.environ.get('GPTME_MODEL', 'unknown')}"
    elif backend == "grok-build":
        value = (
            f"grok-build:{model or os.environ.get('GROK_BUILD_MODEL', 'grok-build')}"
        )
    else:
        value = backend
    # Emit the neutral name unconditionally, plus the configured name when it
    # differs (e.g. a brain config still naming BOB_AMBIENT_HARNESS), so both
    # spellings carry the same tag for this run.
    env = {"AGENT_AMBIENT_HARNESS": value}
    if config.ambient_harness_env != "AGENT_AMBIENT_HARNESS":
        env[config.ambient_harness_env] = value
    return env


class RunnerEnvContractError(ValueError):
    """``config.runner_env`` is misdeclared or unsatisfiable (exit code 78)."""


def _resolve_runner_base_env(
    config: RunItemConfig, backend: str
) -> dict[str, str] | None:
    """Resolve ``config.runner_env`` once per work file (before lock/claim).

    Returns ``None`` for legacy inheritance, the explicit mapping otherwise.
    Raises :class:`RunnerEnvContractError` on a misdeclared contract; the
    caller turns that into a fail-closed exit code 78.
    """
    try:
        return _resolve_runner_base_env_unchecked(config, backend)
    except (MissingRunnerEnv, ValueError) as exc:
        raise RunnerEnvContractError(str(exc)) from exc


def _resolve_runner_base_env_unchecked(
    config: RunItemConfig, backend: str
) -> dict[str, str] | None:
    spec = config.runner_env
    if not isinstance(spec, Mapping):
        raise ValueError("runner_env must be a table")
    if not spec:
        return None
    env = runner_env_from_spec(spec, backend=backend)
    if env is not None:
        # Run-item trajectory discovery needs a stable child home even when the
        # generic environment builder's required-setting check is relaxed.
        if not env.get("HOME") or not Path(env["HOME"]).is_absolute():
            raise ValueError("runner environment HOME must be an absolute path")
        _log(
            "Runner environment: explicit contract "
            f"({len(env)} variables; dotenv disabled={env.get(DOTENV_DISABLE_VAR) == '1'})"
        )
    return env


def _config_for_runner_home(
    config: RunItemConfig, runner_base_env: Mapping[str, str] | None
) -> RunItemConfig:
    """Use the child HOME for default backend paths, without mutating inputs."""
    if runner_base_env is None or not runner_base_env.get("HOME"):
        return config
    home = Path(runner_base_env["HOME"])
    return replace(
        config,
        cc_projects_dir=config.cc_projects_dir or home / ".claude/projects",
        cc_credentials_path=config.cc_credentials_path
        or home / ".claude/.credentials.json",
        copilot_state_dir=config.copilot_state_dir or home / ".copilot/session-state",
        codex_sessions_dir=config.codex_sessions_dir or home / ".codex/sessions",
        gptme_log_root=config.gptme_log_root or home / "data/trajectories/gptme-runs",
    )


def _route_to_owner(
    item: RunItem,
    plan: ItemPlan,
    config: RunItemConfig,
    hooks: RunItemHooks,
    runner_base_env: Mapping[str, str] | None,
) -> Routing:
    """Ask :mod:`.pr_resume` whether this PR event belongs to an existing session."""
    if (
        config.pr_owner_mode == "off"
        or hooks.resolve_pr_owner is None
        or not PR_OBSERVE_TYPES & set(item.types)
        or not plan.number.isdigit()
    ):
        return Routing(ACTION_FRESH, "not-routable")
    env = os.environ if runner_base_env is None else runner_base_env
    transcript_dir = None
    if plan.trajectory_path:
        transcript_dir = Path(plan.trajectory_path).parent
        if env.get("CLAUDE_CONFIG_DIR"):
            transcript_dir = (
                Path(env["CLAUDE_CONFIG_DIR"]) / "projects" / transcript_dir.name
            )
    ref = f"{item.repo}#{plan.number}"
    return route_item(
        ref=ref,
        types=item.types,
        mode=config.pr_owner_mode,
        event_types=config.pr_owner_event_types,
        state_dir=config.resolved_pr_owner_state_dir,
        policy=policy_from(
            config.pr_owner_cache_ttl_sec, config.pr_owner_cold_max_context_tokens
        ),
        message_wait_sec=config.pr_owner_message_wait_sec,
        backend=plan.backend,
        session_id=plan.session_id,
        transcript_dir=transcript_dir,
        message=(
            f"PR: {ref} - {item.title}\nEvent: {', '.join(item.types)}\n{item.detail}"
        ),
        resolve=hooks.resolve_pr_owner,
    )


def _execute_routed(
    routing: Routing,
    plan: ItemPlan,
    item: RunItem,
    config: RunItemConfig,
    hooks: RunItemHooks,
    **kwargs: Any,
) -> tuple[ItemPlan, RunItemOutcome]:
    """:func:`execute_plan`, resuming the owner when ``routing`` says so.

    Returns the plan that actually ran. A resume that never started a session
    (no forked transcript) falls back to the fresh plan in the same dispatch.
    """
    owner = routing.decision.owner if routing.decision else None
    if routing.action != ACTION_RESUME or owner is None or not owner.resume_id:
        return plan, execute_plan(plan, item, config, hooks, **kwargs)
    if owner.harness == "gptme":
        return resume_gptme(
            owner,
            plan,
            config.resolved_pr_owner_state_dir,
            lambda p: execute_plan(p, item, config, hooks, **kwargs),
        )
    fork = Path(plan.trajectory_path)
    source = fork.parent / f"{owner.resume_id}.jsonl"
    runner_env = kwargs.get("runner_base_env")
    config_dir = (os.environ if runner_env is None else runner_env).get(
        "CLAUDE_CONFIG_DIR"
    )
    if config_dir:
        source = Path(config_dir) / "projects" / fork.parent.name / source.name
        fork = source.parent / fork.name
    try:
        inherited = transcript_uuids(source)
    except OSError as exc:
        _log(f"WARN: owner transcript unreadable ({exc}); starting fresh")
        return plan, execute_plan(plan, item, config, hooks, **kwargs)
    resumed = with_prompt(plan, owner.resume_id, f"{plan.repo}#{plan.number}")
    fork_pre = snapshot_cc_predicted(str(fork))
    outcome = execute_plan(resumed, item, config, hooks, **kwargs)
    state_dir = config.resolved_pr_owner_state_dir
    fork_post = snapshot_cc_predicted(str(fork))
    started = fork_post is not None and fork_post != fork_pre
    log_route(
        state_dir,
        {
            "phase": "resume-result",
            "session_id": plan.session_id,
            "owner_session_id": owner.session_id,
            "started": started,
            "exit_code": outcome.exit_code,
            "duration_seconds": outcome.duration_seconds,
        },
    )
    if started:
        try:
            delta = write_delta(fork, inherited, state_dir / "trajectories" / fork.name)
            outcome.trajectory_path = str(delta)
        except OSError as exc:
            _log(f"WARN: could not separate resumed transcript: {exc}")
        return resumed, outcome
    if outcome.counted_failure and not (outcome.rate_limited or outcome.infra_failure):
        _log("WARN: resume did not start a session; falling back to a fresh one")
        return plan, execute_plan(plan, item, config, hooks, **kwargs)
    return resumed, outcome


def run_work_file(
    work_file: Path,
    config: RunItemConfig,
    hooks: RunItemHooks,
    *,
    backend: str,
    model: str = "",
    lane: str = "mixed",
    dispatch_id: str = "",
    slot_key: str = "",
    claim_mode: str = "acquire",
) -> int:
    """Execute one work-file end-to-end (the detached bash path, §4.7 semantics).

    Returns the run's exit code: 1 for a missing/empty work file, 0 when a
    busy lock skips the run, otherwise the first non-zero session exit code
    (0 when all sessions succeeded / were skipped). Multi-item files process
    sequentially with the rate-limit early break.
    """
    import tempfile

    if not work_file.is_file():
        _log(f"ERROR: work file ('{work_file}') is missing")
        return 1
    items = read_work_items(work_file)
    if not items:
        _log(f"ERROR: work file ('{work_file}') is empty")
        return 1

    try:
        runner_base_env = _resolve_runner_base_env(config, backend)
    except ValueError as exc:
        # Fail closed before claiming or locking: a misdeclared contract must
        # never silently degrade to ambient inheritance. The resolver wraps
        # its own failures in :class:`RunnerEnvContractError` (a ``ValueError``
        # subclass); catching the base class keeps every resolution failure on
        # the 78 path instead of letting an unwrapped one escape as a traceback.
        _log(f"ERROR: {exc}")
        return 78

    config = _config_for_runner_home(config, runner_base_env)

    _log(
        f"--- Detached dispatch (slot={slot_key or 'none'} lane={lane}): "
        f"{len(items)} pre-computed item(s) ---"
    )
    for item in items:
        _log(f"  {item.type_label}: {item.repo} #{item.number_str} — {item.title}")
    _append_ledger(
        config, "started", lane, dispatch_id, str(work_file), "transient_started"
    )

    lock_file, lock_scope = derive_lock_paths(config, slot_key or None)
    lock = SlotLock(lock_file, lock_scope, config.lock_history, backend)
    if not lock.acquire():
        pid = ""
        try:
            pid = lock_file.read_text(encoding="utf-8").strip()
        except OSError:
            pass
        _log(
            "No work: another project-monitoring run is active for lock scope "
            f"'{lock_scope}' (PID {pid or 'unknown'})"
        )
        # Clear this slot's event fingerprint (lib.sh:1029-1037). The parent
        # dispatcher stamped it at LAUNCH, but we delivered nothing — the lock
        # holder is working the PREVIOUS event payload. Without this, a fresh
        # human mention that arrives during a long-running slot session is
        # silently consumed and suppressed for the 6h TTL, and nothing ever
        # retries it: the person assumes they were seen. Live bite 2026-08-05
        # — Erik's 17:43 mention on ErikBjare/bob#1127 lock-busy'd at 17:48 and
        # went unanswered for 1.5h+. The 10-minute .ts cooldown still bounds
        # re-dispatch churn.
        if lock_scope.startswith("slot:"):
            if clear_slot_event_markers(config, lock_scope[len("slot:") :]):
                _log(
                    f"Cleared event marker for {lock_scope[len('slot:') :]} "
                    "(lock-busy launch delivered nothing; next cycle re-evaluates)"
                )
        return 0

    run_start = int(time.time())
    sysprompt_path: Path | None = None
    temp_records: tempfile.TemporaryDirectory[str] | None = None
    try:
        if hooks.git_pull is not None:
            try:
                hooks.git_pull()
            except Exception as exc:
                _log(f"WARN: git pull hook failed: {exc}")

        start_commit = ""
        try:
            proc = hooks.run_cmd(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                cwd=str(config.workspace),
            )
            if proc.returncode == 0:
                start_commit = (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            pass

        ambient = _ambient_env(config, backend, model)
        # ``runner_base_env`` replaces the ambient environment wholesale, so the
        # per-item ambient-harness tag (consumed by the memory pipeline) must be
        # added explicitly instead of being inherited.
        item_runner_env = (
            None if runner_base_env is None else {**runner_base_env, **ambient}
        )
        # Stage 1 (shadow mode): load the bandit but do not use it for routing.
        # Gated by AGENT_PM_BANDIT_SHADOW; live only when the slot launcher
        # forwards that env into the transient unit.
        bandit = _load_shadow_bandit(config)
        if hooks.sysprompt_builder is not None:
            _log("Building system prompt...")
            env = os.environ.copy()
            env.update(ambient)
            try:
                proc = hooks.run_cmd(
                    list(hooks.sysprompt_builder),
                    capture_output=True,
                    text=True,
                    cwd=str(config.workspace),
                    env=env,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"sysprompt builder exited {proc.returncode}")
                fd, name = tempfile.mkstemp(prefix="run-item-sysprompt.")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(proc.stdout or "")
                sysprompt_path = Path(name)
                _log(f"System prompt: {sysprompt_path.stat().st_size} bytes")
            except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
                _log(
                    f"WARN: system-prompt build failed ({exc}); running without sysprompt file"
                )
                sysprompt_path = None

        monitoring_rules = _read_monitoring_rules(config)

        if config.records_dir is not None:
            records_dir = Path(config.records_dir)
            records_dir.mkdir(parents=True, exist_ok=True)
        else:
            temp_records = tempfile.TemporaryDirectory(prefix="run-item-records.")
            records_dir = Path(temp_records.name)

        group_count = len(items)
        failures = 0
        timeouts = 0
        rate_limited = False
        infra_failure: str | None = None
        overall_exit = 0
        item_effects: list[str] = []
        deferred_items = 0

        for index, item in enumerate(items, start=1):
            _log("")
            _log(
                f"=== Item {index}/{group_count}: {item.type_label} in "
                f"{item.repo} #{item.number_str} ==="
            )

            lifecycle = LifecycleResult()
            if hooks.merge_lifecycle_io is not None:
                lifecycle = run_merge_lifecycle(
                    item.to_merge_lifecycle_item(),
                    config.lifecycle_config(),
                    hooks.merge_lifecycle_io,
                    gate_available=hooks.self_merge_gate_available,
                    helper_available=hooks.greptile_helper_available,
                    log=_log,
                )
            if lifecycle.skip_item:
                _log(f"=== Item {index} complete (self-merged) ===")
                continue

            arc = _find_arc(item, config, hooks)
            plan = plan_item(
                item,
                index=index,
                config=config,
                backend=backend,
                model=model,
                monitoring_rules=monitoring_rules,
                lifecycle=lifecycle,
                arc=arc,
                run_salt=run_start,
                records_dir=records_dir,
                claim_mode=claim_mode,
                runner=hooks.runner,
                sysprompt_file=str(sysprompt_path or ""),
            )
            _log(f"Prompt: {len(plan.prompt)} chars")

            if bandit is not None:
                _log_shadow_bandit_choice(
                    bandit,
                    item_types=item.types,
                    repo=item.repo,
                    model=model,
                )

            if rate_limited:
                _log(f"Rate-limited: skipping item {index} and remaining items")
                break

            # Before the claim: a running owner may itself hold it, and handing
            # it the event launches nothing.
            # Freeze this item's gate snapshot before waiting for a hook. The
            # parent sweep may replace pending_state_dir while delivery waits;
            # acknowledging this payload must not consume a later event.
            with tempfile.TemporaryDirectory(prefix="pr-owner-state.") as snapshot:
                snapshot_dir = Path(snapshot)
                try:
                    if config.pr_owner_mode == "on":
                        promote_item_state(
                            replace(config, state_dir=snapshot_dir),
                            item.repo,
                            item.number,
                            reset_redelivery_counter=False,
                            include_notifications=not bool(item.notification_states),
                        )
                except OSError as exc:
                    _log(f"WARN: owner gate snapshot failed ({exc}); starting fresh")
                    routing = Routing(ACTION_FRESH, "snapshot-error")
                else:
                    routing = _route_to_owner(
                        item, plan, config, hooks, item_runner_env
                    )
                if routing.action == ACTION_DELIVERED:
                    promote_item_state(
                        replace(config, pending_state_dir=snapshot_dir),
                        item.repo,
                        item.number,
                    )
                    promote_carried_notification_states(config, item)
            if routing.action == ACTION_DELIVERED:
                # The owner's hook acknowledged taking this exact payload. It
                # now owns the work: consume only this item's watermarks so the
                # gate does not redeliver it after the event marker expires.
                # This is an observed handoff, not a claim that the owner has
                # already pushed a fix. Recovery must not grade delivery as an
                # ineffective fresh session merely because none was launched.
                item_effects.append(EFFECT_OBSERVED)
                _append_ledger(
                    config,
                    "delivered_to_owner",
                    lane,
                    dispatch_id,
                    str(work_file),
                    f"pr_owner_message:{item.repo}#{item.number_str}",
                )
                continue
            if routing.action == ACTION_DEFER:
                # Queue behind the in-flight resume: re-emit next cycle, with
                # the same lock-busy exit signal as a runner-level defer.
                deferred_items += 1
                if _exit_severity(overall_exit) < _exit_severity(75):
                    overall_exit = 75
                clear_slot_event_markers(
                    config, resolve_slot_key(config, item, fallback=slot_key)
                )
                purge_pending_notif_state(config, item.repo, item.number)
                continue

            # Bash ordering (p-m.sh:614-676): latency capture and the
            # assigned-issue ack happen BEFORE the coordination claim.
            latency_context_json = _capture_latency_context(item, config, hooks)
            ack_result_json = _run_assigned_issue_ack(
                item, plan, config, hooks, latency_context_json
            )

            if not _acquire_claim(plan, config, hooks):
                _append_ledger(
                    config,
                    "skipped_claimed",
                    lane,
                    dispatch_id,
                    str(work_file),
                    f"coordination_claim_denied:{item.repo}#{item.number_str}",
                )
                routing.release()
                continue

            try:
                _log(f"Dispatching item {index}/{group_count}")
                plan, item_outcome = _execute_routed(
                    routing,
                    plan,
                    item,
                    config,
                    hooks,
                    ambient_env=ambient,
                    runner_base_env=item_runner_env,
                    latency_context_json=latency_context_json,
                    ack_result_json=ack_result_json,
                )
                if item_outcome.counted_failure:
                    failures += 1
                if item_outcome.timed_out:
                    timeouts += 1
                if item_outcome.rate_limited:
                    rate_limited = True
                if item_outcome.infra_failure and not infra_failure:
                    infra_failure = item_outcome.infra_failure
                if item_outcome.exit_code != 0 and (
                    overall_exit == 0
                    or _exit_severity(item_outcome.exit_code)
                    > _exit_severity(overall_exit)
                ):
                    overall_exit = item_outcome.exit_code
                if item_outcome.deferred:
                    deferred_items += 1
                    clear_slot_event_markers(
                        config, resolve_slot_key(config, item, fallback=slot_key)
                    )
                    purge_pending_notif_state(config, item.repo, item.number)
                    # Arc update is advisory and must still run: skipping the
                    # rest of post-session is what preserves retry, but the
                    # lock-busy hint is the stated fix of this change.
                    _update_arc_continuation(
                        plan, item, item_outcome.exit_code, config, hooks
                    )
                    _log(
                        f"Deferred {plan.repo}#{plan.number}: preserved pending "
                        "state for the next dispatcher cycle"
                    )
                else:
                    item_effect = run_post_session(
                        plan, item, item_outcome, config, hooks
                    )
                    item_effects.append(item_effect)
                    if bandit is not None:
                        _record_shadow_bandit_outcome(
                            bandit,
                            item_types=item.types,
                            repo=item.repo,
                            model=model,
                            item_effect=item_effect,
                        )
            finally:
                # bash EXIT-trap parity: the claim is abandoned on every exit
                # path, including SIGTERM (the CLI converts it to SystemExit
                # so this finally fires on RuntimeMaxSec kills).
                _abandon_claim(plan, config, hooks)
                # Held through post-session: the record that makes the fork
                # resolvable as the next owner is written there.
                routing.release()

        promote_notification_states(config)

        # NOTE(parity): successes = total - failures, like the bash
        # (`_item_successes=$(( group_count - _item_failures ))`,
        # project-monitoring.sh:713-714) — so self-merged, claim-denied, and
        # rate-limit-skipped items count as "successes" here too. Inaccurate,
        # but the step-5 ledger A/B needs identical accounting on both paths;
        # fixing the metric is a post-cutover behavior change (both sides of
        # the A/B would otherwise diverge on every skip).
        #
        # EXCEPT timeouts and lock-busy defers. Neither did successful work, so
        # subtract both from the success count without calling either a quality
        # failure. The raw exit code and derived outcome keep them distinct.
        successes = group_count - failures - timeouts - deferred_items
        duration = int(time.time()) - run_start
        # INVARIANT: the ledger's `outcome` is derived from `exit_code`,
        # `failures`, and the observable external `effect`
        # (pm_dispatch.derive_dispatch_outcome) — never asserted by the phase
        # alone. `phase="completed"` only means the item loop returned;
        # `overall_exit` is the worst item exit code seen above.
        #
        # Effect rolls up pessimistically-but-honestly: any item that
        # demonstrably moved something → observed; otherwise, if any item was
        # observed to move nothing → none; else unknown. A dispatch where
        # nothing reached GitHub is not a success however cleanly it exited.
        if EFFECT_OBSERVED in item_effects:
            dispatch_effect = EFFECT_OBSERVED
        elif EFFECT_NONE in item_effects:
            dispatch_effect = EFFECT_NONE
        else:
            dispatch_effect = EFFECT_UNKNOWN
        _append_ledger(
            config,
            "completed",
            lane,
            dispatch_id,
            str(work_file),
            "transient_completed",
            successes=successes,
            failures=failures,
            timeouts=timeouts,
            duration_seconds=duration,
            exit_code=overall_exit,
            effect=dispatch_effect,
            infra_failure=infra_failure,
        )
        _log(
            f"Items: {group_count} total, {successes} succeeded, {failures} failed, {timeouts} timed out"
            + (f", infra_failure={infra_failure}" if infra_failure else "")
        )

        if hooks.post_run is not None:
            env = os.environ.copy()
            env.update(
                {
                    "PM_ITEM_COUNT": str(group_count),
                    "PM_ITEM_SUCCESSES": str(successes),
                    "PM_ITEM_FAILURES": str(failures),
                    "PM_RATE_LIMITED": "1" if rate_limited else "0",
                    "PM_RECORDS_DIR": str(records_dir),
                    "PM_START_COMMIT": start_commit,
                    "PM_DURATION_SECONDS": str(duration),
                    "PM_BACKEND": backend,
                    "PM_MODEL": model,
                    "PM_LANE": lane,
                }
            )
            try:
                hooks.run_cmd(list(hooks.post_run), cwd=str(config.workspace), env=env)
            except (OSError, subprocess.SubprocessError) as exc:
                _log(f"WARN: post-run hook failed: {exc}")

        return overall_exit
    finally:
        if sysprompt_path is not None:
            try:
                sysprompt_path.unlink()
            except OSError:
                pass
        if temp_records is not None:
            temp_records.cleanup()
        lock.release()
