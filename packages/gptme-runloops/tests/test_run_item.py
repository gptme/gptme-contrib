"""Tests for the run-item executor (step 4).

Structure:

- **Pure helpers** — slug/session-id/trajectory-path/timeout-tier/claim-key/
  lock-path derivations pinned against the bash expressions.
- **Table-driven plans** — one work-item fixture per merge-lifecycle decision
  path, asserting the resulting ExecutionPlan (prompt kind, timeout tier,
  claim key, skip flag) with a fake lifecycle IO; no subprocesses.
- **Execution paths** — run_work_file end-to-end with a fake ``run_cmd``
  dispatcher and fake record collaborators (no live LLM calls, no gh):
  ledger rows, claim acquire/deny/abandon, runner argv/env, rate-limit
  early-break, exit-code propagation.
- **Post-session composition** — the worker.sh shim order (record write +
  fallback, PR-state diff, manifest, delivery fields, latency append,
  wait-merge gate, arc update/close, state promotion) against recorded
  fixtures.
- **Rate-limit + trajectory resolution** — worker.sh:100-300 semantics on
  tmp dirs (confirmed-rejection-only blocking; per-backend snapshot diffs).
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest
from gptme_runloops.merge_lifecycle import (
    ConvergenceVerdict,
    InstructionKind,
    LifecycleResult,
    SelfMergeCheckResult,
    run_merge_lifecycle,
)
from gptme_runloops.pm_bandit import PmModelBandit
from gptme_runloops.pm_dispatch import (
    EFFECT_NONE,
    EFFECT_OBSERVED,
    EFFECT_UNKNOWN,
)
from gptme_runloops.run_item import (
    PR_OBSERVE_TYPES,
    PR_STATE_TYPES,
    THREAD_DELIVERABLE_TYPES,
    ArcInfo,
    ItemPlan,
    RunItem,
    RunItemConfig,
    RunItemHooks,
    RunItemOutcome,
    _classify_backend_error_text,
    _handle_cc_rate_limit,
    _inspect_cc_failure,
    _inspect_gptme_failure,
    _inspect_grok_failure,
    _load_shadow_bandit,
    _record_shadow_bandit_outcome,
    _shadow_bandit_enabled,
    build_execution_plan,
    clear_slot_event_markers,
    derive_lock_paths,
    derive_session_id,
    execute_plan,
    issue_coordination_key,
    item_slug,
    plan_item,
    predict_cc_trajectory_path,
    promote_carried_notification_states,
    promote_item_state,
    promote_notification_states,
    purge_pending_notif_state,
    redelivery_attempts_file,
    resolve_backend_trajectory,
    resolve_cc_sub_suffix,
    rollback_failed_delivery,
    run_post_session,
    run_work_file,
    snapshot_cc_predicted,
    snapshot_codex_rollouts,
    snapshot_copilot_dirs,
    snapshot_gptme_trajectories,
    timeout_tier,
    write_rate_limit_block_file,
)

# --- Fakes ---


class FakeRunCmd:
    """Argv-dispatching subprocess fake for the hooks.run_cmd seam."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.rules: list[tuple] = []

    def on(self, needle: str, returncode: int = 0, stdout: str = "", stderr: str = ""):
        """Match any call whose argv contains *needle* in any element."""
        self.rules.append((needle, returncode, stdout, stderr))
        return self

    def argvs(self) -> list[list[str]]:
        return [c["argv"] for c in self.calls]

    def find(self, needle: str) -> list[dict]:
        return [c for c in self.calls if any(needle in str(a) for a in c["argv"])]

    def __call__(self, argv, **kwargs):
        argv = [str(a) for a in argv]
        self.calls.append({"argv": argv, **kwargs})
        for needle, rc, out, err in self.rules:
            if any(needle in a for a in argv):
                return subprocess.CompletedProcess(argv, rc, out, err)
        return subprocess.CompletedProcess(argv, 0, "", "")


@dataclass
class FakeLifecycleIO:
    check: SelfMergeCheckResult = field(
        default_factory=lambda: SelfMergeCheckResult(
            eligible=False, reasons=("CI red",)
        )
    )
    merge_ok: bool = False
    status: str = "already-reviewed"
    merged: list = field(default_factory=list)
    triggered: list = field(default_factory=list)
    promoted: list = field(default_factory=list)

    def self_merge_check(self, repo, number):
        return self.check

    def self_merge(self, repo, number):
        self.merged.append((repo, number))
        return self.merge_ok

    def greptile_status(self, repo, number):
        return self.status

    def trigger_review(self, repo, number):
        self.triggered.append((repo, number))

    def promote_item_state(self, repo, number):
        self.promoted.append((repo, number))


def make_config(tmp_path: Path, **kwargs) -> RunItemConfig:
    defaults = dict(
        workspace=tmp_path,
        author="TimeToBuildBob",
        agent_name="Bob",
        operator_name="Erik",
        primary_repo="ErikBjare/bob",
        greptile_repos_pattern="^(gptme/gptme|gptme/gptme-contrib)$",
        self_merge_repos="ErikBjare/bob",
        wait_merge_auto_enabled_repos="ErikBjare/bob",
        state_dir=tmp_path / "state-dir",
        pending_state_dir=tmp_path / "pending-state-dir",
        lock_dir=tmp_path,
        lock_stem="test-project-monitoring",
        lock_history=tmp_path / "lock-history.log",
        records_dir=tmp_path / "records",
        dispatch_ledger=tmp_path / "dispatch.jsonl",
        wait_merge_gate_log=tmp_path / "gates.jsonl",
        backend_quota_dir=tmp_path / "backend-quota",
        cc_projects_dir=tmp_path / "cc-projects",
        cc_credentials_path=tmp_path / "credentials.json",
        copilot_state_dir=tmp_path / "copilot-state",
        codex_sessions_dir=tmp_path / "codex-sessions",
        monitoring_rules_file=tmp_path / "monitoring-rules.md",
    )
    defaults.update(kwargs)
    return RunItemConfig(**defaults)


def make_item(**kwargs) -> RunItem:
    data = dict(
        repo="gptme/gptme-contrib",
        number=1234,
        title="fix: a PR",
        detail="review comment",
        types=["pr_update"],
        all_numbers=["1234"],
    )
    data.update(kwargs)
    line = json.dumps({**data, "type": "+".join(data["types"])})
    return RunItem.from_grouped_json(line)


def make_hooks(**kwargs) -> RunItemHooks:
    defaults = dict(
        runner=["/fake/run.sh"],
        run_cmd=FakeRunCmd(),
    )
    defaults.update(kwargs)
    return RunItemHooks(**defaults)


# --- Pure helpers ---


def test_item_slug_matches_bash_tr() -> None:
    # printf '%s_%s_%s' | tr '/# :' '----'
    assert item_slug("gptme/gptme-contrib", "1234", 1) == "gptme-gptme-contrib_1234_1"
    assert item_slug("a/b", "master-ci:check x", 2) == "a-b_master-ci-check-x_2"


def test_session_id_is_uuid5_salted() -> None:
    import uuid

    slug = "gptme-gptme_1_1"
    sid = derive_session_id(slug, 1720000000)
    assert sid == str(
        uuid.uuid5(uuid.NAMESPACE_DNS, "monitor-gptme-gptme_1_1-1720000000")
    )
    assert derive_session_id(slug, 1720000001) != sid
    # Stable within a run (retries get the same UUID)
    assert derive_session_id(slug, 1720000000) == sid


def test_predict_cc_trajectory_path() -> None:
    got = predict_cc_trajectory_path(
        Path("/home/x/.claude/projects"), "/home/bob/bob", "abc-123"
    )
    assert got == "/home/x/.claude/projects/-home-bob-bob/abc-123.jsonl"


@pytest.mark.parametrize(
    ("types", "has_fix", "expected"),
    [
        (["pr_update"], False, (900, "~10 minutes")),
        (["pr_update"], True, (2700, "~35 minutes")),
        (["assigned_issue"], False, (1500, "~20 minutes")),
        # assigned_issue wins over the greptile-fix tier (bash if/elif order)
        (["assigned_issue", "pr_update"], True, (1500, "~20 minutes")),
        (["reviewer_needs_fix"], True, (2700, "~35 minutes")),
        (["notification"], False, (900, "~10 minutes")),
        (["merge_ready"], True, (900, "~10 minutes")),
    ],
)
def test_timeout_tiers(types, has_fix, expected, tmp_path) -> None:
    assert timeout_tier(types, has_fix, make_config(tmp_path)) == expected


@pytest.mark.parametrize(
    ("types", "repo", "number", "expected"),
    [
        (["pr_update"], "o/r", 12, "github:o/r#12"),
        (["assigned_issue"], "o/r", "7", "github:o/r#7"),
        (["contributor_ci_failure"], "o/r", 12, "github:o/r#12"),
        (["agent_msg_reply"], "o/r", 12, "github:o/r#12"),  # mail about a PR
        (["agent_msg_reply"], "o/r", "msg:alice-hello", None),
        (["agent_msg_reply"], "o/r", 0, None),
        (["merge_ready"], "o/r", 12, None),  # not in the claimable types
        (["master_ci_failure"], "o/r", 999, None),
        (["pr_update"], "o/r", 0, None),  # non-positive
        (["pr_update"], "o/r", "12abc", None),  # non-numeric
        (["pr_update"], "", 12, None),
        (["pr_update"], "o/r", None, None),
    ],
)
def test_issue_coordination_key(types, repo, number, expected) -> None:
    assert issue_coordination_key(types, repo, number) == expected


def test_derive_lock_paths(tmp_path) -> None:
    config = make_config(tmp_path)
    global_lock, scope = derive_lock_paths(config, None)
    assert global_lock == tmp_path / "test-project-monitoring.lock"
    assert scope == "global"
    slot_lock, scope = derive_lock_paths(config, "gptme/gptme#123")
    assert slot_lock == tmp_path / "test-project-monitoring-gptme-gptme-123.lock"
    assert scope == "slot:gptme/gptme#123"


def test_resolve_cc_sub_suffix(tmp_path) -> None:
    link = tmp_path / "credentials.json"
    target = tmp_path / ".credentials.json.bob"
    target.write_text("{}")
    link.symlink_to(target)
    assert resolve_cc_sub_suffix(link) == "bob-"
    # Non-suffixed target → no suffix
    plain = tmp_path / "plain.json"
    plain_target = tmp_path / ".credentials.json"
    plain_target.write_text("{}")
    plain.symlink_to(plain_target)
    assert resolve_cc_sub_suffix(plain) == ""
    # Not a symlink at all
    assert resolve_cc_sub_suffix(tmp_path / "missing") == ""


def test_rate_limit_block_file_seven_day_sonnet(tmp_path) -> None:
    path, msg = write_rate_limit_block_file(
        tmp_path / "quota", "seven_day_sonnet", "1760000000", "bob-"
    )
    assert path.name == "claude-code-bob-sonnet-rate-limited-until.txt"
    assert "blocked until" in msg
    written = path.read_text().strip()
    assert datetime.fromisoformat(written).timestamp() == 1760000000


def test_rate_limit_block_file_unknown_reset(tmp_path) -> None:
    now = datetime(2026, 7, 11, 12, 0, 0, tzinfo=timezone.utc)
    path, msg = write_rate_limit_block_file(
        tmp_path / "quota", "seven_day", "0", "", now=now
    )
    # An empty suffix resolves to the container slot, never the unscoped name.
    assert path.name == "claude-code-bob-rate-limited-until.txt"
    assert "blocked 6h" in msg
    until = datetime.fromisoformat(path.read_text().strip())
    assert (until - now).total_seconds() == 6 * 3600


def test_rate_limit_block_file_empty_suffix_uses_configured_slot(
    tmp_path, monkeypatch
) -> None:
    """A regular credentials file (no symlink suffix) still writes a scoped block.

    2026-11-30: the unscoped name was read as fleet-global and blocked every
    Claude overflow profile.
    """
    monkeypatch.setenv("BOB_SINGLE_SLOT_NAME", "alice")
    path, _ = write_rate_limit_block_file(tmp_path / "quota", "seven_day", "0", "")
    assert path.name == "claude-code-alice-rate-limited-until.txt"
    monkeypatch.delenv("BOB_SINGLE_SLOT_NAME", raising=False)
    path, _ = write_rate_limit_block_file(tmp_path / "quota", "seven_day", "0", "")
    assert path.name == "claude-code-bob-rate-limited-until.txt"


# --- RunItem parsing ---


def test_run_item_from_grouped_json_full_shape() -> None:
    line = json.dumps(
        {
            "repo": "o/r",
            "number": 5,
            "title": "t",
            "types": ["ci_failure", "pr_update"],
            "type": "ci_failure+pr_update",
            "detail": "d",
            "all_numbers": [5],
            "future_field": {"x": 1},
        }
    )
    item = RunItem.from_grouped_json(line)
    assert item.repo == "o/r"
    assert item.types == ("ci_failure", "pr_update")
    assert item.type_label == "ci_failure+pr_update"
    assert item.all_numbers == ("5",)
    assert item.raw["future_field"] == {"x": 1}  # unknown fields preserved
    assert item.raw_line == line


def test_run_item_falls_back_to_single_type() -> None:
    item = RunItem.from_grouped_json(
        '{"repo": "o/r", "number": 0, "type": "notification", "title": "", "detail": "mention"}'
    )
    assert item.types == ("notification",)
    assert item.number_str == "0"


# --- Table-driven decision-path plans ---


def _plan_for(
    tmp_path,
    item: RunItem,
    io: FakeLifecycleIO,
    *,
    claim_mode: str = "acquire",
    backend: str = "claude-code",
):
    config = make_config(tmp_path)
    lifecycle = run_merge_lifecycle(
        item.to_merge_lifecycle_item(), config.lifecycle_config(), io
    )
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend=backend,
        model="claude-sonnet-4-6",
        monitoring_rules="RULES",
        lifecycle=lifecycle,
        arc=None,
        run_salt=1720000000,
        records_dir=tmp_path / "records",
        claim_mode=claim_mode,
        runner=["/fake/run.sh"],
        sysprompt_file="/tmp/sys.txt",
    )
    return plan, lifecycle, io


def test_plan_self_merge_eligible_skips_session(tmp_path) -> None:
    io = FakeLifecycleIO(check=SelfMergeCheckResult(eligible=True), merge_ok=True)
    plan, lifecycle, io = _plan_for(tmp_path, make_item(types=["merge_ready"]), io)
    assert plan.skip_item is True
    assert io.merged == [("gptme/gptme-contrib", 1234)]
    assert io.promoted == [("gptme/gptme-contrib", 1234)]
    assert [d["action"] for d in plan.lifecycle_decisions] == [
        "self_merge",
        "skip_item",
    ]


def test_plan_unresolved_threads_injects_local_fix(tmp_path) -> None:
    io = FakeLifecycleIO(
        check=SelfMergeCheckResult(
            eligible=False, reasons=("Greptile has 2 unresolved review thread(s)",)
        )
    )
    plan, _, _ = _plan_for(tmp_path, make_item(repo="ErikBjare/bob"), io)
    assert plan.skip_item is False
    assert plan.instruction_kind == "local_greptile_fix"
    assert plan.timeout == 2700 and plan.time_desc == "~35 minutes"
    assert "Address Greptile Review Findings" in plan.prompt
    assert "You have ~35 minutes available" in plan.prompt


def test_plan_score_below_floor_injects_local_fix(tmp_path) -> None:
    io = FakeLifecycleIO(
        check=SelfMergeCheckResult(
            eligible=False, reasons=("Greptile score 3/5 below floor 4/5",)
        )
    )
    plan, _, _ = _plan_for(tmp_path, make_item(repo="ErikBjare/bob"), io)
    assert plan.instruction_kind == "local_greptile_fix"
    assert plan.timeout == 2700


def test_plan_no_review_triggers_and_proceeds_default_tier(tmp_path) -> None:
    io = FakeLifecycleIO(
        check=SelfMergeCheckResult(
            eligible=False, reasons=("Greptile review not found",)
        ),
        # Phase B on the cross-repo item then reports in-progress (just triggered)
        status="in-progress",
    )
    plan, _, io = _plan_for(tmp_path, make_item(), io)
    assert io.triggered == [("gptme/gptme-contrib", 1234)]
    assert plan.instruction_kind is None
    assert plan.timeout == 900
    assert "Address Greptile Review Findings" not in plan.prompt


def test_plan_cross_repo_needs_re_review_injects_refresh(tmp_path) -> None:
    io = FakeLifecycleIO(status="needs-re-review")
    plan, _, _ = _plan_for(tmp_path, make_item(), io)
    assert plan.instruction_kind == "cross_repo_greptile_refresh"
    assert plan.timeout == 2700
    assert "Address Greptile Review Findings (cross-repo)" in plan.prompt


def test_plan_assigned_issue_tier_claim_and_ack(tmp_path, monkeypatch) -> None:
    # Isolate from any outer autonomous session in the test runner environment.
    monkeypatch.delenv("BOB_SESSION_LABEL", raising=False)
    item = make_item(
        types=["assigned_issue"], detail="assigned; updated: 2026-07-11T00:00:00Z"
    )
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    assert plan.timeout == 1500 and plan.time_desc == "~20 minutes"
    assert plan.claim_key == "github:gptme/gptme-contrib#1234"
    assert plan.claim_agent == f"project-monitoring-{os.getpid()}"
    assert plan.ack_intent is True


@pytest.mark.parametrize("backend", ["claude-code", "gptme", "codex", "grok-build", ""])
def test_plan_claim_agent_uses_supervisor_pid(tmp_path, monkeypatch, backend) -> None:
    """The run-item supervisor owns the claim, not its parent or runner child.

    Coordination proves ``project-monitoring-<PID>`` dead from /proc; the
    process exists at acquisition and outlives claim release.
    run_work_file satisfies that contract even while no runner is present.
    """
    monkeypatch.setenv("BOB_SESSION_LABEL", "0081")
    plan, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO(), backend=backend)
    assert plan.claim_agent == f"project-monitoring-{os.getpid()}"
    assert "BOB_SESSION_LABEL" not in plan.runner_env


def test_plan_claim_agent_distinguishes_supervisors(tmp_path, monkeypatch) -> None:
    """A repeated item/session UUID must not alias different worker processes."""
    monkeypatch.setattr("gptme_runloops.run_item.os.getpid", lambda: 12345)
    first, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO())
    monkeypatch.setattr("gptme_runloops.run_item.os.getpid", lambda: 67890)
    second, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO())
    assert first.session_id == second.session_id
    assert first.claim_agent != second.claim_agent


def test_plan_agent_msg_prompt_uses_supervisor_claimer(tmp_path, monkeypatch) -> None:
    """agent_msg has no github: key; the prompt claimer still carries supervisor liveness."""
    monkeypatch.delenv("BOB_SESSION_LABEL", raising=False)
    item = make_item(
        types=["agent_msg_reply"],
        number="msg:erik-x",
        all_numbers=["msg:erik-x"],
        detail="file=20261109-x.md sender=erik",
        title="[agent-msg] from erik: x",
    )
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    assert plan.claim_agent is None
    claimer = f"project-monitoring-{os.getpid()}"
    assert claimer in plan.prompt
    assert "pm-agent-msg-$$" not in plan.prompt


def test_plan_pending_reply_followup_acks(tmp_path) -> None:
    item = make_item(
        types=["assigned_issue"], detail="pending_reply_followup; updated: x"
    )
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    assert plan.ack_intent is True


def test_plan_notification_has_no_claim(tmp_path) -> None:
    item = make_item(types=["notification"], number=0)
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    assert plan.claim_key is None
    assert plan.claim_agent is None
    assert plan.timeout == 900


def test_plan_direct_mention_injects_constraint(tmp_path) -> None:
    item = make_item(types=["notification"], number=0, detail="comment; mention")
    plan, _, _ = _plan_for(tmp_path, item, FakeLifecycleIO())
    assert "Required: Produce a Deliverable (Direct @Mention)" in plan.prompt


def test_plan_preheld_mode_renders_claim_block(tmp_path) -> None:
    plan, _, _ = _plan_for(
        tmp_path, make_item(), FakeLifecycleIO(), claim_mode="preheld"
    )
    assert plan.claim_mode == "preheld"
    assert "## Coordination Claim (pre-held)" in plan.prompt
    assert "`github:gptme/gptme-contrib#1234`" in plan.prompt


def test_plan_acquire_mode_renders_no_claim_block(tmp_path) -> None:
    plan, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO())
    assert "Coordination Claim (pre-held)" not in plan.prompt


def test_plan_runner_argv_and_env(tmp_path) -> None:
    plan, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO())
    argv = plan.runner_argv
    assert argv[0] == "/fake/run.sh"
    assert argv[-1] == plan.prompt  # prompt is the positional tail
    flags = argv[1:-1]
    assert flags[:7] == [
        "--backend",
        "claude-code",
        "--no-lock",
        "--no-pull",
        "--no-grade",
        "--sysprompt-file",
        "/tmp/sys.txt",
    ]
    assert flags[7:9] == ["--timeout", "900"]
    assert flags[9:11] == ["--model", "claude-sonnet-4-6"]
    assert plan.runner_env == {
        "AGENT_SESSION_ID": plan.session_id,
        "BOB_SESSION_ID": plan.session_id,
        "CC_SESSION_ID": plan.session_id,
    }
    assert plan.trajectory_path.endswith(f"/{plan.session_id}.jsonl")


def test_plan_gptme_env(tmp_path) -> None:
    plan, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO(), backend="gptme")
    assert plan.runner_env == {
        "AGENT_SESSION_ID": plan.session_id,
        "BOB_SESSION_ID": plan.session_id,
    }
    assert plan.trajectory_path == ""


def test_plan_grok_build_env(tmp_path) -> None:
    plan, _, _ = _plan_for(
        tmp_path, make_item(), FakeLifecycleIO(), backend="grok-build"
    )
    assert plan.runner_env == {
        "AGENT_SESSION_ID": plan.session_id,
        "BOB_SESSION_ID": plan.session_id,
        "GROK_BUILD_SESSION_ID": plan.session_id,
    }
    assert plan.trajectory_path == ""  # CC prediction only


def test_ambient_env_emits_neutral_and_configured_names(tmp_path) -> None:
    """Ambient tagging writes the neutral name plus the configured alias."""
    from gptme_runloops.run_item import _ambient_env

    legacy_config = RunItemConfig(
        workspace=tmp_path, ambient_harness_env="BOB_AMBIENT_HARNESS"
    )
    assert _ambient_env(legacy_config, "claude-code", "") == {
        "AGENT_AMBIENT_HARNESS": "claude-code",
        "BOB_AMBIENT_HARNESS": "claude-code",
    }

    # Already-neutral config: no duplicate spelling emitted.
    neutral_config = RunItemConfig(
        workspace=tmp_path, ambient_harness_env="AGENT_AMBIENT_HARNESS"
    )
    assert _ambient_env(neutral_config, "claude-code", "") == {
        "AGENT_AMBIENT_HARNESS": "claude-code",
    }

    # Unset config keeps meaning "tag nothing".
    unset_config = RunItemConfig(workspace=tmp_path, ambient_harness_env="")
    assert _ambient_env(unset_config, "claude-code", "") == {}


@pytest.mark.parametrize(
    "backend", ["claude-code", "gptme", "grok-build", "codex", "pi"]
)
def test_plan_shares_record_id_with_every_backend(tmp_path, backend) -> None:
    plan, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO(), backend=backend)
    assert plan.runner_env["AGENT_SESSION_ID"] == plan.session_id
    assert plan.runner_env["BOB_SESSION_ID"] == plan.session_id
    assert "BOB_SESSION_PID" not in plan.runner_env


# --- Dry-run ExecutionPlan ---


def test_build_execution_plan_dry_run(tmp_path) -> None:
    work_file = tmp_path / "slot.jsonl"
    work_file.write_text(make_item().raw_line + "\n")
    config = make_config(tmp_path)
    io = FakeLifecycleIO(check=SelfMergeCheckResult(eligible=True))
    hooks = make_hooks(merge_lifecycle_io=io)
    plan = build_execution_plan(
        work_file,
        config,
        hooks,
        backend="claude-code",
        model="claude-sonnet-4-6",
        lane="slow",
        dispatch_id="bob-pm-slow-slot-x",
        slot_key="gptme/gptme-contrib#1234",
        claim_mode="acquire",
    )
    # Dry run: the REAL merge was never attempted; the intent was recorded.
    assert io.merged == []
    assert plan.items[0].skip_item is True
    assert plan.items[0].dry_run_intents == [
        "would self-merge gptme/gptme-contrib#1234",
        "would promote item state for gptme/gptme-contrib#1234",
    ]
    payload = json.loads(plan.to_json())
    assert payload["lane"] == "slow"
    assert payload["lock_scope"] == "slot:gptme/gptme-contrib#1234"
    assert payload["items"][0]["session_id"]
    assert payload["items"][0]["prompt_chars"] == len(payload["items"][0]["prompt"])


def test_build_execution_plan_skips_malformed_lines(tmp_path) -> None:
    work_file = tmp_path / "slot.jsonl"
    work_file.write_text("not json\n" + make_item().raw_line + "\n")
    plan = build_execution_plan(
        work_file, make_config(tmp_path), make_hooks(), backend="claude-code"
    )
    assert len(plan.items) == 1


# --- run_work_file end-to-end (fake subprocesses) ---


def _write_work_file(tmp_path: Path, *items: RunItem) -> Path:
    work_file = tmp_path / "slot.jsonl"
    work_file.write_text("".join(i.raw_line + "\n" for i in items))
    return work_file


def _ledger_rows(config: RunItemConfig) -> list[dict]:
    path = config.resolved_dispatch_ledger
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_run_work_file_missing_work_file(tmp_path) -> None:
    rc = run_work_file(
        tmp_path / "nope.jsonl",
        make_config(tmp_path),
        make_hooks(),
        backend="claude-code",
    )
    assert rc == 1


def test_run_work_file_happy_path(tmp_path) -> None:
    (tmp_path / "monitoring-rules.md").write_text("RULES CONTENT")
    item = make_item()
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("rev-parse", stdout="abc123\n")
    run_cmd.on(
        "gh", stdout='{"state": "OPEN", "headRefOid": "AA", "mergeCommit": null}'
    )
    hooks = make_hooks(
        run_cmd=run_cmd,
        merge_lifecycle_io=FakeLifecycleIO(status="in-progress"),
        claim_tool=["fake-coordination"],
    )
    rc = run_work_file(
        work_file,
        config,
        hooks,
        backend="claude-code",
        model="claude-sonnet-4-6",
        lane="slow",
        dispatch_id="unit-1",
        slot_key="gptme/gptme-contrib#1234",
    )
    assert rc == 0

    phases = [r["phase"] for r in _ledger_rows(config)]
    assert phases == ["started", "completed"]
    completed = _ledger_rows(config)[-1]
    assert completed["successes"] == 1 and completed["failures"] == 0
    assert completed["note"] == "transient_completed"

    runner_calls = run_cmd.find("/fake/run.sh")
    assert len(runner_calls) == 1
    argv = runner_calls[0]["argv"]
    assert argv[1:3] == ["--backend", "claude-code"]
    assert "CC_SESSION_ID" in runner_calls[0]["env"]

    claim_calls = [c["argv"] for c in run_cmd.find("fake-coordination")]
    assert ["fake-coordination", "work-claim"] == claim_calls[0][:2]
    assert ["fake-coordination", "work-abandon"] == claim_calls[-1][:2]

    # Lock released (file truncated) and history written
    lock_file, _ = derive_lock_paths(config, "gptme/gptme-contrib#1234")
    assert lock_file.read_text() == ""
    history = config.lock_history.read_text()
    assert "ACQUIRED" in history and "RELEASED" in history


def test_run_work_file_claim_owner_spans_entire_lifecycle(
    tmp_path, monkeypatch
) -> None:
    """PID identity remains live before runner launch and after runner return."""
    item = make_item()
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    phases = []
    owner = None

    def assert_owner_alive(phase):
        assert owner == f"project-monitoring-{os.getpid()}"
        # No sentinel or runner child is needed to prove this owner's liveness.
        os.kill(int(owner.rsplit("-", 1)[1]), 0)
        phases.append(phase)

    def observe_cmd(argv, **kwargs):
        nonlocal owner
        if "work-claim" in argv:
            owner = argv[2]
            assert_owner_alive("acquire")
        elif "work-abandon" in argv:
            assert argv[2] == owner
            assert_owner_alive("abandon")
        elif argv[0] == "/fake/run.sh":
            assert_owner_alive("runner")
        return run_cmd(argv, **kwargs)

    def capture_snapshot(*args, **kwargs):
        assert_owner_alive("snapshot")
        return ""

    def post_session(plan, *args, **kwargs):
        assert plan.claim_agent == owner
        assert_owner_alive("post-session")
        return EFFECT_NONE

    monkeypatch.setattr(
        "gptme_runloops.run_item.capture_pr_snapshot_json", capture_snapshot
    )
    monkeypatch.setattr("gptme_runloops.run_item.run_post_session", post_session)
    hooks = make_hooks(
        run_cmd=observe_cmd,
        merge_lifecycle_io=FakeLifecycleIO(status="in-progress"),
        claim_tool=["fake-coordination"],
    )
    assert run_work_file(work_file, config, hooks, backend="claude-code") == 0
    assert phases == ["acquire", "snapshot", "runner", "post-session", "abandon"]


def test_shadow_bandit_enabled_reads_env() -> None:
    assert _shadow_bandit_enabled({}) is False
    assert _shadow_bandit_enabled({"BOB_PM_BANDIT_SHADOW": "0"}) is False
    assert _shadow_bandit_enabled({"BOB_PM_BANDIT_SHADOW": "1"}) is True
    assert _shadow_bandit_enabled({"BOB_PM_BANDIT_SHADOW": "true"}) is True
    # Neutral AGENT_* spelling is canonical; BOB_* stays a legacy alias.
    assert _shadow_bandit_enabled({"AGENT_PM_BANDIT_SHADOW": "1"}) is True
    assert (
        _shadow_bandit_enabled(
            {"AGENT_PM_BANDIT_SHADOW": "0", "BOB_PM_BANDIT_SHADOW": "1"}
        )
        is False
    )
    # Presence-based precedence: an explicitly-empty neutral value means
    # disabled, it does not fall through to a stale legacy value.
    assert (
        _shadow_bandit_enabled(
            {"AGENT_PM_BANDIT_SHADOW": "", "BOB_PM_BANDIT_SHADOW": "1"}
        )
        is False
    )
    # Unset neutral falls through to the legacy alias as before.
    assert _shadow_bandit_enabled({"BOB_PM_BANDIT_SHADOW": "1"}) is True


def test_load_shadow_bandit_none_when_flag_off(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("BOB_PM_BANDIT_SHADOW", raising=False)
    assert _load_shadow_bandit(make_config(tmp_path)) is None


def test_load_shadow_bandit_when_flag_on(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BOB_PM_BANDIT_SHADOW", "1")
    bandit = _load_shadow_bandit(make_config(tmp_path))
    assert isinstance(bandit, PmModelBandit)
    assert bandit.state_dir == tmp_path / "state-dir" / "pm-dispatch"


def test_record_shadow_bandit_outcome_skips_unknown_effect(tmp_path) -> None:
    bandit = PmModelBandit(state_dir=str(tmp_path / "pm-dispatch"))
    _record_shadow_bandit_outcome(
        bandit,
        item_types=["pr_update"],
        repo="gptme/gptme-contrib",
        model="claude-sonnet-4-6",
        item_effect=EFFECT_UNKNOWN,
    )
    assert bandit.summary() == {}


def test_record_shadow_bandit_outcome_skips_fetch_failed(tmp_path) -> None:
    """A gh outage says nothing about the model that ran."""
    bandit = PmModelBandit(state_dir=str(tmp_path / "pm-dispatch"))
    _record_shadow_bandit_outcome(
        bandit,
        item_types=["pr_update"],
        repo="gptme/gptme-contrib",
        model="claude-sonnet-4-6",
        item_effect="fetch_failed",
    )
    assert bandit.summary() == {}


def test_record_shadow_bandit_outcome_records_observed(tmp_path) -> None:
    bandit = PmModelBandit(state_dir=str(tmp_path / "pm-dispatch"))
    _record_shadow_bandit_outcome(
        bandit,
        item_types=["pr_update"],
        repo="gptme/gptme-contrib",
        model="claude-sonnet-4-6",
        item_effect=EFFECT_OBSERVED,
    )
    summary = bandit.summary()
    assert "pr-review" in summary
    assert summary["pr-review"]["claude-sonnet-4-6"]["selections"] == 1


def test_record_shadow_bandit_outcome_zero_for_none(tmp_path) -> None:
    bandit = PmModelBandit(state_dir=str(tmp_path / "pm-dispatch"))
    _record_shadow_bandit_outcome(
        bandit,
        item_types=["ci_failure"],
        repo="gptme/gptme",
        model="claude-sonnet-4-6",
        item_effect=EFFECT_NONE,
    )
    summary = bandit.summary()
    arm = summary["ci-fix"]["claude-sonnet-4-6"]
    assert arm["selections"] == 1
    assert arm["mean"] < 0.5


def test_run_work_file_records_shadow_bandit_outcome(tmp_path, monkeypatch) -> None:
    """Flag on → live path writes bandit-state.json. Prevents a repeat of
    #1519 stripping this as dead code because the env was never set."""
    monkeypatch.setenv("BOB_PM_BANDIT_SHADOW", "1")
    monkeypatch.setattr(
        "gptme_runloops.run_item.run_post_session",
        lambda *args, **kwargs: EFFECT_OBSERVED,
    )
    (tmp_path / "monitoring-rules.md").write_text("RULES CONTENT")
    item = make_item()
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("rev-parse", stdout="abc123\n")
    run_cmd.on(
        "gh", stdout='{"state": "OPEN", "headRefOid": "AA", "mergeCommit": null}'
    )
    hooks = make_hooks(
        run_cmd=run_cmd,
        merge_lifecycle_io=FakeLifecycleIO(status="in-progress"),
        claim_tool=["fake-coordination"],
    )
    rc = run_work_file(
        work_file,
        config,
        hooks,
        backend="claude-code",
        model="claude-sonnet-4-6",
        lane="slow",
        dispatch_id="unit-1",
        slot_key="gptme/gptme-contrib#1234",
    )
    assert rc == 0
    state_file = tmp_path / "state-dir" / "pm-dispatch" / "bandit-state.json"
    assert state_file.is_file(), "shadow bandit must persist an observation"
    reloaded = PmModelBandit(state_dir=str(tmp_path / "state-dir" / "pm-dispatch"))
    assert reloaded.summary()


def test_run_work_file_claim_denied_skips_and_exits_zero(tmp_path) -> None:
    item = make_item()
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("work-claim", returncode=1)
    hooks = make_hooks(run_cmd=run_cmd, claim_tool=["fake-coordination"])
    rc = run_work_file(work_file, config, hooks, backend="claude-code")
    assert rc == 0
    assert run_cmd.find("/fake/run.sh") == []
    rows = _ledger_rows(config)
    skipped = [r for r in rows if r["phase"] == "skipped_claimed"]
    assert len(skipped) == 1
    assert skipped[0]["note"] == "coordination_claim_denied:gptme/gptme-contrib#1234"


@pytest.mark.parametrize("mail", [True, False])
@pytest.mark.parametrize("slot_key", ["", "gptme/gptme-contrib#thread-7"])
def test_a_denied_claim_does_not_suppress_an_agent_message(
    tmp_path, cooldown_dir, monkeypatch, slot_key, mail
) -> None:
    """The claim holder never saw the message, so the next cycle must re-send it."""
    types = ["agent_msg_reply", "pr_update"] if mail else ["pr_update"]
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    name = "thread-7" if slot_key else "1234"
    marker = cooldown_dir / f"gptme-gptme-contrib-{name}.event"
    marker.write_text("fingerprint")
    run_cmd = FakeRunCmd()
    run_cmd.on("work-claim", returncode=1)
    rc = run_work_file(
        _write_work_file(tmp_path, make_item(types=types)),
        make_config(tmp_path),
        make_hooks(run_cmd=run_cmd, claim_tool=["fake-coordination"]),
        backend="claude-code",
        slot_key=slot_key,
    )
    assert rc == 0
    assert run_cmd.find("/fake/run.sh") == []
    assert marker.exists() is not mail


def test_a_claim_tool_that_always_fails_cannot_redeliver_forever(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    """A broken claim tool reads as a denial; the stamp reset is capped."""
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    marker = cooldown_dir / "gptme-gptme-contrib-1234.event"
    run_cmd = FakeRunCmd()
    run_cmd.on("work-claim", returncode=1)
    work_file = _write_work_file(tmp_path, make_item(types=["agent_msg_reply"]))
    survived = []
    for _ in range(4):
        marker.write_text("fingerprint")
        run_work_file(
            work_file,
            make_config(tmp_path),
            make_hooks(run_cmd=run_cmd, claim_tool=["fake-coordination"]),
            backend="claude-code",
        )
        survived.append(marker.exists())
    # Two redeliveries are allowed; the third denial keeps the stamp.
    assert survived[:3] == [False, False, True]


def test_run_work_file_unwrapped_runner_env_valueerror_exits_78(
    tmp_path, monkeypatch
) -> None:
    """A plain ``ValueError`` from the resolver stays fail-closed.

    The resolver wraps its own failures in ``RunnerEnvContractError`` (a
    ``ValueError`` subclass), but the catch site must not narrow to the
    subclass: an unwrapped resolution failure has to exit 78 before locking
    rather than escape as a traceback (gptme-contrib#2341 consensus review).
    """
    from gptme_runloops import run_item

    item = make_item()
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)

    def _raise(_config, _backend):
        raise ValueError("runner_env.mode is unknown")

    monkeypatch.setattr(run_item, "_resolve_runner_base_env", _raise)
    run_cmd = FakeRunCmd()
    rc = run_work_file(
        work_file, config, make_hooks(run_cmd=run_cmd), backend="claude-code"
    )
    assert rc == 78
    assert run_cmd.find("/fake/run.sh") == []


def test_run_work_file_lock_busy_exits_zero(tmp_path) -> None:
    import fcntl

    item = make_item()
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    lock_file, _ = derive_lock_paths(config, "k")
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        run_cmd = FakeRunCmd()
        rc = run_work_file(
            work_file,
            config,
            make_hooks(run_cmd=run_cmd),
            backend="claude-code",
            slot_key="k",
        )
        assert rc == 0
        assert run_cmd.find("/fake/run.sh") == []
    finally:
        os.close(fd)


def test_run_work_file_propagates_session_exit_code(tmp_path) -> None:
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=124)
    rc = run_work_file(work_file, config, make_hooks(run_cmd=run_cmd), backend="codex")
    assert rc == 124
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    # Timeouts are NOT counted as failures (worker.sh:100-104 elif chain)
    assert completed["failures"] == 0


def test_timeout_is_not_counted_as_a_success(tmp_path) -> None:
    """A hard-killed worker (exit 124) must not appear in `successes`.

    Measured on state/project-monitoring-dispatch.jsonl 2026-08-11: all 17 rows
    with exit_code 124 recorded successes=1, failures=0, outcome="failed" — a
    row that is simultaneously a success and a failure. Every metric summing
    `successes` over-counted by those rows.
    """
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=124)

    assert (
        run_work_file(work_file, config, make_hooks(run_cmd=run_cmd), backend="codex")
        == 124
    )

    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["successes"] == 0
    assert completed["failures"] == 0  # still not a quality failure
    assert (
        completed["timeouts"] == 1
    )  # timed-out item is persisted so the row is self-describing
    assert completed["exit_code"] == 124
    assert completed["outcome"] == "failed"


def test_run_work_file_counts_failures(tmp_path) -> None:
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=3)
    rc = run_work_file(work_file, config, make_hooks(run_cmd=run_cmd), backend="codex")
    assert rc == 3
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["failures"] == 1 and completed["successes"] == 0


def test_run_work_file_records_subscription_disabled_as_cc_auth(tmp_path) -> None:
    """A disabled CC subscription is slot infra, not failed PR work."""
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    session_ref: Path | None = None

    def run_cmd(argv, **kwargs):
        nonlocal session_ref
        argv = [str(arg) for arg in argv]
        if "/fake/run.sh" in argv:
            session_id = kwargs["env"]["CC_SESSION_ID"]
            log = tmp_path / "subscription-disabled.jsonl"
            log.write_text(
                json.dumps(
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": True,
                        "terminal_reason": "api_error",
                        "api_error_status": 403,
                        "result": (
                            "Your organization has disabled Claude subscription "
                            "access for Claude Code · Use an Anthropic API key "
                            "instead, or ask your admin to enable access"
                        ),
                        "num_turns": 1,
                        "total_cost_usd": 0,
                    }
                )
                + "\n"
            )
            session_ref = Path("/tmp") / f"cc-session-log-ref-{session_id}.txt"
            session_ref.write_text(str(log))
            return subprocess.CompletedProcess(argv, 1, "", "")
        stdout = "abc123\n" if "rev-parse" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    try:
        rc = run_work_file(
            work_file,
            config,
            make_hooks(run_cmd=run_cmd),
            backend="claude-code",
        )
    finally:
        if session_ref is not None:
            session_ref.unlink(missing_ok=True)

    assert rc == 1
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["infra_failure"] == "cc_auth"


# --- Outcome-verification invariant (symptom tests) ---
#
# The failure class: a worker exits non-zero while its ledger row says
# `completed`, so nothing retries and nothing alerts (gptme/gptme#3468).
# The invariant: the recorded outcome is DERIVED from exit status and
# observable effect, never asserted by the phase alone.


def test_completed_row_does_not_record_success_when_worker_exits_nonzero(
    tmp_path,
) -> None:
    """THE symptom test: run a worker that exits 1, assert no recorded success."""
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=1)

    rc = run_work_file(work_file, config, make_hooks(run_cmd=run_cmd), backend="codex")

    assert rc == 1
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["exit_code"] == 1
    assert completed["outcome"] == "failed"
    assert completed["outcome"] != "succeeded"


def test_timeout_exit_is_recorded_as_failed_despite_zero_failures(tmp_path) -> None:
    """The nastiest shape: exit 124 is deliberately NOT counted as a failure.

    Before the derived outcome existed, such a row carried `failures: 0` and
    was indistinguishable from a clean run — the ledger's only failure signal
    said everything was fine while the worker had timed out.
    """
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=124)

    rc = run_work_file(work_file, config, make_hooks(run_cmd=run_cmd), backend="codex")

    assert rc == 124
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    # Item accounting still says "no failures" (worker.sh:100-104 parity) ...
    assert completed["failures"] == 0
    # ... but the exit status is recorded and the outcome derived from it.
    assert completed["exit_code"] == 124
    assert completed["outcome"] == "failed"


def test_clean_run_records_verified_success(tmp_path) -> None:
    (tmp_path / "monitoring-rules.md").write_text("RULES CONTENT")
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()

    rc = run_work_file(work_file, config, make_hooks(run_cmd=run_cmd), backend="codex")

    assert rc == 0
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["exit_code"] == 0
    assert completed["outcome"] == "succeeded"


def _effect_hooks(run_cmd: FakeRunCmd, *, head_after: str) -> RunItemHooks:
    """Hooks that write a real record and report a given post-session PR head."""
    return make_hooks(
        run_cmd=run_cmd,
        make_record=lambda **kw: dict(kw),
        fetch_pr_snapshot=lambda repo, num: {
            "state": "OPEN",
            "headRefOid": head_after,
            "mergeCommit": "",
        },
        merge_lifecycle_io=FakeLifecycleIO(),
    )


def test_clean_exit_that_pushed_nothing_is_not_recorded_as_success(tmp_path) -> None:
    """THE #3468 symptom test: worker exits 0, PR head never moves.

    The worker read the findings, made the fix, committed it — and every
    `git push` was rejected by a pre-push guard. Exit 0, log says success,
    nothing reached GitHub. This must not record as a success.
    """
    (tmp_path / "monitoring-rules.md").write_text("RULES CONTENT")
    work_file = _write_work_file(tmp_path, make_item(types=["pr_update"]))
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("rev-parse", stdout="abc123\n")
    # Pre-session snapshot: head is deadbeef ...
    run_cmd.on(
        "gh", stdout='{"state": "OPEN", "headRefOid": "deadbeef", "mergeCommit": null}'
    )
    # ... and after the session it is STILL deadbeef: the push was rejected.
    hooks = _effect_hooks(run_cmd, head_after="deadbeef")

    rc = run_work_file(work_file, config, hooks, backend="claude-code", lane="slow")

    assert rc == 0  # the worker itself was perfectly happy
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["exit_code"] == 0
    assert completed["failures"] == 0
    # ... and yet nothing shipped:
    assert completed["effect"] == "none"
    assert completed["outcome"] == "no_effect"
    assert completed["outcome"] != "succeeded"


def test_push_that_landed_records_observed_effect(tmp_path) -> None:
    (tmp_path / "monitoring-rules.md").write_text("RULES CONTENT")
    work_file = _write_work_file(tmp_path, make_item(types=["pr_update"]))
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("rev-parse", stdout="abc123\n")
    run_cmd.on(
        "gh", stdout='{"state": "OPEN", "headRefOid": "beforeaa", "mergeCommit": null}'
    )
    hooks = _effect_hooks(run_cmd, head_after="after0bb")

    rc = run_work_file(work_file, config, hooks, backend="claude-code", lane="slow")

    assert rc == 0
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["effect"] == "observed"
    assert completed["outcome"] == "succeeded"


def test_non_terminal_phases_never_carry_an_outcome(tmp_path) -> None:
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=1)

    run_work_file(work_file, config, make_hooks(run_cmd=run_cmd), backend="codex")

    for row in _ledger_rows(config):
        if row["phase"] != "completed":
            assert row["outcome"] is None, row


def test_run_work_file_self_merge_skips_session(tmp_path) -> None:
    item = make_item(types=["merge_ready"])
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    io = FakeLifecycleIO(check=SelfMergeCheckResult(eligible=True), merge_ok=True)
    hooks = make_hooks(run_cmd=run_cmd, merge_lifecycle_io=io)
    rc = run_work_file(work_file, config, hooks, backend="claude-code")
    assert rc == 0
    assert io.merged == [("gptme/gptme-contrib", 1234)]
    assert run_cmd.find("/fake/run.sh") == []


def test_run_work_file_promotes_notification_states(tmp_path) -> None:
    config = make_config(tmp_path)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-9999.state").write_text("seen")
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    run_work_file(work_file, config, make_hooks(), backend="claude-code")
    assert (config.state_dir / "notif-9999.state").read_text() == "seen"


def test_run_work_file_post_run_hook_env(tmp_path) -> None:
    item = make_item(types=["notification"], number=0)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("rev-parse", stdout="abc123\n")
    hooks = make_hooks(run_cmd=run_cmd, post_run=["/fake/post-run.sh"])
    run_work_file(work_file, config, hooks, backend="claude-code", lane="fast")
    post_calls = run_cmd.find("/fake/post-run.sh")
    assert len(post_calls) == 1
    env = post_calls[0]["env"]
    assert env["PM_ITEM_COUNT"] == "1"
    assert env["PM_ITEM_SUCCESSES"] == "1"
    assert env["PM_START_COMMIT"] == "abc123"
    assert env["PM_LANE"] == "fast"


# --- Rate limit handling (worker.sh:107-189) ---


def _cc_log(tmp_path: Path, session_id: str, lines: list[dict]) -> Path:
    log = tmp_path / "stream.jsonl"
    log.write_text("".join(json.dumps(entry) + "\n" for entry in lines))
    ref = Path("/tmp") / f"cc-session-log-ref-{session_id}.txt"
    ref.write_text(str(log))
    return log


def _fake_plan(tmp_path, session_id="test-rl-session"):
    return SimpleNamespace(
        session_id=session_id,
        backend="claude-code",
        index=1,
        timeout=900,
        time_desc="~10 minutes",
    )


def test_cc_rate_limit_confirmed_rejection_blocks(tmp_path) -> None:
    config = make_config(tmp_path)
    sid = f"test-rl-{os.getpid()}-a"
    log = _cc_log(
        tmp_path,
        sid,
        [
            {"type": "message"},
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "rejected",
                    "rateLimitType": "seven_day",
                    "resetsAt": 1760000000,
                },
            },
        ],
    )
    plan = _fake_plan(tmp_path, sid)
    assert _handle_cc_rate_limit(plan, config) is True
    block = config.resolved_backend_quota_dir / "claude-code-bob-rate-limited-until.txt"
    assert block.is_file()
    assert not log.exists()  # log + ref removed, like the bash
    assert not (Path("/tmp") / f"cc-session-log-ref-{sid}.txt").exists()


def test_cc_rate_limit_bare_mention_does_not_block(tmp_path) -> None:
    """The 2026-06-14 401-misclassification guard: rateLimitType present but
    no REJECTED event must never write a block file."""
    config = make_config(tmp_path)
    sid = f"test-rl-{os.getpid()}-b"
    _cc_log(
        tmp_path,
        sid,
        [
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"status": "allowed", "rateLimitType": "seven_day"},
            }
        ],
    )
    plan = _fake_plan(tmp_path, sid)
    try:
        assert _handle_cc_rate_limit(plan, config) is False
        assert not config.resolved_backend_quota_dir.exists()
    finally:
        (Path("/tmp") / f"cc-session-log-ref-{sid}.txt").unlink(missing_ok=True)


def test_cc_auth_expiry_is_infra_not_rate_limit(tmp_path) -> None:
    """gptme/gptme#3531 (2026-08-17): 'OAuth session expired and could not be
    refreshed' killed three dispatches in 50 min. It must classify as an
    infra failure (free re-arm) WITHOUT writing a rate-limit block file."""
    config = make_config(tmp_path)
    sid = f"test-rl-{os.getpid()}-c"
    _cc_log(
        tmp_path,
        sid,
        [
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"},
            },
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "result": "Failed to authenticate: OAuth session expired and could not be refreshed",
            },
        ],
    )
    plan = _fake_plan(tmp_path, sid)
    try:
        assert _inspect_cc_failure(plan, config) == (False, "cc_auth")
        assert not config.resolved_backend_quota_dir.exists()
    finally:
        (Path("/tmp") / f"cc-session-log-ref-{sid}.txt").unlink(missing_ok=True)


def test_cc_auth_marker_mid_transcript_is_not_infra(tmp_path) -> None:
    """A tool output mentioning 'Failed to authenticate' (git 401, some cache
    that 'could not be refreshed') followed by an ordinary failure must NOT be
    relabeled cc_auth — that would hand a genuinely broken task a free re-arm."""
    config = make_config(tmp_path)
    sid = f"test-rl-{os.getpid()}-f"
    _cc_log(
        tmp_path,
        sid,
        [
            {
                "type": "user",
                "message": {"content": "remote: Failed to authenticate (git 401)"},
            },
            {
                "type": "rate_limit_event",
                "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour"},
            },
            {
                "type": "result",
                "subtype": "error_max_turns",
                "is_error": True,
                "result": "Reached max turns",
            },
        ],
    )
    plan = _fake_plan(tmp_path, sid)
    try:
        assert _inspect_cc_failure(plan, config) == (False, None)
    finally:
        (Path("/tmp") / f"cc-session-log-ref-{sid}.txt").unlink(missing_ok=True)


def test_cc_auth_expiry_without_rate_limit_field_is_still_infra(tmp_path) -> None:
    config = make_config(tmp_path)
    sid = f"test-rl-{os.getpid()}-d"
    _cc_log(
        tmp_path,
        sid,
        [{"type": "result", "is_error": True, "result": "Failed to authenticate"}],
    )
    plan = _fake_plan(tmp_path, sid)
    try:
        assert _inspect_cc_failure(plan, config) == (False, "cc_auth")
    finally:
        (Path("/tmp") / f"cc-session-log-ref-{sid}.txt").unlink(missing_ok=True)


def test_cc_auth_marker_in_truncated_log_without_result_is_not_infra(tmp_path) -> None:
    """Hard-killed log, no result event, last tool output mentions the marker:
    conservatively NOT infra."""
    config = make_config(tmp_path)
    sid = f"test-rl-{os.getpid()}-g"
    _cc_log(
        tmp_path,
        sid,
        [
            {"type": "assistant", "message": {"content": "running git fetch"}},
            {"type": "user", "message": {"content": "fatal: Failed to authenticate"}},
        ],
    )
    plan = _fake_plan(tmp_path, sid)
    try:
        assert _inspect_cc_failure(plan, config) == (False, None)
    finally:
        (Path("/tmp") / f"cc-session-log-ref-{sid}.txt").unlink(missing_ok=True)


def test_cc_confirmed_rejection_reports_rate_limit_kind(tmp_path) -> None:
    config = make_config(tmp_path)
    sid = f"test-rl-{os.getpid()}-e"
    _cc_log(
        tmp_path,
        sid,
        [
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "status": "rejected",
                    "rateLimitType": "five_hour",
                    "resetsAt": 1760000000,
                },
            }
        ],
    )
    plan = _fake_plan(tmp_path, sid)
    assert _inspect_cc_failure(plan, config) == (True, "cc_rate_limit")


def test_run_work_file_rate_limit_breaks_remaining_items(tmp_path) -> None:
    item1 = make_item(types=["notification"], number=0, title="one")
    item2 = make_item(types=["notification"], number=0, title="two")
    work_file = _write_work_file(tmp_path, item1, item2)
    config = make_config(tmp_path)
    sid_holder: dict[str, str] = {}

    class RateLimitedRunCmd(FakeRunCmd):
        def __call__(self, argv, **kwargs):
            argv_s = [str(a) for a in argv]
            if argv_s[0] == "/fake/run.sh":
                env = kwargs.get("env") or {}
                sid = env.get("CC_SESSION_ID", "")
                sid_holder.setdefault("sid", sid)
                log = tmp_path / f"stream-{sid}.jsonl"
                log.write_text(
                    json.dumps(
                        {
                            "type": "rate_limit_event",
                            "rate_limit_info": {
                                "status": "rejected",
                                "rateLimitType": "seven_day",
                                "resetsAt": 0,
                            },
                        }
                    )
                    + "\n"
                )
                (Path("/tmp") / f"cc-session-log-ref-{sid}.txt").write_text(str(log))
                self.calls.append({"argv": argv_s, **kwargs})
                return subprocess.CompletedProcess(argv_s, 1, "", "")
            return super().__call__(argv, **kwargs)

    run_cmd = RateLimitedRunCmd()
    rc = run_work_file(
        work_file, config, make_hooks(run_cmd=run_cmd), backend="claude-code"
    )
    assert rc == 1
    # Only ONE runner call — the second item was skipped after the rejection
    assert len(run_cmd.find("/fake/run.sh")) == 1
    block = config.resolved_backend_quota_dir / "claude-code-bob-rate-limited-until.txt"
    assert block.is_file()


# --- Trajectory resolution (worker.sh:196-300) ---


def test_trajectory_cc_stream_log_over_floor(tmp_path) -> None:
    sid = f"test-traj-{os.getpid()}"
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted="/predicted/stub.jsonl",
            started_epoch=0,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
        )
        assert got == str(log)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_prefers_durable_projects_jsonl(tmp_path) -> None:
    """The canonical projects JSONL wins over the ephemeral /tmp stream log."""
    sid = f"test-traj-durable-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    predicted.write_text("y" * 6000)
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=0,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
        )
        assert got == str(predicted)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_stale_projects_jsonl_falls_back_to_stream_log(
    tmp_path,
) -> None:
    """A predicted JSONL older than the run is stale; prefer the fresh stream log.

    A reused session id can leave a previous run's projects JSONL on disk. The
    mtime guard keeps that stale transcript from being recorded as this run's.
    """
    sid = f"test-traj-stale-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    predicted.write_text("y" * 6000)
    old = 1_700_000_000
    os.utime(predicted, (old, old))
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=old + 100,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
        )
        assert got == str(log)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_same_second_projects_jsonl_falls_back_to_stream_log(
    tmp_path,
) -> None:
    """A predicted JSONL with mtime == started_epoch is a same-second leftover.

    run_salt is int(time.time()), so a retry in the same second reuses the
    session id. The previous run's JSONL can have mtime == this run's start
    second; the strict `>` guard falls back to the stream log rather than
    recording the leftover as this run's trajectory.
    """
    sid = f"test-traj-same-sec-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    predicted.write_text("y" * 6000)
    now = 1_800_000_000
    os.utime(predicted, (now, now))
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=now,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
        )
        assert got == str(log)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_snapshot_missing_fresh_write_accepted(
    tmp_path,
) -> None:
    """A JSONL created during the run (fresh) is this run's durable file."""
    sid = f"test-traj-snap-new-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    now = 1_800_000_000
    predicted.write_text("y" * 6000)
    os.utime(predicted, (now + 5, now + 5))
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=now,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
            cc_predicted_pre=None,
            cc_snapshotted=True,
        )
        assert got == str(predicted)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_snapshot_missing_same_second_rejects_leftover(
    tmp_path,
) -> None:
    """No baseline and mtime == started_epoch: prefer the stream log, not a leftover."""
    sid = f"test-traj-snap-same-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    now = 1_800_000_000
    predicted.write_text("y" * 6000)
    os.utime(predicted, (now, now))
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=now,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
            cc_predicted_pre=None,
            cc_snapshotted=True,
        )
        assert got == str(log)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_snapshot_mutated_same_second_accepted(
    tmp_path,
) -> None:
    """A baseline present then mutated is this run's file, even in the start second."""
    sid = f"test-traj-snap-mut-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    now = 1_800_000_000
    predicted.write_text("y" * 6000)
    os.utime(predicted, (now, now))
    pre = snapshot_cc_predicted(str(predicted))
    # The run appends to the pre-existing file; mtime stays in the start second.
    predicted.write_text("y" * 7000)
    os.utime(predicted, (now, now))
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=now,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
            cc_predicted_pre=pre,
            cc_snapshotted=True,
        )
        assert got == str(predicted)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_snapshot_unchanged_rejects_leftover(
    tmp_path,
) -> None:
    """An unchanged pre-run JSONL is leftover even with a fresh-looking mtime."""
    sid = f"test-traj-snap-left-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    predicted.write_text("y" * 6000)
    pre = snapshot_cc_predicted(str(predicted))
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=0,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
            cc_predicted_pre=pre,
            cc_snapshotted=True,
        )
        assert got == str(log)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_small_projects_jsonl_falls_back_to_stream_log(
    tmp_path,
) -> None:
    """A predicted JSONL under the size floor is a stub; prefer the stream log."""
    sid = f"test-traj-tiny-{os.getpid()}"
    predicted = tmp_path / "projects" / f"{sid}.jsonl"
    predicted.parent.mkdir()
    predicted.write_text("y" * 100)
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 6000)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted=str(predicted),
            started_epoch=0,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
        )
        assert got == str(log)
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_cc_under_floor_keeps_predicted(tmp_path) -> None:
    sid = f"test-traj-small-{os.getpid()}"
    log = tmp_path / "stream.jsonl"
    log.write_text("x" * 100)
    ref = Path("/tmp") / f"cc-session-log-ref-{sid}.txt"
    ref.write_text(str(log))
    try:
        got = resolve_backend_trajectory(
            "claude-code",
            sid,
            predicted="/predicted/stub.jsonl",
            started_epoch=0,
            copilot_state_dir=tmp_path,
            codex_sessions_dir=tmp_path,
            copilot_pre=None,
            codex_pre=None,
        )
        assert got == "/predicted/stub.jsonl"
    finally:
        ref.unlink(missing_ok=True)


def test_trajectory_copilot_snapshot_diff(tmp_path) -> None:
    state = tmp_path / "copilot-state"
    (state / "old-uuid").mkdir(parents=True)
    (state / "old-uuid" / "events.jsonl").write_text("old")
    pre = snapshot_copilot_dirs(state)
    (state / "new-uuid").mkdir()
    new_events = state / "new-uuid" / "events.jsonl"
    new_events.write_text("new session events")
    got = resolve_backend_trajectory(
        "copilot-cli",
        "sid",
        predicted="",
        started_epoch=0,
        copilot_state_dir=state,
        codex_sessions_dir=tmp_path,
        copilot_pre=pre,
        codex_pre=None,
    )
    assert got == str(new_events)


def test_trajectory_copilot_mtime_filter(tmp_path) -> None:
    state = tmp_path / "copilot-state"
    state.mkdir()
    pre = snapshot_copilot_dirs(state)
    (state / "new-uuid").mkdir()
    stale = state / "new-uuid" / "events.jsonl"
    stale.write_text("stale")
    os.utime(stale, (1000, 1000))  # long before started_epoch
    got = resolve_backend_trajectory(
        "copilot-cli",
        "sid",
        predicted="",
        started_epoch=2_000_000_000,
        copilot_state_dir=state,
        codex_sessions_dir=tmp_path,
        copilot_pre=pre,
        codex_pre=None,
    )
    assert got == ""


def test_trajectory_gptme_uses_run_sh_sentinel(tmp_path) -> None:
    trajectory = tmp_path / "gptme-conversation.jsonl"
    trajectory.write_text('{"role": "assistant"}\n')
    (tmp_path / "gptme-traj-session-123.path").write_text(str(trajectory) + "\n")

    got = resolve_backend_trajectory(
        "gptme",
        "session-123",
        predicted="",
        started_epoch=0,
        copilot_state_dir=tmp_path,
        codex_sessions_dir=tmp_path,
        copilot_pre=None,
        codex_pre=None,
        tmp_dir=tmp_path,
    )

    assert got == str(trajectory)


@pytest.mark.parametrize("source", ["ref", "durable", "published_ref"])
@pytest.mark.parametrize("change", ["unchanged", "modified", "created"])
@pytest.mark.parametrize("relative_root", [False, True])
def test_gptme_same_second_trajectory_requires_current_write(
    tmp_path, monkeypatch, source: str, change: str, relative_root: bool
) -> None:
    monkeypatch.chdir(tmp_path)
    log_root = Path("logs") if relative_root else tmp_path / "logs"
    trajectory = (
        log_root / "gptme-logs-sid" / "session" / "conversation.jsonl"
        if source in ("durable", "published_ref")
        else tmp_path / "conversation.jsonl"
    )
    trajectory.parent.mkdir(parents=True, exist_ok=True)
    ref = tmp_path / "gptme-traj-sid.path"
    if change != "created":
        trajectory.write_text('{"role": "error", "content": "401"}\n')
        os.utime(trajectory, (1000, 1000))
        if source == "ref":
            ref.write_text(str(trajectory))
    pre = snapshot_gptme_trajectories("sid", log_root, tmp_dir=tmp_path)
    if change != "unchanged":
        trajectory.write_text('{"role": "error", "content": "status 429"}\n')
        # Same second AND identical timestamp: size change still proves a write.
        os.utime(trajectory, (1000, 1000))
    if source in ("ref", "published_ref"):
        # Republishing a pointer alone does not make its target current.
        ref.write_text(str(trajectory.resolve()))

    got = resolve_backend_trajectory(
        "gptme",
        "sid",
        predicted="",
        started_epoch=1000,
        copilot_state_dir=tmp_path,
        codex_sessions_dir=tmp_path,
        copilot_pre=None,
        codex_pre=None,
        tmp_dir=tmp_path,
        gptme_log_root=log_root,
        gptme_pre=pre,
    )

    expected_path = (
        trajectory.resolve() if source in ("ref", "published_ref") else trajectory
    )
    assert got == ("" if change == "unchanged" else str(expected_path))


def test_gptme_snapshot_unreadable_reference_is_unknown(tmp_path, monkeypatch) -> None:
    ref = tmp_path / "gptme-traj-sid.path"
    ref.write_text("old target")
    original_read = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == ref:
            raise PermissionError("unreadable reference")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert snapshot_gptme_trajectories("sid", tmp_path, tmp_dir=tmp_path) is None


def test_trajectory_gptme_ignores_missing_sentinel_target(tmp_path) -> None:
    (tmp_path / "gptme-traj-session-123.path").write_text(
        str(tmp_path / "missing.jsonl") + "\n"
    )

    got = resolve_backend_trajectory(
        "gptme",
        "session-123",
        predicted="",
        started_epoch=0,
        copilot_state_dir=tmp_path,
        codex_sessions_dir=tmp_path,
        copilot_pre=None,
        codex_pre=None,
        tmp_dir=tmp_path,
    )

    assert got == ""


def test_trajectory_gptme_durable_fallback_when_sentinel_missing(tmp_path) -> None:
    """When the /tmp sentinel is gone, search the durable gptme-runs dir."""
    log_root = tmp_path / "gptme-runs"
    session_dir = log_root / "gptme-logs-session-456"
    session_subdir = session_dir / "run-default-20260930-session-456"
    session_subdir.mkdir(parents=True)
    trajectory = session_subdir / "conversation.jsonl"
    trajectory.write_text('{"role": "assistant"}\n')
    started_epoch = 2_000_000_000
    os.utime(trajectory, (started_epoch + 1, started_epoch + 1))

    got = resolve_backend_trajectory(
        "gptme",
        "session-456",
        predicted="",
        started_epoch=started_epoch,
        copilot_state_dir=tmp_path,
        codex_sessions_dir=tmp_path,
        copilot_pre=None,
        codex_pre=None,
        tmp_dir=tmp_path,  # no sentinel file here
        gptme_log_root=log_root,
    )

    assert got == str(trajectory)


def test_trajectory_gptme_durable_fallback_rejects_stale_same_session(
    tmp_path,
) -> None:
    """A leftover conversation.jsonl from an earlier run must not be adopted.

    The session id can repeat across runs (uuid5 with a second-resolution
    salt), so the fallback must only accept files written after this run
    started — otherwise it records a stale trajectory, the exact
    misattribution this fallback exists to avoid.
    """
    log_root = tmp_path / "gptme-runs"
    session_dir = log_root / "gptme-logs-session-789"
    stale_subdir = session_dir / "run-default-20260930-prior-session-789"
    stale_subdir.mkdir(parents=True)
    stale = stale_subdir / "conversation.jsonl"
    stale.write_text('{"role": "assistant", "from": "prior run"}\n')
    os.utime(stale, (1000, 1000))  # long before started_epoch

    got = resolve_backend_trajectory(
        "gptme",
        "session-789",
        predicted="",
        started_epoch=2_000_000_000,
        copilot_state_dir=tmp_path,
        codex_sessions_dir=tmp_path,
        copilot_pre=None,
        codex_pre=None,
        tmp_dir=tmp_path,  # no sentinel file here
        gptme_log_root=log_root,
    )

    assert got == ""


def test_trajectory_gptme_durable_fallback_prefers_this_run_over_stale(
    tmp_path,
) -> None:
    """With both a stale and a current-run file, the current one wins."""
    log_root = tmp_path / "gptme-runs"
    session_dir = log_root / "gptme-logs-session-790"
    stale_subdir = session_dir / "run-default-20260930-prior-session-790"
    fresh_subdir = session_dir / "run-default-20261001-session-790"
    stale_subdir.mkdir(parents=True)
    fresh_subdir.mkdir(parents=True)
    stale = stale_subdir / "conversation.jsonl"
    stale.write_text('{"role": "assistant", "from": "prior run"}\n')
    fresh = fresh_subdir / "conversation.jsonl"
    fresh.write_text('{"role": "assistant", "from": "this run"}\n')
    started_epoch = 2_000_000_000
    os.utime(stale, (1000, 1000))
    os.utime(fresh, (started_epoch + 5, started_epoch + 5))

    got = resolve_backend_trajectory(
        "gptme",
        "session-790",
        predicted="",
        started_epoch=started_epoch,
        copilot_state_dir=tmp_path,
        codex_sessions_dir=tmp_path,
        copilot_pre=None,
        codex_pre=None,
        tmp_dir=tmp_path,  # no sentinel file here
        gptme_log_root=log_root,
    )

    assert got == str(fresh)


def test_trajectory_codex_snapshot_diff_newest_wins(tmp_path) -> None:
    sessions = tmp_path / "codex-sessions" / "2026" / "07" / "11"
    sessions.mkdir(parents=True)
    old = sessions / "rollout-old.jsonl"
    old.write_text("old")
    pre = snapshot_codex_rollouts(tmp_path / "codex-sessions")
    a = sessions / "rollout-a.jsonl"
    a.write_text("a")
    os.utime(a, (2000, 2000))
    b = sessions / "rollout-b.jsonl"
    b.write_text("b")
    os.utime(b, (3000, 3000))
    got = resolve_backend_trajectory(
        "codex",
        "sid",
        predicted="",
        started_epoch=0,
        copilot_state_dir=tmp_path,
        codex_sessions_dir=tmp_path / "codex-sessions",
        copilot_pre=None,
        codex_pre=pre,
    )
    assert got == str(b)


# --- Post-session composition (worker.sh order, fake collaborators) ---


def _post_session_fixture(
    tmp_path, *, exit_code=0, types=("pr_update",), item_kwargs=None
):
    config = make_config(tmp_path)
    config.resolved("records_dir", "records").mkdir(parents=True, exist_ok=True)
    item = make_item(types=list(types), **(item_kwargs or {}))
    run_cmd = FakeRunCmd()

    def fake_post_session(**kwargs):
        return SimpleNamespace(
            record=SimpleNamespace(
                to_dict=lambda: {
                    "harness": kwargs["harness"],
                    "model": kwargs["model"],
                    "run_type": "monitoring",
                    "category": "pm-react",
                    "outcome": "unknown",
                    "session_id": kwargs["session_id"],
                    "duration_seconds": kwargs["duration_seconds"],
                    "deliverables": [],
                }
            ),
            grade=None,
        )

    def fake_build_worker_result(**kwargs):
        return {
            "status": "completed",
            "schema_version": 1,
            "git_refs": {},
            "task": {"intended_category": kwargs.get("intended_category")},
            "artifact_paths": {"draft_path": "x"},
        }

    latency_calls: list[dict] = []

    hooks = RunItemHooks(
        runner=["/fake/run.sh"],
        run_cmd=run_cmd,
        post_session=fake_post_session,
        make_store=lambda d: object(),
        make_record=lambda **kw: dict(kw),
        build_worker_result=fake_build_worker_result,
        write_worker_result=lambda path, manifest: Path(path).write_text(
            json.dumps(manifest), encoding="utf-8"
        ),
        load_worker_result=lambda path: json.loads(
            Path(path).read_text(encoding="utf-8")
        ),
        append_latency_records=lambda **kw: latency_calls.append(kw),
        fetch_pr_snapshot=lambda repo, num: {
            "state": "MERGED",
            "headRefOid": "bb" * 20,
            "mergeCommit": "cc" * 20,
        },
        delivery_check=["/fake/check-delivery.py"],
        wait_merge_gate=["/fake/gate.py"],
        wait_merge_helper=["/fake/wait-merge.sh"],
        arc_manager=["/fake/arc.py"],
    )
    lifecycle = LifecycleResult()
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend="claude-code",
        model="claude-sonnet-4-6",
        monitoring_rules="RULES",
        lifecycle=lifecycle,
        arc=ArcInfo(arc_id="arc-1", hint="h", sessions=2),
        run_salt=1,
        records_dir=config.records_dir,
        runner=hooks.runner,
        sysprompt_file="",
    )
    from gptme_runloops.run_item import RunItemOutcome

    outcome = RunItemOutcome(
        exit_code=exit_code,
        duration_seconds=42,
        started_epoch=1720000000,
        started_iso="2026-07-11T10:00:00+00:00",
        trajectory_path="",
        pr_before_json='{"state": "OPEN", "headRefOid": "aa", "mergeCommit": null}',
        latency_context_json="[]",
        ack_result_json="",
    )
    return config, item, plan, outcome, hooks, run_cmd, latency_calls


def test_post_session_happy_path_composition(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, latency_calls = _post_session_fixture(
        tmp_path
    )
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')
    run_cmd.on("/fake/gate.py", returncode=0, stdout='{"decision": "go"}')
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "gptme-gptme-contrib-pr-1234-update.state").write_text(
        "s"
    )

    run_post_session(plan, item, outcome, config, hooks)

    record = json.loads(Path(plan.record_file).read_text(encoding="utf-8"))
    assert record["harness"] == "claude-code"
    assert record["timeout_seconds"] == plan.timeout
    # PR-state diff folded in (fetch fake says MERGED, head advanced)
    assert record["pr_state_after"] == "MERGED"
    assert record["pr_head_oid_before"] == "aa"
    # Worker-result manifest written + reflected
    assert record["worker_status"] == "completed"
    assert Path(record["worker_result_path"]).is_file()
    # Latency append got the pass-through outcome
    assert latency_calls[0]["outcome"] == "handled"
    assert latency_calls[0]["session_id"] == plan.session_id
    # Wait-merge helper ran with the policy env
    helper_calls = run_cmd.find("/fake/wait-merge.sh")
    assert len(helper_calls) == 1
    assert helper_calls[0]["env"]["WORKSPACE_REPO"] == "ErikBjare/bob"
    assert helper_calls[0]["env"]["PR_ADDRESS_TRIGGER"] == "auto-monitoring"
    # Gate log entry appended
    gate_rows = [
        json.loads(line)
        for line in config.resolved_wait_merge_gate_log.read_text().splitlines()
    ]
    assert gate_rows[0]["pr_number"] == 1234
    assert gate_rows[0]["gate_exit_code"] == 0
    # Arc updated and auto-closed (record says MERGED)
    arc_calls = [c["argv"] for c in run_cmd.find("/fake/arc.py")]
    assert arc_calls[0][1] == "update"
    assert arc_calls[-1][1:] == ["close", "arc-1"]
    # State promoted
    assert (config.state_dir / "gptme-gptme-contrib-pr-1234-update.state").is_file()


def test_post_session_fallback_on_post_session_failure(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=3, types=("notification",)
    )

    def broken_post_session(**kwargs):
        raise RuntimeError("store exploded")

    hooks.post_session = broken_post_session
    hooks.legacy_record_append = ["/fake/session-records.py"]
    run_post_session(plan, item, outcome, config, hooks)

    # Legacy subprocess appender invoked with the fallback outcome
    legacy = run_cmd.find("/fake/session-records.py")
    assert len(legacy) == 1
    argv = legacy[0]["argv"]
    assert argv[argv.index("--outcome") + 1] == "failed"  # exit 3 → failed
    # Fallback record written via make_record
    record = json.loads(Path(plan.record_file).read_text(encoding="utf-8"))
    assert record["outcome"] == "failed"
    assert record["exit_code"] == 3
    assert record["session_id"] == plan.session_id


def test_post_session_timeout_records_unknown(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=124, types=("notification",)
    )
    hooks.post_session = None  # force the fallback path
    run_post_session(plan, item, outcome, config, hooks)
    record = json.loads(Path(plan.record_file).read_text(encoding="utf-8"))
    # NOTE(parity): timeout (124) records as "unknown", not failed
    assert record["outcome"] == "unknown"


@pytest.mark.parametrize("lock_busy_exit", [75, 76])
def test_post_session_lock_busy_exit_is_not_recorded_as_failure(
    tmp_path, lock_busy_exit
) -> None:
    """Exit 75/76 (scoped-lock / lock-busy) is a transient defer, not a failure.

    Regression: the arc record labelled it "failed" with an "inspect the failed
    run" hint, so the next session chased a non-failure (gptme-contrib#1692,
    2026-09-19). 75/76 are the fleet's lock conventions and are declared as
    SuccessExitStatus in project-monitoring-lib.sh.
    """
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=lock_busy_exit, types=("notification",)
    )
    run_post_session(plan, item, outcome, config, hooks)

    arc_calls = [c["argv"] for c in run_cmd.find("/fake/arc.py")]
    update = next(c for c in arc_calls if c[1] == "update")
    delta = update[update.index("--progress-delta") + 1]
    hint = update[update.index("--next-step-hint") + 1]
    assert "lock-busy" in delta
    assert "failed" not in delta
    assert "failed" not in hint
    assert "no investigation needed" in hint


def test_post_session_orphan_delivery_latency_outcome(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, latency_calls = _post_session_fixture(
        tmp_path
    )
    run_cmd.on(
        "/fake/check-delivery.py",
        stdout='{"outcome": "orphan_no_delivery", "needs_fallback_reply": true, '
        '"fallback_reply_posted": false}',
    )
    run_cmd.on("/fake/gate.py", returncode=1)
    run_post_session(plan, item, outcome, config, hooks)
    assert latency_calls[0]["outcome"] == "orphan_no_delivery"


def test_post_session_orphan_delivery_rolls_back_instead_of_promoting(
    tmp_path, cooldown_dir
) -> None:
    """A session that delivered no reply must not consume the item's state.

    Regression: the runloops port of worker.sh:661-676 promoted unconditionally,
    so a failed delivery advanced the activity-gate cooldown AND left the
    dispatcher's launch-stamped `.event` fingerprint in place — suppressing the
    item for the 6h event-unchanged TTL with nothing ever having replied.
    """
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(tmp_path)
    run_cmd.on(
        "/fake/check-delivery.py",
        stdout='{"outcome": "orphan_no_delivery", "needs_fallback_reply": true, '
        '"fallback_reply_posted": false}',
    )
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "gptme-gptme-contrib-pr-1234-update.state").write_text(
        "s"
    )
    (cooldown_dir / "gptme-gptme-contrib-1234.event").write_text("fingerprint")

    run_post_session(plan, item, outcome, config, hooks)

    assert not (config.state_dir / "gptme-gptme-contrib-pr-1234-update.state").exists()
    assert not (cooldown_dir / "gptme-gptme-contrib-1234.event").exists()


def test_post_session_timed_out_worker_does_not_consume_notification_state(
    tmp_path, cooldown_dir
) -> None:
    """A worker killed at its time budget (exit 124) handled nothing; promoting
    the item's notif state would make the gate treat the mention as done
    (ActivityWatch/activitywatch#1402, 2026-08-20). PR-side state still
    promotes; the notification thread must stay re-emittable even after the
    end-of-run blanket promotion."""
    from gptme_runloops.run_item import promote_notification_states

    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=124
    )
    outcome.timed_out = True
    # A killed worker has no verified delivery (the check cannot attribute a reply).
    run_cmd.on("/fake/check-delivery.py", returncode=1, stdout="")
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "gptme-gptme-contrib-pr-1234-update.state").write_text(
        "s"
    )
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("2026-08-20T09:31:35Z")
    (config.pending_state_dir / "notif-777.map").write_text("gptme/gptme-contrib#9999")
    (config.pending_state_dir / "notif-777.state").write_text("other-item")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    assert (config.state_dir / "gptme-gptme-contrib-pr-1234-update.state").exists()
    assert not (config.state_dir / "notif-555.state").exists()
    assert not (config.pending_state_dir / "notif-555.state").exists()
    # a sibling's emitted-but-unhandled thread is left alone, not promoted
    assert not (config.state_dir / "notif-777.state").exists()
    assert (config.pending_state_dir / "notif-777.state").exists()


def test_post_session_clean_exit_with_unverified_delivery_does_not_consume_notification_state(
    tmp_path, cooldown_dir
) -> None:
    """A clean worker exit cannot compensate for a broken delivery check."""
    from gptme_runloops.run_item import promote_notification_states

    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path,
        item_kwargs={
            "notification_states": [{"id": "555", "updated_at": "2026-08-20T09:31:35Z"}]
        },
    )
    run_cmd.on("/fake/check-delivery.py", returncode=1, stdout="")
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    assert not (config.state_dir / "notif-555.state").exists()
    assert not (config.pending_state_dir / "notif-555.state").exists()


def test_post_session_unverified_delivery_honors_redelivery_cap(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    """A persistently broken delivery check must not re-emit forever."""
    monkeypatch.setenv("PM_SLOT_KEY", "gptme/gptme-contrib#1234")
    monkeypatch.setenv("PM_MAX_REDELIVERY_ATTEMPTS", "1")
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(tmp_path)
    run_cmd.on("/fake/check-delivery.py", returncode=1, stdout="")
    run_cmd.on("/fake/gate.py", returncode=1)
    event_marker = cooldown_dir / "gptme-gptme-contrib-1234.event"

    def stage_notification() -> None:
        config.pending_state_dir.mkdir(parents=True, exist_ok=True)
        (config.pending_state_dir / "notif-555.map").write_text(
            "gptme/gptme-contrib#1234"
        )
        (config.pending_state_dir / "notif-555.state").write_text("t")
        event_marker.write_text("fingerprint")

    stage_notification()
    run_post_session(plan, item, outcome, config, hooks)
    attempts = redelivery_attempts_file(config, item.repo, item.number)
    assert attempts is not None
    assert attempts.read_text() == "1"
    assert not (config.state_dir / "notif-555.state").exists()
    assert not event_marker.exists(), "failed delivery must not remain suppressed"

    stage_notification()
    run_post_session(plan, item, outcome, config, hooks)
    assert not attempts.exists()
    assert (config.state_dir / "notif-555.state").exists()


def test_post_session_verified_no_action_needed_is_not_rolled_back(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    """#3057: a verified no_action_needed must not roll back and re-dispatch."""
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    monkeypatch.delenv("PM_MAX_REDELIVERY_ATTEMPTS", raising=False)
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=0, types=("notification",)
    )
    run_cmd.on(
        "/fake/check-delivery.py",
        stdout=(
            '{"delivered": false, "outcome": "no_action_needed", '
            '"needs_fallback_reply": false, "no_action": true}'
        ),
    )
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("2026-12-11T09:00:00Z")
    marker = cooldown_dir / "gptme-gptme-contrib-1234.event"
    marker.write_text("fingerprint")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)
    attempts = redelivery_attempts_file(config, item.repo, item.number)
    assert (config.state_dir / "notif-555.state").exists(), "notification purged"
    assert marker.exists(), "launch fingerprint cleared"
    assert attempts is None or not attempts.exists(), "redelivery budget charged"


def test_post_session_failed_exit_with_verified_delivery_still_promotes(
    tmp_path, cooldown_dir
) -> None:
    """A worker that posted its reply and then died non-zero DID handle the
    thread; purging here would re-emit it and post a duplicate reply."""
    from gptme_runloops.run_item import promote_notification_states

    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=1
    )
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    assert (config.state_dir / "notif-555.state").exists()


def test_post_session_promotes_carried_notification_snapshot_without_pending_state(
    tmp_path, cooldown_dir
) -> None:
    """A second parent reset cannot erase the first worker's owned watermark."""
    snapshot = {"id": "555", "updated_at": "2026-10-12T17:40:22Z"}
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, item_kwargs={"notification_states": [snapshot]}
    )
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir()
    (config.pending_state_dir / "notif-555.state").write_text(snapshot["updated_at"])
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    # The next parent cycle replaces pending state while this worker is in flight.
    for pending_file in config.pending_state_dir.iterdir():
        pending_file.unlink()

    run_post_session(plan, item, outcome, config, hooks)

    assert (config.state_dir / "notif-555.state").read_text() == snapshot["updated_at"]
    assert (config.state_dir / "notif-555.map").read_text() == (
        "gptme/gptme-contrib#1234"
    )


def test_carried_notification_promotion_does_not_replace_newer_watermark(
    tmp_path,
) -> None:
    config = make_config(tmp_path)
    config.state_dir.mkdir()
    state_file = config.state_dir / "notif-555.state"
    state_file.write_text("2026-10-12T18:00:00Z")
    item = make_item(
        notification_states=[{"id": "555", "updated_at": "2026-10-12T17:40:22Z"}]
    )

    promote_carried_notification_states(config, item)

    assert state_file.read_text() == "2026-10-12T18:00:00Z"


def test_post_session_unverified_delivery_without_cooldown_dir_promotes_directly(
    tmp_path, monkeypatch
) -> None:
    """Without PM_DISPATCH_COOLDOWN_DIR the redelivery counter cannot be persisted.
    The elif guard (resolve_cooldown_dir is not None) evaluates False, so we fall
    through to the else branch and promote state directly — no unbounded retry churn.
    """
    from gptme_runloops.run_item import promote_notification_states

    monkeypatch.delenv("PM_DISPATCH_COOLDOWN_DIR", raising=False)
    monkeypatch.setenv("PM_SLOT_KEY", "gptme/gptme-contrib#1234")
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(tmp_path)
    run_cmd.on("/fake/check-delivery.py", returncode=1, stdout="")
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    # Notification state is promoted (not churn-purged) because the elif guard
    # (resolve_cooldown_dir is not None) is False → falls through to else branch.
    assert (config.state_dir / "notif-555.state").exists()


def test_post_session_clean_exit_promotes_mapped_notification_state(
    tmp_path, cooldown_dir
) -> None:
    from gptme_runloops.run_item import promote_notification_states

    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(tmp_path)
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    assert (config.state_dir / "notif-555.state").exists()


def test_post_session_orphan_delivery_promotes_after_redelivery_cap(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    """Past the cap the item promotes, so it stops burning a slot every cycle."""
    monkeypatch.setenv("PM_MAX_REDELIVERY_ATTEMPTS", "0")
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(tmp_path)
    run_cmd.on(
        "/fake/check-delivery.py",
        stdout='{"outcome": "orphan_no_delivery", "needs_fallback_reply": true, '
        '"fallback_reply_posted": false}',
    )
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "gptme-gptme-contrib-pr-1234-update.state").write_text(
        "s"
    )

    run_post_session(plan, item, outcome, config, hooks)

    assert (config.state_dir / "gptme-gptme-contrib-pr-1234-update.state").is_file()


def test_post_session_unverified_rollback_promotes_master_ci_state(
    tmp_path, cooldown_dir
) -> None:
    """A mixed thread-deliverable + master_ci_failure item that rolls back for
    unverified delivery must still promote its master-CI state, so the activity
    gate does not re-emit the master-CI failure it already handled (AI-review
    finding 1cf0f59340b8 on gptme/gptme-contrib#1474)."""
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("pr_update", "master_ci_failure")
    )
    run_cmd.on("/fake/check-delivery.py", returncode=1, stdout="")
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    master_ci = config.pending_state_dir / "gptme-gptme-contrib-master-ci.state"
    master_ci.write_text("seen")
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)

    assert (config.state_dir / master_ci.name).is_file(), (
        "rollback-path promotion must copy the item's master-CI state so the "
        "activity gate stops re-emitting a handled master-CI failure"
    )
    assert not (config.state_dir / "notif-555.state").exists()


def test_post_session_orphan_delivery_cap_promotes_master_ci_state(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    """orphan_no_delivery cap-reached path must promote master-CI state for a
    mixed item (pr_update + master_ci_failure), so the activity gate stops
    re-emitting the master-CI failure (AI-review finding fp:1cf0f59340b8
    cap-reached branch on gptme/gptme-contrib#1474)."""
    monkeypatch.setenv("PM_MAX_REDELIVERY_ATTEMPTS", "0")
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("pr_update", "master_ci_failure")
    )
    run_cmd.on(
        "/fake/check-delivery.py",
        stdout='{"outcome": "orphan_no_delivery", "needs_fallback_reply": true, '
        '"fallback_reply_posted": false}',
    )
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    master_ci = config.pending_state_dir / "gptme-gptme-contrib-master-ci.state"
    master_ci.write_text("seen")
    (config.pending_state_dir / "gptme-gptme-contrib-pr-1234-update.state").write_text(
        "s"
    )

    run_post_session(plan, item, outcome, config, hooks)

    assert (config.state_dir / master_ci.name).is_file(), (
        "orphan cap-reached path must promote master-CI state so the activity "
        "gate stops re-emitting a handled master-CI failure"
    )


def test_post_session_unverified_delivery_cap_promotes_master_ci_state(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    """unverified-delivery cap-reached path must promote master-CI state for a
    mixed item (pr_update + master_ci_failure), so the activity gate stops
    re-emitting the master-CI failure (AI-review finding fp:1cf0f59340b8
    cap-reached branch on gptme/gptme-contrib#1474)."""
    monkeypatch.setenv("PM_SLOT_KEY", "gptme/gptme-contrib#1234")
    monkeypatch.setenv("PM_MAX_REDELIVERY_ATTEMPTS", "0")
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("pr_update", "master_ci_failure")
    )
    run_cmd.on("/fake/check-delivery.py", returncode=1, stdout="")
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    master_ci = config.pending_state_dir / "gptme-gptme-contrib-master-ci.state"
    master_ci.write_text("seen")
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)

    assert (config.state_dir / master_ci.name).is_file(), (
        "unverified cap-reached path must promote master-CI state so the activity "
        "gate stops re-emitting a handled master-CI failure"
    )


def test_post_session_failed_exit_maps_latency_failed(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, latency_calls = _post_session_fixture(
        tmp_path, exit_code=1
    )
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')
    run_post_session(plan, item, outcome, config, hooks)
    assert latency_calls[0]["outcome"] == "failed"
    # Wait-merge gate must NOT run for a failed session (exit != 0)
    assert run_cmd.find("/fake/gate.py") == []


def test_post_session_missing_delivery_hook_skips_check(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, latency_calls = _post_session_fixture(
        tmp_path, types=("notification",)
    )
    hooks.delivery_check = None
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    run_post_session(plan, item, outcome, config, hooks)
    # Delivery defaults to handled when the script is absent (bash [ -f ] guard)
    assert latency_calls[0]["outcome"] == "handled"


def test_post_session_merge_ready_only_reply_is_not_effect(tmp_path) -> None:
    """A pure merge_ready dispatch that only posts a comment must NOT grade
    effect=observed (gptme/gptme#3531: comment != merge). With the PR snapshot
    unchanged before/after and delivery=handled, the effect is `none`."""
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("merge_ready",)
    )
    item = make_item(types=["merge_ready"])
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    # PR did not move: after-snapshot identical to pr_before_json.
    hooks.fetch_pr_snapshot = lambda repo, num: {
        "state": "OPEN",
        "headRefOid": "aa",
        "mergeCommit": None,
    }
    # Worker posted a reply — the delivery check verifies it as handled.
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')

    effect = run_post_session(plan, item, outcome, config, hooks)

    assert effect == "none", (
        f"merge_ready-only + comment-only must grade effect='none', not {effect!r}; "
        "'observed' is exactly the grade that made the #3531 reply loop look healthy"
    )


def _viewer_activity_json(*, comment_at=None, review_at=None, author="TimeToBuildBob"):
    comments = (
        [{"author": {"login": author}, "createdAt": comment_at}] if comment_at else []
    )
    reviews = (
        [{"author": {"login": author}, "submittedAt": review_at}] if review_at else []
    )
    return json.dumps(
        {
            "data": {
                "viewer": {"login": "TimeToBuildBob"},
                "repository": {
                    "pullRequest": {
                        "comments": {"nodes": comments},
                        "reviews": {"nodes": reviews},
                    }
                },
            }
        }
    )


def _unmoved_comment_deliverable_fixture(tmp_path, types):
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=types
    )
    item = make_item(types=list(types))
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    hooks.fetch_pr_snapshot = lambda repo, num: {
        "state": "OPEN",
        "headRefOid": "aa",
        "mergeCommit": None,
    }
    return config, item, plan, outcome, hooks, run_cmd


@pytest.mark.parametrize(
    "types",
    [
        ("contributor_ci_failure",),
        ("greptile_convergence_adjudication",),
        ("pr_never_checked",),
    ],
)
def test_post_session_comment_deliverable_reply_is_observed(tmp_path, types) -> None:
    """Adjudication / fork-PR sessions whose deliverable is a PR comment grade
    observed when the viewer commented after session start, even though the
    PR snapshot did not move (gptme/gptme#4235, #4223 on 2026-10-10)."""
    config, item, plan, outcome, hooks, run_cmd = _unmoved_comment_deliverable_fixture(
        tmp_path, types
    )
    run_cmd.on(
        "graphql", stdout=_viewer_activity_json(comment_at="2026-07-11T10:03:00Z")
    )

    assert run_post_session(plan, item, outcome, config, hooks) == "observed"


def test_post_session_comment_deliverable_review_is_observed(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd = _unmoved_comment_deliverable_fixture(
        tmp_path, ("greptile_convergence_adjudication",)
    )
    run_cmd.on(
        "graphql", stdout=_viewer_activity_json(review_at="2026-07-11T10:03:00Z")
    )

    assert run_post_session(plan, item, outcome, config, hooks) == "observed"


@pytest.mark.parametrize(
    "activity",
    [
        # Viewer comment that predates the session is a previous dispatch's.
        {"comment_at": "2026-07-11T09:59:59Z"},
        # Someone else's comment (bot review, contributor) is not our effect.
        {"comment_at": "2026-07-11T10:03:00Z", "author": "greptile-apps"},
    ],
)
def test_post_session_comment_deliverable_without_own_new_comment_is_none(
    tmp_path, activity
) -> None:
    config, item, plan, outcome, hooks, run_cmd = _unmoved_comment_deliverable_fixture(
        tmp_path, ("pr_never_checked",)
    )
    run_cmd.on("graphql", stdout=_viewer_activity_json(**activity))

    assert run_post_session(plan, item, outcome, config, hooks) == "none"


def test_post_session_comment_deliverable_unobservable_stays_none(tmp_path) -> None:
    """A gh failure must not invent an effect."""
    config, item, plan, outcome, hooks, run_cmd = _unmoved_comment_deliverable_fixture(
        tmp_path, ("greptile_convergence_adjudication",)
    )
    run_cmd.on("graphql", returncode=1)

    assert run_post_session(plan, item, outcome, config, hooks) == "none"


def test_post_session_merge_ready_viewer_comment_is_not_effect(tmp_path) -> None:
    """merge_ready is not comment-deliverable: the viewer-activity probe must
    not run and must not upgrade a comment-only merge_ready dispatch (#3531)."""
    config, item, plan, outcome, hooks, run_cmd = _unmoved_comment_deliverable_fixture(
        tmp_path, ("merge_ready",)
    )
    run_cmd.on(
        "graphql", stdout=_viewer_activity_json(comment_at="2026-07-11T10:03:00Z")
    )

    assert run_post_session(plan, item, outcome, config, hooks) == "none"
    assert not any("viewer{login}" in a for c in run_cmd.argvs() for a in c)


def test_post_session_failed_comment_deliverable_is_not_upgraded(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=1, types=("pr_never_checked",)
    )
    item = make_item(types=["pr_never_checked"])
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    hooks.fetch_pr_snapshot = lambda repo, num: {
        "state": "OPEN",
        "headRefOid": "aa",
        "mergeCommit": None,
    }
    run_cmd.on(
        "graphql", stdout=_viewer_activity_json(comment_at="2026-07-11T10:03:00Z")
    )

    assert run_post_session(plan, item, outcome, config, hooks) != "observed"


def test_post_session_merge_ready_only_actual_merge_is_observed(tmp_path) -> None:
    """The same pure merge_ready item DOES grade observed when the PR merged."""
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("merge_ready",)
    )
    item = make_item(types=["merge_ready"])
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    # Default fixture snapshot: state MERGED, new head, merge commit present.
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')

    effect = run_post_session(plan, item, outcome, config, hooks)

    assert effect == "observed"


def test_post_session_mixed_merge_ready_keeps_delivery_signal(tmp_path) -> None:
    """ci_failure+merge_ready: a verified reply still counts as effect — the
    reply can be the legitimate deliverable of the non-merge_ready type."""
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("ci_failure", "merge_ready")
    )
    item = make_item(types=["ci_failure", "merge_ready"])
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    hooks.fetch_pr_snapshot = lambda repo, num: {
        "state": "OPEN",
        "headRefOid": "aa",
        "mergeCommit": None,
    }
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')

    effect = run_post_session(plan, item, outcome, config, hooks)

    assert effect == "observed"


@pytest.mark.parametrize("exit_code", [0, 1])
def test_post_session_merge_ready_only_merge_without_reply_promotes(
    tmp_path, exit_code
) -> None:
    """A pure merge_ready session that merged the PR but posted no reply must
    grade observed AND promote state — not roll back into the dispatch queue
    (an already-settled PR must not re-enter and produce another comment)."""
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path,
        exit_code=exit_code,
        types=("merge_ready",),
        item_kwargs={
            "notification_states": [{"id": "555", "updated_at": "2026-11-02T12:00:00Z"}]
        },
    )
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    # Default fixture snapshot: MERGED, new head, merge commit — the merge landed.
    # Session posted nothing, so the delivery check reports an orphan.
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "orphan_no_delivery"}')
    config.pending_state_dir.mkdir(parents=True, exist_ok=True)
    sentinel = config.pending_state_dir / "gptme-gptme-contrib-pr-1234.state"
    sentinel.write_text("promoted")

    effect = run_post_session(plan, item, outcome, config, hooks)

    assert effect == "observed"
    assert (config.state_dir / "notif-555.state").exists()
    assert (
        config.state_dir / sentinel.name
    ).exists(), "state must be promoted — rollback would re-queue an already-merged PR"


def test_post_session_failed_exit_without_delivery_hook_preserves_notification(
    tmp_path,
) -> None:
    """Without an observation hook, failure cannot prove no reply was posted."""
    from gptme_runloops.run_item import promote_notification_states

    config, item, plan, outcome, hooks, _, _ = _post_session_fixture(
        tmp_path, exit_code=1, types=("notification",)
    )
    hooks.delivery_check = None
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    assert (config.state_dir / "notif-555.state").exists()


def test_post_session_malformed_delivery_output_is_not_verified(
    tmp_path, cooldown_dir
) -> None:
    """Exit zero alone is not verification when the output cannot be parsed."""
    from gptme_runloops.run_item import promote_notification_states

    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=1
    )
    run_cmd.on("/fake/check-delivery.py", stdout="not json")
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("t")

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    assert not (config.state_dir / "notif-555.state").exists()
    assert not (config.pending_state_dir / "notif-555.state").exists()


def test_post_session_repo_level_item_skips_delivery_check(
    tmp_path, cooldown_dir
) -> None:
    """master_ci_failure has no thread, so the reply post-condition must not run.

    Its `number` is a workflow run id, not an issue number, so the check would
    query issues/{run_id}/comments, 404, find no comment, and return
    orphan_no_delivery -> rollback -> re-dispatch forever (ErikBjare/bob#1144).

    The fix must also promote state (not roll back): verify the pending state
    file is copied to the real state dir so the item doesn't re-enter the queue.
    """
    config, item, plan, outcome, hooks, run_cmd, latency_calls = _post_session_fixture(
        tmp_path, types=("master_ci_failure",)
    )
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    # Seed a pending state file so promote_item_state has something observable to do.
    config.pending_state_dir.mkdir(parents=True, exist_ok=True)
    sentinel = config.pending_state_dir / "gptme-gptme-contrib-master-ci.state"
    sentinel.write_text("promoted")
    attempts = redelivery_attempts_file(config, item.repo, item.number)
    assert attempts is not None
    attempts.parent.mkdir(parents=True, exist_ok=True)
    attempts.write_text("1")
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "orphan_no_delivery"}')
    effect = run_post_session(plan, item, outcome, config, hooks)
    assert run_cmd.find("/fake/check-delivery.py") == []
    assert latency_calls[0]["outcome"] == "handled"
    assert not attempts.exists(), "a skipped check must not consume retry budget"
    # State must be promoted, not rolled back — otherwise the item re-enters the queue.
    assert (config.state_dir / sentinel.name).exists(), (
        "promote_item_state was not called — state was not promoted from pending; "
        "item would re-enter the dispatch queue"
    )
    # For non-thread items the delivery check never runs, so no delivery signal
    # is observed and the record has no PR state diff. EFFECT_UNKNOWN is the
    # correct and expected outcome — not EFFECT_NONE (which would fire the
    # "no observable effect" WARN and implies we *know* nothing happened).
    assert effect == "unknown", (
        f"master_ci_failure must score effect='unknown', not {effect!r}; "
        "EFFECT_NONE would incorrectly trigger the no-effect WARN for a "
        "repo-level item that is expected to do nothing thread-observable."
    )


def test_post_session_agent_msg_reply_skips_delivery_check(tmp_path) -> None:
    """An `agent_msg_reply` item has no GitHub thread at all — never check delivery.

    Second symptom class of the same missing gate (the first is
    master_ci_failure above). Bob's PM ledger, 2026-08-13: every `number: 0`
    dispatch row was an `agent_msg_reply` (peer-agent message; the number is
    synthesized because there is no issue). The unguarded check ran
    `check-pm-delivery.py --number 0` against a nonexistent issue, which always
    reports `orphan_no_delivery` -> `effect=none` -> `outcome=no_effect`. That
    drove `pm_dispatch_recovery.py` to exhaust the retry budget and file a bogus
    "PM cannot drive ErikBjare/bob#0" stuck task — while the reply had in fact
    been delivered.

    Asserts on the returned effect (not just that the check was skipped), so a
    regression that skips the check but still scores the item no-effect fails here.
    """
    config, item, plan, outcome, hooks, run_cmd, _latency = _post_session_fixture(
        tmp_path, types=("agent_msg_reply",)
    )
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    # If the check DID run it would report an orphan, as it did in production.
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "orphan_no_delivery"}')

    effect = run_post_session(plan, item, outcome, config, hooks)

    assert (
        run_cmd.find("/fake/check-delivery.py") == []
    ), "delivery check must not run for item types with no GitHub thread"
    # Skipping the delivery check means no delivery signal is verified.  The
    # record also carries no PR state diff (number=0 is not a real issue).
    # EFFECT_UNKNOWN is correct: we have no mechanism to observe whether
    # anything happened, so we must not claim EFFECT_NONE ("nothing happened").
    assert effect == "unknown", (
        f"agent_msg_reply must score effect='unknown', not {effect!r}; "
        "EFFECT_NONE would incorrectly fire the no-effect WARN and mark the "
        "item as a delivery failure when the reply may have been delivered."
    )


def test_post_session_notification_zero_number_skips_delivery_check(tmp_path) -> None:
    """A notification item with number=0 must not trigger the delivery check.

    `notification` items in THREAD_DELIVERABLE_TYPES normally have real issue
    numbers. But synthetic notifications (e.g. agent-bus pings) carry number=0
    as a sentinel — there is no GitHub thread to check. Querying
    `issues/0/comments` 404s, returns `orphan_no_delivery`, and triggers
    rollback → re-dispatch forever, the same loop fixed for master_ci_failure
    and agent_msg_reply. The number!=0 gate closes this third symptom class.
    """
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("notification",)
    )
    # Override the default number=1234 with the sentinel value
    item = make_item(types=["notification"], number=0)
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    # If the check DID run it would report an orphan, as it does in production.
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "orphan_no_delivery"}')

    effect = run_post_session(plan, item, outcome, config, hooks)

    assert (
        run_cmd.find("/fake/check-delivery.py") == []
    ), "delivery check must not run for notification items with number=0"
    assert effect == "unknown", (
        f"notification with number=0 must score effect='unknown', not {effect!r}; "
        "EFFECT_NONE would incorrectly fire the no-effect WARN."
    )


def test_post_session_string_zero_number_skips_delivery_check(tmp_path) -> None:
    """A grouped item carrying ``"number": "0"`` as a *string* must skip too.

    ``RunItem.number`` is typed ``int | str | None`` and
    ``from_grouped_json`` takes the JSON value verbatim — no coercion. A
    sentinel that arrives as the string ``"0"`` is therefore just as real as
    the int ``0``, and an identity-shaped guard (``number != 0``) lets it
    through: the delivery check queries ``issues/0/comments``, 404s, reports
    ``orphan_no_delivery``, and drives the rollback → re-dispatch loop this
    gate exists to eliminate.
    """
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, types=("notification",)
    )
    # Built through `from_grouped_json`, so `number` really is the str "0".
    item = make_item(types=["notification"], number="0")
    assert item.number == "0", "fixture must exercise the str sentinel, not the int"
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    # If the check DID run it would report an orphan, as it does in production.
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "orphan_no_delivery"}')

    effect = run_post_session(plan, item, outcome, config, hooks)

    assert (
        run_cmd.find("/fake/check-delivery.py") == []
    ), 'delivery check must not run for items with number="0" (string sentinel)'
    assert effect == "unknown", (
        f"notification with number=\"0\" must score effect='unknown', not {effect!r}; "
        "EFFECT_NONE would incorrectly fire the no-effect WARN."
    )


@pytest.mark.parametrize("item_type", sorted(THREAD_DELIVERABLE_TYPES))
def test_post_session_thread_deliverable_item_still_runs_delivery_check(
    tmp_path,
    item_type: str,
) -> None:
    """Regression guard: the delivery check must run for every thread-deliverable type.

    THREAD_DELIVERABLE_TYPES lists all eight thread-bearing item types. If any of
    them is accidentally removed from the set, the delivery post-condition would
    silently stop running for those items. This parametrized test ensures each type
    in the set actually triggers the check — a future accidental removal will
    fail exactly here.

    Exception by design: a PURE merge_ready item skips the check (its
    deliverable is the merge, not a comment — see the step-4 gate and
    test_post_session_merge_ready_only_reply_is_not_effect). So for
    merge_ready this guard exercises the mixed-item path instead, proving
    membership in the set still matters when combined with another type.
    """
    types = (item_type,) if item_type != "merge_ready" else ("merge_ready", "pr_update")
    config, item, plan, outcome, hooks, run_cmd, latency_calls = _post_session_fixture(
        tmp_path, types=types
    )
    item = make_item(types=list(types))
    hooks.wait_merge_gate = None
    hooks.arc_manager = None
    run_cmd.on(
        "/fake/check-delivery.py",
        stdout='{"outcome": "orphan_no_delivery", "needs_fallback_reply": true, '
        '"fallback_reply_posted": false}',
    )
    run_post_session(plan, item, outcome, config, hooks)
    assert run_cmd.find("/fake/check-delivery.py") != [], (
        f"delivery check was NOT called for thread-deliverable type {item_type!r} "
        f"— was it accidentally removed from THREAD_DELIVERABLE_TYPES?"
    )
    assert latency_calls[0]["outcome"] == "orphan_no_delivery"


def test_post_session_gate_exit_2_warns_no_helper(tmp_path) -> None:
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(tmp_path)
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome": "handled"}')
    run_cmd.on("/fake/gate.py", returncode=2, stdout='{"error": "lookup failed"}')
    run_post_session(plan, item, outcome, config, hooks)
    assert run_cmd.find("/fake/wait-merge.sh") == []
    gate_rows = [
        json.loads(line)
        for line in config.resolved_wait_merge_gate_log.read_text().splitlines()
    ]
    assert gate_rows[0]["gate_exit_code"] == 2


def test_post_session_crashed_delivery_check_does_not_claim_observed_effect(
    tmp_path,
) -> None:
    """PR review finding P1: a delivery check that crashes (non-zero exit /
    OSError) must not be fed to the effect signal as if it had verified a
    reply. The fallback ``{"outcome":"handled"}`` raw was passed straight
    through to ``derive_effect_signal``, which short-circuits to
    ``EFFECT_OBSERVED`` for ``delivery=="handled"``. That re-creates exactly
    the lie the delivery_checked gate exists to prevent.

    The PR head and state are identical before and after (no observable
    effect on GitHub). With the fix, the effect is ``unknown`` — the only
    honest reading when no signal was successfully verified.
    """
    (tmp_path / "monitoring-rules.md").write_text("RULES CONTENT")
    item = make_item(types=["pr_update"], number=1234)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("rev-parse", stdout="abc123\n")
    # Before-snapshot: head=before11, state=OPEN
    # After-snapshot (fetch): identical — nothing moved on GitHub
    run_cmd.on(
        "gh",
        stdout='{"state": "OPEN", "headRefOid": "before11", "mergeCommit": null}',
    )
    hooks = _effect_hooks(run_cmd, head_after="before11")
    # Delivery check exits 1 (script broken / permission denied / network).
    # Fallback raw is '{"outcome":"handled"}' but the check did not verify.
    run_cmd.on("/fake/check-delivery.py", returncode=1)

    rc = run_work_file(work_file, config, hooks, backend="claude-code", lane="slow")

    assert rc == 0  # the worker was happy
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    # Without verified delivery, the PR head+state match (no_change) and the
    # effect signal must NOT report observed. Before the fix, this was
    # "observed" via the crashed-check fallback masquerading as a verified reply.
    assert (
        completed["effect"] != "observed"
    ), f"crashed delivery check must not claim observed effect, got {completed['effect']!r}"
    assert completed["outcome"] in {"no_effect", "unknown"}


def test_timeout_tier_instruction_kind_routes_to_adjudication(tmp_path) -> None:
    """PR review finding P2: Phase-A2 routes to adjudication via
    InstructionKind.GREPTILE_CONVERGENCE without adding the type to
    item.types. The timeout tier must honour the instruction kind so
    backoff-spawned adjudication sessions get the 1500s budget rather
    than the 900s default.
    """
    config = make_config(tmp_path)
    # reviewer_needs_improvement is the type the backoff path leaves in
    # item.types; without the type fix, the default tier wins.
    timeout, desc = timeout_tier(
        ["reviewer_needs_improvement"],
        False,
        config,
        instruction_kind=InstructionKind.GREPTILE_CONVERGENCE.value,
    )
    assert timeout == config.adjudication_timeout == 1500
    assert desc == config.adjudication_time_desc == "~20 minutes"

    # Sanity: a different instruction kind does NOT route to adjudication.
    timeout, _ = timeout_tier(
        ["reviewer_needs_improvement"], False, config, instruction_kind="OTHER"
    )
    assert timeout == config.default_timeout == 900


@dataclass
class _BackoffLifecycleIO(FakeLifecycleIO):
    status: str = "backoff"

    def convergence_verdict(self, repo, number):
        return ConvergenceVerdict(verdict="stable", should_request_review=False)


def test_plan_backoff_adjudication_gets_adjudication_timeout(tmp_path) -> None:
    """gptme/gptme-contrib#3058: plan_item passes the enum *value* as
    ``instruction_kind``; the backoff-spawned adjudication session must land
    on the 1500s tier, not the 900s default."""
    item = make_item(types=["reviewer_needs_improvement"])
    plan, lifecycle, _ = _plan_for(tmp_path, item, _BackoffLifecycleIO())
    assert lifecycle.instructions is InstructionKind.GREPTILE_CONVERGENCE
    assert plan.instruction_kind == InstructionKind.GREPTILE_CONVERGENCE.value
    config = make_config(tmp_path)
    assert (plan.timeout, plan.time_desc) == (
        config.adjudication_timeout,
        config.adjudication_time_desc,
    )


def test_timeout_tier_direct_mention_gets_assigned_issue_budget(tmp_path) -> None:
    """Direct @mention items must get at least the assigned_issue timeout (1500s).

    A 900s fast-lane session was killed at ~14 min before completing AW#1402.
    Regression: notification items with detail=direct_mention must land on ≥1500s.
    """
    config = make_config(tmp_path)
    # A bare notification item normally falls to the 900s default.
    timeout_default, _ = timeout_tier(["notification"], False, config)
    assert timeout_default == config.default_timeout == 900

    # With is_mention=True it is floored at the assigned_issue budget.
    timeout, desc = timeout_tier(["notification"], False, config, is_mention=True)
    assert timeout == config.assigned_issue_timeout == 1500
    assert desc == config.assigned_issue_time_desc == "~20 minutes"

    # assigned_issue still wins when both flags are set (order of precedence).
    timeout_ai, _ = timeout_tier(
        ["assigned_issue", "notification"], False, config, is_mention=True
    )
    assert timeout_ai == config.assigned_issue_timeout == 1500


# --- Claim behavior via execute path ---


@pytest.mark.parametrize("lock_busy_exit", [75, 76])
def test_execute_plan_lock_busy_exit_is_not_counted_failure(
    tmp_path, lock_busy_exit
) -> None:
    """A lock-busy defer (75/76) must not contaminate the failure count.

    The arc record and ledger outcome both classify 75/76 as defers; the
    item-level `counted_failure` flag is the third place the same exit was
    treated as a failure (Greptile finding on gptme-contrib#1695).
    """
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=lock_busy_exit)
    hooks = make_hooks(run_cmd=run_cmd)
    item = make_item(types=["notification"], number=0)
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend="codex",
        model="",
        monitoring_rules="",
        lifecycle=LifecycleResult(),
        arc=None,
        run_salt=1,
        records_dir=tmp_path,
        runner=hooks.runner,
        sysprompt_file="",
    )
    outcome = execute_plan(plan, item, config, hooks)
    assert outcome.exit_code == lock_busy_exit
    assert outcome.counted_failure is False
    assert outcome.deferred is True
    assert outcome.timed_out is False


@pytest.mark.parametrize("lock_busy_exit", [75, 76])
def test_run_work_file_lock_busy_defer_preserves_item_for_retry(
    tmp_path, monkeypatch, lock_busy_exit
) -> None:
    """A harness lock collision must not finalize or consume the item."""
    monkeypatch.setenv("PM_DISPATCH_COOLDOWN_DIR", str(tmp_path / "cooldown"))
    monkeypatch.setenv("PM_SLOT_KEY", "gptme/gptme-contrib#1234")
    item = make_item(types=["notification"], number=1234)
    work_file = _write_work_file(tmp_path, item)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=lock_busy_exit)
    run_cmd.on(
        "find",
        stdout=json.dumps(
            {
                "arc_id": "arc-1",
                "next_step_hint": (
                    "Inspect the failed monitoring run for "
                    "gptme/gptme-contrib#1234 and retry once the cause is clear."
                ),
                "sessions": ["s1"],
            }
        ),
    )
    hooks = make_hooks(run_cmd=run_cmd, arc_manager=["/fake/arc.py"])

    config.pending_state_dir.mkdir(parents=True)
    pending = config.pending_state_dir / "gptme-gptme-contrib-pr-1234-update.state"
    pending.write_text("pending")
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("pending notification")
    cooldown = tmp_path / "cooldown"
    cooldown.mkdir()
    marker = cooldown / "gptme-gptme-contrib-1234.event"
    marker.write_text("fingerprint")

    assert (
        run_work_file(
            work_file,
            config,
            hooks,
            backend="codex",
            slot_key="gptme/gptme-contrib#1234",
        )
        == lock_busy_exit
    )

    assert pending.exists(), "ordinary item state must remain pending"
    assert not (config.state_dir / pending.name).exists()
    assert not marker.exists(), "launch event marker must be cleared for retry"
    assert not (config.pending_state_dir / "notif-555.state").exists()
    assert run_cmd.find("/fake/check-delivery.py") == []
    arc_calls = [c["argv"] for c in run_cmd.find("/fake/arc.py")]
    updates = [c for c in arc_calls if "update" in c]
    assert len(updates) == 1, "lock-busy defer must still write the arc hint"
    delta = updates[0][updates[0].index("--progress-delta") + 1]
    hint = updates[0][updates[0].index("--next-step-hint") + 1]
    assert "lock-busy" in delta
    assert "failed" not in delta
    assert "failed" not in hint
    assert "no investigation needed" in hint
    assert not any("close" in c for c in arc_calls)
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["successes"] == 0
    assert completed["failures"] == 0
    assert completed["outcome"] == "deferred"


@pytest.mark.parametrize(
    ("first_exit", "second_exit", "expected_exit", "expected_outcome"),
    [
        (75, 124, 124, "failed"),
        (76, 124, 124, "failed"),
        (124, 75, 124, "failed"),
        (75, 1, 1, "failed"),
        (75, 76, 75, "deferred"),
    ],
)
def test_run_work_file_overall_exit_ranks_timeout_above_lock_busy(
    tmp_path,
    first_exit: int,
    second_exit: int,
    expected_exit: int,
    expected_outcome: str,
) -> None:
    """A lock-busy defer must not hide a later timeout or failure.

    ``overall_exit`` used to keep the first non-zero code, so a 75/76 before
    a 124 made the completed row look deferred even though a real timeout ran.
    """
    item_a = make_item(types=["notification"], number=1234)
    item_b = make_item(types=["notification"], number=5678, all_numbers=["5678"])
    work_file = _write_work_file(tmp_path, item_a, item_b)
    config = make_config(tmp_path)
    run_codes = [first_exit, second_exit]
    inner = FakeRunCmd()

    def run_cmd(argv, **kwargs):
        argv = [str(a) for a in argv]
        inner.calls.append({"argv": argv, **kwargs})
        if any("/fake/run.sh" in a for a in argv):
            return subprocess.CompletedProcess(argv, run_codes.pop(0), "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    hooks = make_hooks(run_cmd=run_cmd)
    assert (
        run_work_file(
            work_file,
            config,
            hooks,
            backend="codex",
            slot_key="gptme/gptme-contrib#1234",
        )
        == expected_exit
    )
    completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
    assert completed["exit_code"] == expected_exit
    assert completed["outcome"] == expected_outcome
    assert completed["failures"] == (1 if expected_exit == 1 else 0)


def test_execute_plan_generic_nonzero_exit_is_counted_failure(tmp_path) -> None:
    """Sanity: a plain non-zero exit (not 75/76/124) still counts as failure."""
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("/fake/run.sh", returncode=3)
    hooks = make_hooks(run_cmd=run_cmd)
    item = make_item(types=["notification"], number=0)
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend="codex",
        model="",
        monitoring_rules="",
        lifecycle=LifecycleResult(),
        arc=None,
        run_salt=1,
        records_dir=tmp_path,
        runner=hooks.runner,
        sysprompt_file="",
    )
    outcome = execute_plan(plan, item, config, hooks)
    assert outcome.counted_failure is True


@pytest.mark.parametrize("base_mode", ["omitted", "none", "mapping", "empty"])
@pytest.mark.parametrize("backend", ["codex", "claude-code", "grok-build"])
def test_execute_plan_runner_base_environment(
    tmp_path, monkeypatch, base_mode, backend
):
    """Replacement is opt-in, even for {}, and plan/occupancy metadata wins."""
    # Use only synthetic values so failures cannot print the live session env.
    inherited = {
        "UNRELATED_SYNTHETIC_SECRET": "synthetic-only",
        "ENV_PRECEDENCE": "inherited",
        "INHERITED_ONLY": "inherited",
        "AGENT_SESSION_ID": "inherited-session",
    }
    monkeypatch.setattr(os, "environ", inherited)
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    hooks = make_hooks(run_cmd=run_cmd)
    item = make_item(types=["notification"], number=0)
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend=backend,
        model="",
        monitoring_rules="",
        lifecycle=LifecycleResult(),
        arc=None,
        run_salt=1,
        records_dir=tmp_path,
        runner=hooks.runner,
        sysprompt_file="",
    )
    plan.runner_env.update(
        {
            "ENV_PRECEDENCE": "plan",
            "PLAN_METADATA": "intended",
            "BOB_AUTONOMOUS_AGENT_ID": "stale-plan-holder",
            "BOB_SESSION_PID": "stale-plan-pid",
        }
    )
    ambient = {
        "AMBIENT_ONLY": "ambient",
        "ENV_PRECEDENCE": "ambient",
        "AGENT_SESSION_ID": "ambient-session",
        # Leftover neutral identity from the parent environment
        # (gptme/gptme-contrib#2541): worktree_guard reads these first.
        "AGENT_ID": "leftover-parent-agent",
        "AGENT_SESSION_PID": "leftover-parent-pid",
    }
    base = (
        {
            "PATH": "/explicit/bin",
            "ENV_PRECEDENCE": "base",
            "AGENT_SESSION_ID": "base-session",
            "BOB_AUTONOMOUS_AGENT_ID": "base-holder",
            "BOB_SESSION_PID": "base-pid",
            "AGENT_ID": "base-neutral-holder",
            "AGENT_SESSION_PID": "base-neutral-pid",
        }
        if base_mode == "mapping"
        else {}
    )
    original_base = base.copy()
    original_plan_env = plan.runner_env.copy()
    kwargs = {}
    if base_mode != "omitted":
        kwargs["runner_base_env"] = (
            None if base_mode == "none" else MappingProxyType(base)
        )

    outcome = execute_plan(plan, item, config, hooks, ambient_env=ambient, **kwargs)

    assert outcome.exit_code == 0
    runner_env = run_cmd.find("/fake/run.sh")[0]["env"]
    if base_mode in ("omitted", "none"):
        expected = {**inherited, **ambient}
        assert "UNRELATED_SYNTHETIC_SECRET" in runner_env
        assert "AMBIENT_ONLY" in runner_env
    else:
        expected = base.copy()
        assert "UNRELATED_SYNTHETIC_SECRET" not in runner_env
        assert "INHERITED_ONLY" not in runner_env
        assert "AMBIENT_ONLY" not in runner_env
    expected.update(plan.runner_env)
    expected["BOB_AUTONOMOUS_AGENT_ID"] = f"project-monitoring-{os.getpid()}"
    expected["BOB_SESSION_PID"] = str(os.getpid())
    expected["AGENT_ID"] = expected["BOB_AUTONOMOUS_AGENT_ID"]
    expected["AGENT_SESSION_PID"] = expected["BOB_SESSION_PID"]
    assert runner_env == expected
    assert runner_env["AGENT_SESSION_ID"] == plan.session_id
    assert runner_env["BOB_SESSION_ID"] == plan.session_id
    if backend == "claude-code":
        assert runner_env["CC_SESSION_ID"] == plan.session_id
    elif backend == "grok-build":
        assert runner_env["GROK_BUILD_SESSION_ID"] == plan.session_id
    assert base == original_base
    assert plan.runner_env == original_plan_env


@pytest.mark.parametrize("exit_code", [75, 76])
def test_execute_plan_gptme_same_second_retry_ignores_previous_error(
    tmp_path, monkeypatch, exit_code: int
) -> None:
    monkeypatch.setattr("gptme_runloops.run_item.time.time", lambda: 1000)
    # Keep repeated invocations identical within the test, but isolate its
    # real /tmp reference from other parametrizations and parallel workers.
    monkeypatch.setattr(
        "gptme_runloops.run_item.derive_session_id",
        lambda slug, salt: derive_session_id(slug, str(tmp_path)),
    )
    config = make_config(tmp_path, gptme_log_root=tmp_path / "logs")
    item = make_item(types=["notification"], number=0)
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend="gptme",
        model="",
        monitoring_rules="",
        lifecycle=LifecycleResult(),
        arc=None,
        run_salt=1000,
        records_dir=tmp_path,
        runner=["/fake/run.sh"],
        sysprompt_file="",
    )
    trajectory = (
        config.resolved_gptme_log_root
        / f"gptme-logs-{plan.session_id}"
        / "session"
        / "conversation.jsonl"
    )
    ref = Path("/tmp") / f"gptme-traj-{plan.session_id}.path"

    def first_run(argv, **kwargs):
        trajectory.parent.mkdir(parents=True)
        trajectory.write_text('{"role": "error", "content": "status 401"}\n')
        os.utime(trajectory, (1000, 1000))
        ref.write_text(str(trajectory))
        return subprocess.CompletedProcess(argv, 76)

    try:
        first = execute_plan(plan, item, config, make_hooks(run_cmd=first_run))
        second = execute_plan(
            plan,
            item,
            config,
            make_hooks(run_cmd=FakeRunCmd().on("/fake/run.sh", exit_code)),
        )
    finally:
        ref.unlink(missing_ok=True)

    assert first.session_ran
    assert first.infra_failure == "gptme_auth"
    assert second.deferred
    assert not second.session_ran
    assert not second.counted_failure
    assert second.infra_failure is None
    assert second.trajectory_path == ""


def test_execute_plan_pr_before_snapshot_only_for_pr_items(tmp_path) -> None:
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("gh", stdout='{"state": "OPEN"}')
    hooks = make_hooks(run_cmd=run_cmd)
    item = make_item(types=["notification"], number=0)
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend="codex",
        model="",
        monitoring_rules="",
        lifecycle=LifecycleResult(),
        arc=None,
        run_salt=1,
        records_dir=tmp_path,
        runner=hooks.runner,
        sysprompt_file="",
    )
    outcome = execute_plan(plan, item, config, hooks)
    assert outcome.pr_before_json == ""
    assert [c for c in run_cmd.calls if c["argv"][0] == "gh"] == []
    runner_call = run_cmd.find("/fake/run.sh")[0]
    assert runner_call["env"]["BOB_SESSION_ID"] == plan.session_id
    assert (
        runner_call["env"]["BOB_AUTONOMOUS_AGENT_ID"]
        == f"project-monitoring-{os.getpid()}"
    )
    assert runner_call["env"]["BOB_SESSION_PID"] == str(os.getpid())


@pytest.mark.parametrize(
    "item_type",
    sorted(PR_OBSERVE_TYPES),
)
def test_execute_plan_pr_before_snapshot_for_every_pr_scoped_type(
    tmp_path, item_type
) -> None:
    """Every PR-scoped item type must take a before-snapshot.

    Regression guard for the effect-observation gap: when a PR-addressed type
    is missing from the observation gate, `run_post_session` can only return
    EFFECT_UNKNOWN, which `pm_dispatch_recovery.classify_completion` maps onto
    CLASS_INEFFECTIVE — draining the retry budget and escalating PRs that PM
    was actually driving (gptme/gptme-contrib#1466).
    """
    config = make_config(tmp_path)
    run_cmd = FakeRunCmd()
    run_cmd.on("gh", stdout='{"state": "OPEN", "headRefOid": "aa"}')
    hooks = make_hooks(run_cmd=run_cmd)
    item = make_item(types=[item_type], number=7)
    plan = plan_item(
        item,
        index=1,
        config=config,
        backend="codex",
        model="",
        monitoring_rules="",
        lifecycle=LifecycleResult(),
        arc=None,
        run_salt=1,
        records_dir=tmp_path,
        runner=hooks.runner,
        sysprompt_file="",
    )
    outcome = execute_plan(plan, item, config, hooks)
    assert (
        outcome.pr_before_json != ""
    ), f"{item_type} is in PR_OBSERVE_TYPES but took no before-snapshot"
    assert any(
        c["argv"][:3] == ["gh", "pr", "view"] for c in run_cmd.calls
    ), f"{item_type} did not call `gh pr view`"


def test_pr_observe_types_is_superset_of_pr_state_types() -> None:
    """The observation gate must never be narrower than the bash-parity pair."""
    assert PR_STATE_TYPES <= PR_OBSERVE_TYPES
    # Types with no PR behind `number` must stay out, or `gh pr view` is called
    # with a workflow-run id / synthesized 0 / an issue number.
    assert not PR_OBSERVE_TYPES & {
        "agent_msg_reply",
        "assigned_issue",
        "erik_decision",
        "master_ci_failure",
        "notification",
        "task_closeout",
        "voice_postcall",
    }


def test_promote_item_state_copies_only_number_scoped_matching_files(
    tmp_path,
) -> None:
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    (pending / "gptme-gptme-pr-5-update.state").write_text("a")
    (pending / "gptme-gptme-issue-5.state").write_text("b")
    (pending / "gptme-gptme-pr-6-update.state").write_text("c")
    (pending / "gptme-gptme-master-ci.state").write_text("d")
    promote_item_state(config, "gptme/gptme", 5)
    names = {p.name for p in config.state_dir.iterdir()}
    assert names == {
        "gptme-gptme-pr-5-update.state",
        "gptme-gptme-issue-5.state",
    }


def test_promote_item_state_does_not_match_numeric_prefix_siblings(tmp_path) -> None:
    # Promoting #12 must not consume #1234's or issue #120's pending state.
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    for name in (
        "gptme-gptme-pr-12.state",
        "gptme-gptme-pr-12-ci.state",
        "gptme-gptme-pr-1234.state",
        "gptme-gptme-pr-1234-greptile.state",
        "gptme-gptme-issue-120.state",
    ):
        (pending / name).write_text("x")
    promote_item_state(config, "gptme/gptme", 12)
    names = {p.name for p in config.state_dir.iterdir()}
    assert names == {"gptme-gptme-pr-12.state", "gptme-gptme-pr-12-ci.state"}


def test_promote_item_state_copies_master_ci_only_when_requested(tmp_path) -> None:
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    master_ci = pending / "gptme-gptme-master-ci.state"
    master_ci.write_text("failed-run")

    promote_item_state(config, "gptme/gptme", 123, include_master_ci=True)

    assert (config.state_dir / master_ci.name).read_text() == "failed-run"


# --- Delivery rollback (bash lib.sh:946-995 parity) ---
#
# Regression cover for the runloops port dropping worker.sh's conditional
# promote: a session that exits without a thread reply must NOT consume the
# item's gate state or leave the dispatcher's launch-stamped event fingerprint
# in place, or the item is suppressed for the 6h event-unchanged TTL and never
# retried (live bite: gptme/gptme#3468, 2026-08-10).


@pytest.fixture
def cooldown_dir(tmp_path, monkeypatch):
    d = tmp_path / "cooldown"
    d.mkdir()
    monkeypatch.setenv("PM_DISPATCH_COOLDOWN_DIR", str(d))
    monkeypatch.delenv("PM_SLOT_KEY", raising=False)
    return d


def test_rollback_clears_event_marker_and_leaves_state_pending(
    tmp_path, cooldown_dir
) -> None:
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    (pending / "gptme-gptme-pr-3468-greptile.state").write_text("5:1:sha:dirty")
    (cooldown_dir / "gptme-gptme-3468.event").write_text("fingerprint")
    (cooldown_dir / "gptme-gptme-3468.event_logged").write_text("fingerprint")

    assert rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")

    # Event fingerprint gone => next dispatch cycle re-evaluates the item.
    assert not (cooldown_dir / "gptme-gptme-3468.event").exists()
    assert not (cooldown_dir / "gptme-gptme-3468.event_logged").exists()
    # Pending state NOT promoted => the activity gate re-emits it.
    assert not config.state_dir.exists() or not list(config.state_dir.iterdir())
    assert (pending / "gptme-gptme-pr-3468-greptile.state").exists()


def test_rollback_reads_slot_key_from_env(tmp_path, cooldown_dir, monkeypatch) -> None:
    config = make_config(tmp_path)
    monkeypatch.setenv("PM_SLOT_KEY", "gptme/gptme#3468")
    (cooldown_dir / "gptme-gptme-3468.event").write_text("fingerprint")

    assert rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")
    assert not (cooldown_dir / "gptme-gptme-3468.event").exists()


def test_rollback_drops_matching_notification_state(tmp_path, cooldown_dir) -> None:
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    (pending / "notif-1.map").write_text("gptme/gptme#3468")
    (pending / "notif-1.state").write_text("ts")
    (pending / "notif-2.map").write_text("gptme/gptme#9999")
    (pending / "notif-2.state").write_text("ts")

    assert rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")

    assert not (pending / "notif-1.map").exists()
    assert not (pending / "notif-1.state").exists()
    assert (pending / "notif-2.map").exists()
    assert (pending / "notif-2.state").exists()


def test_rollback_gives_up_after_max_attempts(tmp_path, cooldown_dir) -> None:
    config = make_config(tmp_path)
    # Default cap is 2: two rollbacks, then the caller is told to promote.
    assert rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")
    assert rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")
    assert not rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")
    # Counter reset so a future genuine failure gets a full budget.
    assert not redelivery_attempts_file(config, "gptme/gptme", 3468).exists()
    assert rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")


def test_rollback_respects_max_attempts_env(
    tmp_path, cooldown_dir, monkeypatch
) -> None:
    config = make_config(tmp_path)
    monkeypatch.setenv("PM_MAX_REDELIVERY_ATTEMPTS", "1")
    assert rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")
    assert not rollback_failed_delivery(config, "gptme/gptme", 3468, "gptme/gptme#3468")


@pytest.mark.parametrize("map_value", [b"", b" \n"])
def test_empty_notification_map_is_treated_as_unmapped(tmp_path, map_value) -> None:
    """A readable empty sidecar does not establish notification ownership."""
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    (pending / "notif-1.map").write_bytes(map_value)
    (pending / "notif-1.state").write_text("empty-map-state")
    (pending / "notif-2.map").write_text("gptme/gptme#3468")
    (pending / "notif-2.state").write_text("valid")

    promote_item_state(config, "gptme/gptme", 3468)
    assert (config.state_dir / "notif-2.state").read_text() == "valid"

    assert purge_pending_notif_state(config, "gptme/gptme", 3468) == 1
    assert (pending / "notif-1.map").exists()

    promote_notification_states(config)
    assert (config.state_dir / "notif-1.state").read_text() == "empty-map-state"


def test_unreadable_notification_map_remains_pending(tmp_path, monkeypatch) -> None:
    """Unknown ownership fails closed so an unhandled notification can retry."""
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    map_file = pending / "notif-1.map"
    map_file.write_text("gptme/gptme#3468")
    (pending / "notif-1.state").write_text("unreadable-map-state")
    original_read_text = Path.read_text

    def fail_map_read(path, *args, **kwargs):
        if path == map_file:
            raise OSError("simulated read failure")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_map_read)

    promote_notification_states(config)

    assert not (config.state_dir / "notif-1.state").exists()
    assert (pending / "notif-1.state").read_text() == "unreadable-map-state"


def test_promote_item_state_resets_redelivery_counter(tmp_path, cooldown_dir) -> None:
    config = make_config(tmp_path)
    config.pending_state_dir.mkdir(parents=True)
    attempts = redelivery_attempts_file(config, "gptme/gptme", 3468)
    assert attempts is not None  # ensure the path was created
    attempts.write_text("1")

    promote_item_state(config, "gptme/gptme", 3468)

    assert not attempts.exists()


def test_clear_slot_event_markers_is_noop_without_slot_key(
    tmp_path, cooldown_dir
) -> None:
    config = make_config(tmp_path)
    (cooldown_dir / "gptme-gptme-3468.event").write_text("fingerprint")
    assert clear_slot_event_markers(config, "") is False
    assert (cooldown_dir / "gptme-gptme-3468.event").exists()


def test_promote_item_state_number_zero_promotes_notifs(tmp_path) -> None:
    config = make_config(tmp_path)
    pending = config.pending_state_dir
    pending.mkdir(parents=True)
    (pending / "notif-1.state").write_text("a")
    (pending / "gptme-gptme-pr-5.state").write_text("b")
    promote_item_state(config, "gptme/gptme", 0)
    names = {p.name for p in config.state_dir.iterdir()}
    assert names == {"notif-1.state"}


# --- Non-CC backend infra failure detection (gptme/gptme-contrib#1601) ---


class TestClassifyBackendErrorText:
    """Unit tests for the generic backend error classifier."""

    def test_quota_402_detected(self) -> None:
        text = "API error (status 402 Payment Required): Grok Build usage balance exhausted"
        assert _classify_backend_error_text(text, "grok-build") == "grok_build_quota"

    def test_quota_balance_exhausted_detected(self) -> None:
        text = "Error: usage balance exhausted, please top up your account"
        assert _classify_backend_error_text(text, "gptme") == "gptme_quota"

    def test_auth_401_detected(self) -> None:
        text = "API error (status 401 Unauthorized): invalid api key"
        assert _classify_backend_error_text(text, "grok-build") == "grok_build_auth"

    def test_rate_limit_429_detected(self) -> None:
        text = "API error (status 429 Too Many Requests)"
        assert _classify_backend_error_text(text, "gptme") == "gptme_rate_limit"

    def test_model_unavailable_404_detected(self) -> None:
        # gptme exits 77 (EXIT_MODEL_UNAVAIL) and writes this terminal error
        # event to conversation.jsonl (content + metadata forms both present).
        text = (
            '{"role": "system", "content": "error: model_unavailable\\n'
            'Error code: 404 - No endpoints found for deepseek/deepseek-v4.1-flash", '
            '"metadata": {"error": true, "error_class": "model_unavailable", '
            '"exit_code": 77}}'
        )
        assert _classify_backend_error_text(text, "gptme") == "gptme_model_unavailable"

    def test_model_unavailable_metadata_only_form_detected(self) -> None:
        # Metadata-only terminal event: the class name appears only in the
        # metadata field, not the content prefix. Built via json.dumps shape:
        # inner metadata quotes are NOT escaped in the raw JSONL line.
        text = (
            '{"role": "system", "content": "error: 503 upstream", '
            '"metadata": {"error": true, "error_class": "model_unavailable", '
            '"exit_code": 77}}'
        )
        assert _classify_backend_error_text(text, "gptme") == "gptme_model_unavailable"

    def test_model_unavailable_bare_class_name_not_matched(self) -> None:
        # A genuinely failed task whose ordinary text mentions the class name
        # must NOT get a free re-arm — bare substring matching is too loose.
        text = (
            "assistant: The model_unavailable endpoint you asked about is "
            "deprecated. Task failed: config invalid."
        )
        assert _classify_backend_error_text(text, "gptme") is None

    def test_gptme_auth_error_class_detected(self) -> None:
        # gptme's structured auth class (exit 76) — provider text says
        # "Error code: 401", which the "status 401" marker does not match.
        text = "error: auth_error\nError code: 401 - invalid credentials"
        assert _classify_backend_error_text(text, "gptme") == "gptme_auth"

    def test_auth_error_bare_class_name_not_matched(self) -> None:
        # Bare 'auth_error' in ordinary prose must not classify as infra.
        text = "assistant: The auth_error you saw earlier is unrelated; task failed."
        assert _classify_backend_error_text(text, "gptme") is None

    def test_quota_takes_priority_over_auth(self) -> None:
        # A 402 with "unauthorized" in the body → quota wins.
        text = "status 402 Payment Required: unauthorized quota exceeded"
        assert _classify_backend_error_text(text, "grok-build") == "grok_build_quota"

    def test_unknown_error_returns_none(self) -> None:
        text = "Traceback (most recent call last): ... RuntimeError: disk full"
        assert _classify_backend_error_text(text, "grok-build") is None

    def test_empty_text_returns_none(self) -> None:
        assert _classify_backend_error_text("", "gptme") is None

    def test_backend_slug_replaces_hyphens(self) -> None:
        # Hyphens in backend names become underscores so the result is
        # a valid field-fragment in JSON/JSONL.
        assert (
            _classify_backend_error_text("status 402", "my-backend")
            == "my_backend_quota"
        )

    def test_gptme_trajectory_tool_output_not_infra(self) -> None:
        # gptme/gptme-contrib#2507: a failed tool command or printed source
        # code in the trajectory must not earn a provider infra classification
        # (and its free re-arm). These are the issue's reproduction cases.
        for text in (
            "fatal: Authentication failed for 'https://github.com/example/repo'",
            "class RateLimitError(Exception): pass",
        ):
            record = json.dumps(
                {
                    "role": "system",
                    "content": text,
                    "tool_use_id": "ordinary-tool-output",
                }
            )
            assert _classify_backend_error_text(record, "gptme") is None

    def test_non_system_error_metadata_is_not_terminal(self) -> None:
        for role in ("tool", "assistant", "user"):
            for metadata in ({"error": True}, {"error_class": "auth_error"}):
                record = json.dumps(
                    {
                        "role": role,
                        "content": "Authentication failed",
                        "metadata": metadata,
                    }
                )
                assert _classify_backend_error_text(record, "gptme") is None

    def test_gptme_trajectory_assistant_prose_not_infra(self) -> None:
        record = json.dumps(
            {
                "role": "assistant",
                "content": "The shell hit status 429 Too Many Requests, so the "
                "fetch failed; task failed for unrelated reasons.",
            }
        )
        assert _classify_backend_error_text(record, "gptme") is None

    def test_gptme_trajectory_terminal_error_detected(self) -> None:
        # The structured terminal-error record gptme writes is real evidence.
        record = json.dumps(
            {
                "role": "system",
                "content": "error: rate_limit\nError code: 429 - rate limit reached",
                "metadata": {
                    "error": True,
                    "error_class": "rate_limit",
                    "exit_code": 75,
                },
            }
        )
        assert _classify_backend_error_text(record, "gptme") == "gptme_rate_limit"

    def test_gptme_trajectory_terminal_error_beats_tool_output(self) -> None:
        # Tool output must not outrank the terminal event: a genuine auth death
        # stays auth even when earlier tool output mentions a rate limit.
        tool = json.dumps(
            {"role": "tool", "content": "rate limit hit; Authentication failed"}
        )
        terminal = json.dumps(
            {
                "role": "system",
                "content": "error: auth_error\nError code: 401 - invalid credentials",
                "metadata": {
                    "error": True,
                    "error_class": "auth_error",
                    "exit_code": 76,
                },
            }
        )
        assert (
            _classify_backend_error_text(f"{tool}\n{terminal}", "gptme") == "gptme_auth"
        )

    def test_gptme_trajectory_partial_leading_line_tolerated(self) -> None:
        # The reader takes the last 4 KiB, so the first line is often a
        # fragment cut mid-record. That must not hide a real terminal error.
        partial = '{"role": "assistant", "content": "long assis'
        terminal = json.dumps(
            {
                "role": "system",
                "content": "error: model_unavailable\nError code: 503",
                "metadata": {
                    "error": True,
                    "error_class": "model_unavailable",
                    "exit_code": 77,
                },
            }
        )
        assert (
            _classify_backend_error_text(f"{partial}\n{terminal}", "gptme")
            == "gptme_model_unavailable"
        )

    def test_grok_free_form_log_still_classifies(self) -> None:
        # The separate Grok Build path reads a free-form session log, not a
        # trajectory; its marker scan is unchanged.
        assert (
            _classify_backend_error_text(
                "API error (status 402 Payment Required): usage balance exhausted",
                "grok-build",
            )
            == "grok_build_quota"
        )


class TestInspectGrokFailure:
    """Integration-level tests for _inspect_grok_failure."""

    def test_returns_quota_on_402_log(self, tmp_path) -> None:
        session_id = "test-session-abc"
        log = tmp_path / "grok-session.log"
        log.write_text(
            "Starting session...\n"
            "API error (status 402 Payment Required): Grok Build usage balance exhausted\n"
        )
        ref = tmp_path / f"grok-build-session-log-ref-{session_id}.txt"
        ref.write_text(str(log))

        result = _inspect_grok_failure(_make_plan_stub(session_id), tmp_dir=tmp_path)
        assert result == "grok_build_quota"

    def test_returns_none_when_no_ref(self, tmp_path) -> None:
        result = _inspect_grok_failure(
            _make_plan_stub("no-such-session"), tmp_dir=tmp_path
        )
        assert result is None

    def test_returns_none_when_ref_points_to_missing_log(self, tmp_path) -> None:
        session_id = "test-session-xyz"
        ref = tmp_path / f"grok-build-session-log-ref-{session_id}.txt"
        ref.write_text("/nonexistent/path.log")
        result = _inspect_grok_failure(_make_plan_stub(session_id), tmp_dir=tmp_path)
        assert result is None

    def test_returns_none_for_non_infra_error(self, tmp_path) -> None:
        session_id = "test-session-def"
        log = tmp_path / "grok-ok.log"
        log.write_text("Session finished with error: assertion failed in test")
        ref = tmp_path / f"grok-build-session-log-ref-{session_id}.txt"
        ref.write_text(str(log))
        result = _inspect_grok_failure(_make_plan_stub(session_id), tmp_dir=tmp_path)
        assert result is None


class TestInspectGptmeFailure:
    """Integration-level tests for _inspect_gptme_failure."""

    def test_returns_quota_on_balance_exhausted_trajectory(self, tmp_path) -> None:
        session_id = "gptme-session-111"
        traj = tmp_path / "gptme-session.jsonl"
        traj.write_text(
            '{"role": "system", "content": "..."}\n'
            '{"role": "error", "content": "API error: usage balance exhausted"}\n'
        )
        ref = tmp_path / f"gptme-traj-{session_id}.path"
        ref.write_text(str(traj))

        result = _inspect_gptme_failure(_make_plan_stub(session_id), tmp_dir=tmp_path)
        assert result == "gptme_quota"

    def test_returns_none_when_no_ref(self, tmp_path) -> None:
        result = _inspect_gptme_failure(
            _make_plan_stub("no-gptme-session"), tmp_dir=tmp_path
        )
        assert result is None

    def test_returns_none_for_clean_trajectory(self, tmp_path) -> None:
        session_id = "gptme-session-222"
        traj = tmp_path / "gptme-clean.jsonl"
        traj.write_text('{"role": "assistant", "content": "Done."}\n')
        ref = tmp_path / f"gptme-traj-{session_id}.path"
        ref.write_text(str(traj))
        result = _inspect_gptme_failure(_make_plan_stub(session_id), tmp_dir=tmp_path)
        assert result is None

    def test_returns_none_for_tool_output_failure_evidence(self, tmp_path) -> None:
        # A tool command that failed on its own credentials is ordinary work
        # failure; it must not be read as a provider infra failure.
        session_id = "gptme-session-444"
        traj = tmp_path / "gptme-tool-output.jsonl"
        records = [
            {
                "role": "tool",
                "content": "fatal: Authentication failed for "
                "https://github.com/example/repo",
            },
            {"role": "tool", "content": "class RateLimitError(Exception): pass"},
        ]
        traj.write_text("".join(json.dumps(record) + "\n" for record in records))
        ref = tmp_path / f"gptme-traj-{session_id}.path"
        ref.write_text(str(traj))
        result = _inspect_gptme_failure(_make_plan_stub(session_id), tmp_dir=tmp_path)
        assert result is None

    def test_long_tool_output_fragment_is_not_infra(self, tmp_path) -> None:
        traj = tmp_path / "long-tool-output.jsonl"
        traj.write_text(
            json.dumps(
                {
                    "role": "system",
                    "content": "x" * 5000 + " Authentication failed",
                    "tool_use_id": "ordinary-tool-output",
                }
            )
            + "\n"
        )
        assert (
            _inspect_gptme_failure(
                _make_plan_stub("long-tool"), trajectory=str(traj), tmp_dir=tmp_path
            )
            is None
        )

    def test_long_terminal_error_record_is_preserved(self, tmp_path) -> None:
        traj = tmp_path / "long-terminal-error.jsonl"
        traj.write_text(
            json.dumps({"role": "assistant", "content": "previous work"})
            + "\n"
            + json.dumps(
                {
                    "role": "system",
                    "content": "error: auth_error\n" + "x" * 5000,
                    "metadata": {"error": True, "error_class": "auth_error"},
                }
            )
            + "\n"
        )
        assert (
            _inspect_gptme_failure(
                _make_plan_stub("long-error"), trajectory=str(traj), tmp_dir=tmp_path
            )
            == "gptme_auth"
        )

    def test_unicode_line_separator_does_not_hide_terminal_error(
        self, tmp_path
    ) -> None:
        traj = tmp_path / "unicode-terminal-error.jsonl"
        traj.write_text(
            json.dumps({"role": "assistant", "content": "a\u2028b"}, ensure_ascii=False)
            + "\n"
            + json.dumps({"role": "error", "content": "error: auth_error"})
            + "\n"
        )
        assert (
            _inspect_gptme_failure(
                _make_plan_stub("unicode-error"), trajectory=str(traj), tmp_dir=tmp_path
            )
            == "gptme_auth"
        )

    def test_json_terminal_error_body_is_not_filtered_twice(self, tmp_path) -> None:
        traj = tmp_path / "json-terminal-error.jsonl"
        traj.write_text(
            json.dumps(
                {
                    "role": "error",
                    "content": json.dumps({"message": "status 402 Payment Required"}),
                }
            )
            + "\n"
        )
        assert (
            _inspect_gptme_failure(
                _make_plan_stub("json-error"), trajectory=str(traj), tmp_dir=tmp_path
            )
            == "gptme_quota"
        )

    def test_returns_model_unavailable_on_exit77_trajectory(self, tmp_path) -> None:
        session_id = "gptme-session-333"
        traj = tmp_path / "gptme-session.jsonl"
        traj.write_text(
            '{"role": "system", "content": "error: model_unavailable\\n'
            'Error code: 404 - No endpoints found for deepseek/deepseek-v4.1-flash", '
            '"metadata": {"error": true, "error_class": "model_unavailable", '
            '"exit_code": 77}}\n'
        )
        ref = tmp_path / f"gptme-traj-{session_id}.path"
        ref.write_text(str(traj))
        result = _inspect_gptme_failure(_make_plan_stub(session_id), tmp_dir=tmp_path)
        assert result == "gptme_model_unavailable"


def _make_plan_stub(session_id: str) -> ItemPlan:
    """Minimal ItemPlan stub for infra-inspection tests."""

    return ItemPlan(
        index=1,
        repo="gptme/gptme-contrib",
        number="1601",
        title="test",
        types=("pr_update",),
        skip_item=False,
        lifecycle_decisions=[],
        dry_run_intents=[],
        instruction_kind=None,
        prompt="test prompt",
        timeout=900,
        time_desc="~10 minutes",
        backend="grok-build",
        model="grok-3",
        record_model="grok-3",
        slug="gptme-gptme-contrib_1601_1",
        session_id=session_id,
        record_file="/tmp/test-record.json",
        trajectory_path="",
        claim_mode="acquire",
        claim_key=None,
        claim_agent=None,
        ack_intent=False,
        arc_id=None,
        runner_argv=["/fake/run.sh"],
        runner_env={},
    )


class TestGrokBuildInfraFailureRecordedInLedger:
    """End-to-end: grok-build 402 death should record infra_failure in the ledger."""

    def test_grok_build_quota_death_sets_infra_failure(self, tmp_path) -> None:
        """A grok-build session that exits 1 with a 402 log → infra_failure=grok_build_quota."""
        item = make_item(types=["notification"], number=0)
        work_file = _write_work_file(tmp_path, item)
        config = make_config(tmp_path)
        session_ref: Path | None = None

        def run_cmd(argv, **kwargs):
            nonlocal session_ref
            argv = [str(arg) for arg in argv]
            if "/fake/run.sh" in argv:
                env = kwargs.get("env", {})
                session_id = env.get("GROK_BUILD_SESSION_ID", "test-grok-session")
                log = tmp_path / "grok-error.log"
                log.write_text(
                    "Starting grok-build session\n"
                    "API error (status 402 Payment Required): "
                    "Grok Build usage balance exhausted\n"
                )
                # Ref must live in /tmp (the default tmp_dir in _inspect_grok_failure),
                # matching how the real grok-build runner writes it.
                ref = Path("/tmp") / f"grok-build-session-log-ref-{session_id}.txt"
                ref.write_text(str(log))
                session_ref = ref
                return subprocess.CompletedProcess(argv, 1, "", "")
            stdout = "abc123\n" if "rev-parse" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        try:
            rc = run_work_file(
                work_file,
                config,
                make_hooks(run_cmd=run_cmd),
                backend="grok-build",
            )
        finally:
            if session_ref is not None:
                session_ref.unlink(missing_ok=True)

        assert rc == 1
        completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
        assert completed["infra_failure"] == "grok_build_quota"
        assert completed["exit_code"] == 1
        assert completed["outcome"] == "failed"

    def test_gptme_auth_death_sets_infra_failure(self, tmp_path) -> None:
        """A gptme session that exits 1 with a 401 trajectory → infra_failure=gptme_auth."""
        item = make_item(types=["notification"], number=0)
        work_file = _write_work_file(tmp_path, item)
        config = make_config(tmp_path)
        session_ref: Path | None = None

        def run_cmd(argv, **kwargs):
            nonlocal session_ref
            argv = [str(arg) for arg in argv]
            if "/fake/run.sh" in argv:
                env = kwargs.get("env", {})
                session_id = env.get("BOB_SESSION_ID", "test-gptme-session")
                traj = tmp_path / "gptme-traj.jsonl"
                traj.write_text(
                    '{"role": "error", "content": "API error (status 401 Unauthorized): invalid api key"}\n'
                )
                # Ref must live in /tmp (the default tmp_dir in _inspect_gptme_failure).
                ref = Path("/tmp") / f"gptme-traj-{session_id}.path"
                ref.write_text(str(traj))
                session_ref = ref
                return subprocess.CompletedProcess(argv, 1, "", "")
            stdout = "abc123\n" if "rev-parse" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        try:
            rc = run_work_file(
                work_file,
                config,
                make_hooks(run_cmd=run_cmd),
                backend="gptme",
            )
        finally:
            if session_ref is not None:
                session_ref.unlink(missing_ok=True)

        assert rc == 1
        completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
        assert completed["infra_failure"] == "gptme_auth"

    @pytest.mark.parametrize(
        ("exit_code", "error", "infra_failure"),
        [
            (75, "status 429: rate limit", "gptme_rate_limit"),
            (76, "status 401 Unauthorized: invalid api key", "gptme_auth"),
        ],
    )
    @pytest.mark.parametrize(
        "trajectory_source", ["ref", "durable", "stale", "stale_ref", "none"]
    )
    def test_gptme_exit_75_76_infra_failure_vs_lock_busy(
        self,
        tmp_path,
        exit_code: int,
        error: str,
        infra_failure: str,
        trajectory_source: str,
    ) -> None:
        """Fresh 429/401 evidence makes 75/76 a failure; absent/stale evidence defers.

        The code alone is ambiguous (gptme/gptme-contrib#2084 made gptme's
        real 75 visible); the trajectory is the cause signal.
        """
        item = make_item(types=["notification"], number=0)
        work_file = _write_work_file(tmp_path, item)
        config = make_config(tmp_path, gptme_log_root=tmp_path / "gptme-runs")
        session_ref: Path | None = None
        expect_deferred = trajectory_source in ("stale", "stale_ref", "none")

        def run_cmd(argv, **kwargs):
            nonlocal session_ref
            argv = [str(arg) for arg in argv]
            if "/fake/run.sh" in argv:
                env = kwargs.get("env", {})
                session_id = env.get("BOB_SESSION_ID", "test-gptme-session")
                if trajectory_source != "none":
                    traj = (
                        config.resolved_gptme_log_root
                        / f"gptme-logs-{session_id}"
                        / "session"
                        / "conversation.jsonl"
                    )
                    traj.parent.mkdir(parents=True)
                    traj.write_text(
                        json.dumps({"role": "error", "content": error}) + "\n"
                    )
                    # Freeze freshness independent of how fast the test runs.
                    os.utime(
                        traj, (1, 1) if expect_deferred else (2000000000, 2000000000)
                    )
                    if trajectory_source in ("ref", "stale_ref"):
                        ref = Path("/tmp") / f"gptme-traj-{session_id}.path"
                        ref.write_text(str(traj))
                        if trajectory_source == "stale_ref":
                            os.utime(ref, (1, 1))
                        session_ref = ref
                return subprocess.CompletedProcess(argv, exit_code, "", "")
            stdout = "abc123\n" if "rev-parse" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        try:
            run_work_file(
                work_file, config, make_hooks(run_cmd=run_cmd), backend="gptme"
            )
        finally:
            if session_ref is not None:
                session_ref.unlink(missing_ok=True)

        completed = [r for r in _ledger_rows(config) if r["phase"] == "completed"][0]
        assert completed["exit_code"] == exit_code
        if expect_deferred:
            assert completed.get("infra_failure") is None
            assert completed["outcome"] != "failed"
        else:
            assert completed["infra_failure"] == infra_failure
            assert completed["outcome"] == "failed"


# --- Effect=observed suppression for failed sessions (gptme/gptme-contrib#1601) ---


class TestFailedSessionEffectSignal:
    """A failed session (exit_code != 0) must not record effect=observed.

    Root cause documented in gptme/gptme-contrib#1601: a 23s grok-build 402
    death carried effect=observed in the ledger because the delivery check
    found an earlier session's comment. This caused pm_dispatch_recovery to
    treat it as "progressing" (retry budget 8, backoff 120s) instead of the
    free infra class, producing 10 re-arms on an unchanged head.
    """

    def test_failed_session_with_delivery_check_does_not_report_observed(
        self, tmp_path
    ) -> None:
        """exit_code=1 + delivery check claiming "handled" → effect must NOT be observed.

        Uses a ``notification`` item (in THREAD_DELIVERABLE_TYPES but NOT in
        PR_OBSERVE_TYPES) so the PR-state diff step is skipped and the test
        does not need to intercept the real ``gh pr view`` call that
        ``update_record_pr_state`` would otherwise make.
        """
        # notification is in THREAD_DELIVERABLE_TYPES → delivery check runs
        # notification is NOT in PR_OBSERVE_TYPES → pr-state diff is skipped
        item = make_item(types=["notification"], number=1597)
        plan = _make_plan_for_effect_test(tmp_path, item)
        record_file = Path(plan.record_file)
        record_file.parent.mkdir(parents=True, exist_ok=True)
        # Record with no before/after PR snapshot (session died in 23s).
        record_file.write_text(json.dumps({"outcome": "failed"}), encoding="utf-8")
        outcome = _make_outcome(exit_code=1)
        config = make_config(tmp_path)
        hooks = _make_hooks_with_handled_delivery(tmp_path)

        effect = run_post_session(plan, item, outcome, config, hooks)

        # A failed session must not report effect=observed even when the
        # delivery check returns "handled" — delivery may have found a
        # comment from a previous dispatch.
        assert (
            effect != "observed"
        ), f"effect={effect!r} — failed session incorrectly reported as observed"

    def test_successful_session_with_delivery_check_can_be_observed(
        self, tmp_path
    ) -> None:
        """exit_code=0 + verified delivery → effect=observed is still correct."""
        item = make_item(types=["notification"], number=1597)
        plan = _make_plan_for_effect_test(tmp_path, item)
        record_file = Path(plan.record_file)
        record_file.parent.mkdir(parents=True, exist_ok=True)
        record_file.write_text(json.dumps({"outcome": "productive"}), encoding="utf-8")
        outcome = _make_outcome(exit_code=0)
        config = make_config(tmp_path)
        hooks = _make_hooks_with_handled_delivery(tmp_path)

        effect = run_post_session(plan, item, outcome, config, hooks)

        assert effect == "observed"

    def test_failed_session_without_snapshot_is_unknown_not_observed(
        self, tmp_path
    ) -> None:
        """exit_code=1 + no PR snapshot + no delivery check → effect must be unknown."""
        item = make_item(types=["notification"], number=0)
        plan = _make_plan_for_effect_test(tmp_path, item)
        record_file = Path(plan.record_file)
        record_file.parent.mkdir(parents=True, exist_ok=True)
        record_file.write_text(json.dumps({"outcome": "failed"}), encoding="utf-8")
        outcome = _make_outcome(exit_code=1)
        config = make_config(tmp_path)
        hooks = make_hooks()

        effect = run_post_session(plan, item, outcome, config, hooks)

        assert effect == "unknown"
        assert effect != "observed"

    def test_failed_session_pr_snapshot_unchanged_is_none_not_observed(
        self, tmp_path
    ) -> None:
        """exit_code=1 + PR head unchanged + delivery "handled" → effect=none, not observed.

        Uses fetch_pr_snapshot hook to avoid a real ``gh pr view`` call so
        the PR state diff step can run with predictable before/after values.
        """
        item = make_item(types=["pr_update"])
        plan = _make_plan_for_effect_test(tmp_path, item)
        record_file = Path(plan.record_file)
        record_file.parent.mkdir(parents=True, exist_ok=True)
        record_file.write_text(json.dumps({"outcome": "failed"}), encoding="utf-8")
        # before snapshot captured before the session started
        before_snap = {"headRefOid": "abc123", "state": "OPEN", "mergeCommit": None}
        outcome = _make_outcome(exit_code=1, pr_before_json=json.dumps(before_snap))
        config = make_config(tmp_path)

        # Provide a fake fetch so the after snapshot matches (head unchanged).
        def fake_fetch(repo: str, number: int) -> dict[str, str]:
            return {"headRefOid": "abc123", "state": "OPEN", "mergeCommit": ""}

        hooks = _make_hooks_with_handled_delivery(tmp_path)
        hooks = RunItemHooks(
            runner=hooks.runner,
            run_cmd=hooks.run_cmd,
            delivery_check=hooks.delivery_check,
            fetch_pr_snapshot=fake_fetch,
        )

        effect = run_post_session(plan, item, outcome, config, hooks)

        assert (
            effect == "none"
        ), f"effect={effect!r} — failed session with unchanged head should be 'none'"
        assert effect != "observed"


def _make_plan_for_effect_test(tmp_path: Path, item: RunItem) -> ItemPlan:
    """Build an ItemPlan for effect-signal tests."""
    from gptme_runloops.run_item import derive_session_id, item_slug

    slug = item_slug(item.repo, item.number_str, 1)
    session_id = derive_session_id(slug, 0)
    records_dir = tmp_path / "records"
    records_dir.mkdir(parents=True, exist_ok=True)
    return ItemPlan(
        index=1,
        repo=item.repo,
        number=item.number_str,
        title=item.title,
        types=item.types,
        skip_item=False,
        lifecycle_decisions=[],
        dry_run_intents=[],
        instruction_kind=None,
        prompt="test prompt",
        timeout=900,
        time_desc="~10 minutes",
        backend="grok-build",
        model="grok-3",
        record_model="grok-3",
        slug=slug,
        session_id=session_id,
        record_file=str(records_dir / f"{slug}.json"),
        trajectory_path="",
        claim_mode="acquire",
        claim_key=None,
        claim_agent=None,
        ack_intent=False,
        arc_id=None,
        runner_argv=["/fake/run.sh"],
        runner_env={},
    )


def _make_outcome(*, exit_code: int = 0, pr_before_json: str = "") -> RunItemOutcome:
    """Build a minimal RunItemOutcome for effect-signal tests."""
    return RunItemOutcome(
        exit_code=exit_code,
        duration_seconds=23,
        started_epoch=0,
        started_iso="2026-09-03T17:40:00+00:00",
        trajectory_path="",
        pr_before_json=pr_before_json,
        latency_context_json="[]",
        ack_result_json="",
    )


def _make_hooks_with_handled_delivery(tmp_path: Path) -> RunItemHooks:
    """Build hooks where the delivery check always returns outcome=handled (exit 0)."""

    def run_cmd(argv, **kwargs):
        argv = [str(a) for a in argv]
        # Delivery check → "handled" response
        if any("delivery" in a or "check" in a for a in argv):
            return subprocess.CompletedProcess(argv, 0, '{"outcome":"handled"}', "")
        stdout = "abc123\n" if "rev-parse" in argv else ""
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    return make_hooks(
        run_cmd=run_cmd,
        delivery_check=["/fake/delivery-check.sh"],
    )


@pytest.mark.parametrize(
    "extra", [[], ["pr_update", "merge_ready", "reviewer_needs_fix"]]
)
def test_contributor_review_normalizes_before_lifecycle(tmp_path, extra) -> None:
    item = make_item(types=[*extra, "contributor_unreviewed"])
    assert item.types == ("contributor_unreviewed",)
    assert item.type_label == "contributor_unreviewed"
    assert issue_coordination_key(item.types, item.repo, item.number) == (
        "github:gptme/gptme-contrib#1234"
    )
    io = FakeLifecycleIO(check=SelfMergeCheckResult(eligible=True), merge_ok=True)
    plan, lifecycle, io = _plan_for(tmp_path, item, io)
    assert io.merged == []
    assert io.triggered == []
    assert not lifecycle.skip_item
    assert "Contributor Initial Review" in plan.prompt
    # Review-only normalization must not fall back to the generic 900s budget.
    config = make_config(tmp_path)
    assert plan.timeout == config.adjudication_timeout
    assert config.adjudication_time_desc in plan.prompt
    assert "RULES" not in plan.prompt
    assert "contributor_unreviewed" in PR_OBSERVE_TYPES
    assert "contributor_unreviewed" not in PR_STATE_TYPES


def test_contributor_review_direct_construction_also_normalizes() -> None:
    item = RunItem(
        repo="o/r",
        number=1,
        title="PR",
        detail="",
        all_numbers=("1",),
        types=("pr_update", "contributor_unreviewed", "merge_ready"),
        type_label="pr_update+contributor_unreviewed+merge_ready",
    )
    assert item.types == ("contributor_unreviewed",)
    assert item.to_merge_lifecycle_item().types == ("contributor_unreviewed",)


@pytest.mark.parametrize("reviewed", [True, False, None])
def test_contributor_review_effect_requires_exact_head_review(
    tmp_path, monkeypatch, reviewed
) -> None:
    config, item, plan, outcome, hooks, run_cmd = _unmoved_comment_deliverable_fixture(
        tmp_path, ("contributor_unreviewed", "pr_update", "merge_ready")
    )
    # Exercise an eligible miss, not the separate missing-login stop policy.
    item = make_item(
        types=["contributor_unreviewed", "pr_update", "merge_ready"],
        detail="managed_logins=Bob",
    )
    monkeypatch.setattr(
        "gptme_runloops.run_item.contributor_review_skip_observed",
        lambda *a, **kw: False,
    )
    calls = []

    def review_since(*args, **kwargs):
        calls.append((args, kwargs))
        return reviewed

    monkeypatch.setattr("gptme_runloops.run_item.viewer_review_since", review_since)
    # Even apparent PR movement cannot substitute for the required review.
    hooks.fetch_pr_snapshot = lambda repo, num: {
        "state": "OPEN",
        "headRefOid": "new-head",
        "mergeCommit": None,
    }
    run_cmd.on(
        "graphql", stdout=_viewer_activity_json(comment_at="2026-07-11T10:03:00Z")
    )
    hooks.wait_merge_gate = ["/fake/wait-merge"]
    effect = run_post_session(plan, item, outcome, config, hooks)
    assert calls
    assert effect == (
        "observed" if reviewed else "none" if reviewed is False else "unknown"
    )
    assert not run_cmd.find("/fake/wait-merge")
    assert not run_cmd.find("/fake/check-delivery.py")


@pytest.mark.parametrize("reviewed", [True, False, None])
@pytest.mark.parametrize("source", ["carried", "pending", "both"])
def test_contributor_review_preserves_suppressed_notification_work(
    tmp_path, monkeypatch, reviewed, source
) -> None:
    config, _, plan, outcome, hooks, _ = _unmoved_comment_deliverable_fixture(
        tmp_path, ("pr_update", "contributor_unreviewed", "mention")
    )
    snapshot = {"id": "555", "updated_at": "2026-10-23T15:00:00Z"}
    item = make_item(
        types=["pr_update", "contributor_unreviewed", "mention"],
        notification_states=[snapshot] if source != "pending" else [],
    )
    config.state_dir.mkdir(parents=True, exist_ok=True)
    config.pending_state_dir.mkdir(parents=True, exist_ok=True)
    cooldown = tmp_path / "cooldown"
    cooldown.mkdir()
    monkeypatch.setenv("PM_DISPATCH_COOLDOWN_DIR", str(cooldown))
    monkeypatch.setenv("PM_SLOT_KEY", f"{item.repo}#{item.number}")
    marker = cooldown / f"{item.repo.replace('/', '-')}-{item.number}.event"
    logged_marker = marker.with_suffix(".event_logged")
    for path in (marker, logged_marker):
        path.write_text("launch-fingerprint")
    old_watermark = "2026-10-22T15:00:00Z"
    (config.state_dir / "notif-555.state").write_text(old_watermark)
    if source != "carried":
        (config.pending_state_dir / "notif-555.state").write_text(
            snapshot["updated_at"]
        )
        (config.pending_state_dir / "notif-555.map").write_text(
            f"{item.repo}#{item.number}"
        )
    pr_state = f"{item.repo.replace('/', '-')}-pr-{item.number}.state"
    (config.pending_state_dir / pr_state).write_text("unhandled-pr-update")
    monkeypatch.setattr(
        "gptme_runloops.run_item.viewer_review_since", lambda *a, **kw: reviewed
    )

    run_post_session(plan, item, outcome, config, hooks)
    promote_notification_states(config)

    # Neither the immutable launch snapshot nor the current pending directory
    # may consume a human mention suppressed by the review-only prompt.
    assert (config.state_dir / "notif-555.state").read_text() == old_watermark
    assert not (config.state_dir / "notif-555.map").exists()
    assert not (config.state_dir / pr_state).exists()
    assert (config.pending_state_dir / "notif-555.state").exists() == (
        source != "carried"
    )
    # Only a confirmed submitted review may retain the launch fingerprint;
    # absent or unreadable review evidence must permit the next poll to retry.
    # Confirmed prompt-skips are graded observed but still clear the stamp
    # (shared slot key; eligibility can return). The default skip probe here
    # is unobservable, so False stays a retry.
    assert marker.exists() == (reviewed is True)
    assert logged_marker.exists() == (reviewed is True)


@pytest.mark.parametrize("reviewed", [True, False, None])
def test_contributor_review_does_not_claim_suppressed_work_or_author_commits(
    tmp_path, monkeypatch, reviewed
) -> None:
    config, item, plan, outcome, hooks, _, latency_calls = _post_session_fixture(
        tmp_path, types=("contributor_unreviewed", "pr_update", "mention")
    )
    monkeypatch.setattr(
        "gptme_runloops.run_item.viewer_review_since", lambda *a, **kw: reviewed
    )
    # The contributor changed the PR during our review; that is not our work.
    run_post_session(plan, item, outcome, config, hooks)
    record = json.loads(Path(plan.record_file).read_text(encoding="utf-8"))
    assert record["deliverables"] == []
    assert latency_calls == []


@pytest.mark.parametrize(
    "skipped, expected_effect, marker_kept",
    [
        (True, "observed", False),
        (False, "none", False),
        (None, "none", False),
    ],
)
def test_contributor_review_prompt_skip_is_observed_without_keeping_fingerprint(
    tmp_path, monkeypatch, skipped, expected_effect, marker_kept
) -> None:
    config, item, plan, outcome, hooks, _ = _unmoved_comment_deliverable_fixture(
        tmp_path, ("contributor_unreviewed",)
    )
    item = make_item(
        types=["contributor_unreviewed"],
        detail="managed_logins=Alice",
    )
    cooldown = tmp_path / "cooldown"
    cooldown.mkdir()
    monkeypatch.setenv("PM_DISPATCH_COOLDOWN_DIR", str(cooldown))
    monkeypatch.setenv("PM_SLOT_KEY", f"{item.repo}#{item.number}")
    marker = cooldown / f"{item.repo.replace('/', '-')}-{item.number}.event"
    marker.write_text("launch-fingerprint")
    monkeypatch.setattr(
        "gptme_runloops.run_item.viewer_review_since", lambda *a, **kw: False
    )
    monkeypatch.setattr(
        "gptme_runloops.run_item.contributor_review_skip_observed",
        lambda *a, **kw: skipped,
    )

    effect = run_post_session(plan, item, outcome, config, hooks)
    assert effect == expected_effect
    assert marker.exists() is marker_kept


@pytest.mark.parametrize("reviewed", [False, None, "raises"])
@pytest.mark.parametrize(
    "detail",
    [
        "",
        "green",
        "managed_logins=",
        "managed_logins=Bob,",
        "managed_logins=Bob managed_logins=Alice",
    ],
)
def test_contributor_review_invalid_login_evidence_is_mandated_skip(
    tmp_path, monkeypatch, detail, reviewed
) -> None:
    from gptme_runloops.worker_records import contributor_review_skip_observed

    config, item, plan, outcome, hooks, _ = _unmoved_comment_deliverable_fixture(
        tmp_path, ("contributor_unreviewed",)
    )
    item = make_item(types=["contributor_unreviewed"], detail=detail)

    def observe_review(*args, **kwargs):
        if reviewed == "raises":
            raise RuntimeError("GitHub review observation unavailable")
        return reviewed

    monkeypatch.setattr("gptme_runloops.run_item.viewer_review_since", observe_review)

    def skip_observed(*args, **kwargs):
        assert kwargs["managed_logins"] == ()
        kwargs["runner"] = lambda *a, **kw: pytest.fail(
            "local skip needs no GitHub I/O"
        )
        return contributor_review_skip_observed(*args, **kwargs)

    monkeypatch.setattr(
        "gptme_runloops.run_item.contributor_review_skip_observed", skip_observed
    )
    assert run_post_session(plan, item, outcome, config, hooks) == "observed"


def test_contributor_review_skip_probe_uses_managed_logins_from_detail(
    tmp_path, monkeypatch
) -> None:
    config, item, plan, outcome, hooks, _ = _unmoved_comment_deliverable_fixture(
        tmp_path, ("contributor_unreviewed",)
    )
    item = make_item(
        types=["contributor_unreviewed"],
        detail="managed_logins=Alice,Bob",
    )
    calls = []

    def skip_observed(*args, **kwargs):
        calls.append(kwargs["managed_logins"])
        return True

    monkeypatch.setattr(
        "gptme_runloops.run_item.viewer_review_since", lambda *a, **kw: False
    )
    monkeypatch.setattr(
        "gptme_runloops.run_item.contributor_review_skip_observed", skip_observed
    )
    assert run_post_session(plan, item, outcome, config, hooks) == "observed"
    assert calls == [("Alice", "Bob")]


@pytest.mark.parametrize("delivery", [None, "orphan_no_delivery"])
@pytest.mark.parametrize("duration,infra", [(25, None), (120, "cc_auth"), (120, None)])
def test_failed_execution_never_consumes_unanswered_notification(
    tmp_path, cooldown_dir, monkeypatch, delivery, duration, infra
):
    """Execution failure is bounded by dispatch recovery, not reply promotion."""
    from gptme_runloops.run_item import promote_notification_states

    monkeypatch.setenv("PM_MAX_REDELIVERY_ATTEMPTS", "0")
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path,
        exit_code=1,
        item_kwargs={
            "notification_states": [{"id": "555", "updated_at": "2026-11-02T12:00:00Z"}]
        },
    )
    outcome.duration_seconds = duration
    outcome.infra_failure = infra
    if delivery is None:
        run_cmd.on("/fake/check-delivery.py", returncode=1, stdout="")
    else:
        run_cmd.on(
            "/fake/check-delivery.py",
            stdout=json.dumps({"outcome": delivery, "fallback_reply_posted": False}),
        )
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    (config.pending_state_dir / "notif-555.map").write_text("gptme/gptme-contrib#1234")
    (config.pending_state_dir / "notif-555.state").write_text("2026-11-02T12:00:00Z")
    marker = cooldown_dir / "gptme-gptme-contrib-1234.event"
    marker.write_text("event")
    for _ in range(3):
        run_post_session(plan, item, outcome, config, hooks)
        promote_notification_states(config)
    assert not (config.state_dir / "notif-555.state").exists()
    assert not marker.exists()
    counter = redelivery_attempts_file(config, item.repo, item.number)
    assert counter is not None and not counter.exists()


@pytest.mark.parametrize("delivery", ["handled", "orphan_no_delivery"])
def test_failed_execution_with_verified_reply_consumes_carried_notification(
    tmp_path, cooldown_dir, monkeypatch, delivery
):
    """A reply delivered before a later failure must not be dispatched twice."""
    monkeypatch.setenv("PM_MAX_REDELIVERY_ATTEMPTS", "2")
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path,
        exit_code=1,
        item_kwargs={
            "notification_states": [{"id": "555", "updated_at": "2026-11-02T12:00:00Z"}]
        },
    )
    run_cmd.on(
        "/fake/check-delivery.py",
        stdout=json.dumps(
            {
                "outcome": delivery,
                "needs_fallback_reply": delivery == "orphan_no_delivery",
                "fallback_reply_posted": delivery == "orphan_no_delivery",
            }
        ),
    )
    run_cmd.on("/fake/gate.py", returncode=1)
    run_post_session(plan, item, outcome, config, hooks)
    assert (config.state_dir / "notif-555.state").read_text() == "2026-11-02T12:00:00Z"


@pytest.mark.parametrize(
    "kind,types", [("issue", ("assigned_issue",)), ("pr", ("pr_update",))]
)
def test_failed_assignment_does_not_consume_issue_activity(
    tmp_path, cooldown_dir, kind, types
):
    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path,
        exit_code=1,
        types=types,
    )
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome":"orphan_no_delivery"}')
    run_cmd.on("/fake/gate.py", returncode=1)
    config.pending_state_dir.mkdir(parents=True)
    issue = config.pending_state_dir / f"gptme-gptme-contrib-{kind}-1234.state"
    issue.write_text("unanswered-assignment")
    run_post_session(plan, item, outcome, config, hooks)
    assert issue.exists()
    assert not (config.state_dir / issue.name).exists()


def test_failed_delivery_does_not_promote_repopulated_notifications(
    tmp_path, cooldown_dir, monkeypatch
):
    import gptme_runloops.run_item as mod

    config, item, plan, outcome, hooks, run_cmd, _ = _post_session_fixture(
        tmp_path, exit_code=1
    )
    run_cmd.on("/fake/check-delivery.py", stdout='{"outcome":"orphan_no_delivery"}')
    run_cmd.on("/fake/gate.py", returncode=1)
    original = mod.purge_pending_notif_state

    def repopulate(*args):
        result = original(*args)
        config.pending_state_dir.mkdir(parents=True, exist_ok=True)
        (config.pending_state_dir / "notif-555.map").write_text(
            "gptme/gptme-contrib#1234"
        )
        (config.pending_state_dir / "notif-555.state").write_text("new-human-event")
        return result

    monkeypatch.setattr(mod, "purge_pending_notif_state", repopulate)
    run_post_session(plan, item, outcome, config, hooks)
    assert not (config.state_dir / "notif-555.state").exists()


@pytest.mark.parametrize("sender", ["erik", "erbot"])
def test_erik_agent_message_floors_at_assigned_issue_tier(tmp_path, sender) -> None:
    """A principal's mail is not a 900 s fast-lane item (2026-11-12 cut mid-commit)."""
    from gptme_runloops.pm_dispatch import is_erik_agent_message

    config = make_config(tmp_path)
    detail = f"file=m.md sender={sender} subject=Fix it"
    assert timeout_tier(["agent_msg_reply"], False, config) == (900, "~10 minutes")
    assert timeout_tier(
        ["agent_msg_reply"], False, config, is_mention=is_erik_agent_message(detail)
    ) == (1500, "~20 minutes")


def test_claim_owner_is_the_runner_exported_agent_id(tmp_path, monkeypatch) -> None:
    """The worker's own claims must not deny against its parent's item claim."""
    plan, _, _ = _plan_for(tmp_path, make_item(), FakeLifecycleIO(), backend="gptme")
    from gptme_runloops.run_item import executor_agent_id

    assert plan.claim_agent == executor_agent_id()
    assert "preselect" not in plan.claim_agent
