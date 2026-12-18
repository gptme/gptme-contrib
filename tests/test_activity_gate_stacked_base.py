"""Regression tests for the stacked-PR skip in check_merge_ready.

A CLEAN/MERGEABLE PR with no CI evidence whose base is another PR's head branch
(a branch stack) is never merge-ready: GitHub reports CLEAN/MERGEABLE relative to its base, not the
default branch, and CI often never runs because workflows only trigger for PRs
into the default branch (gptme: master / feat/*). Without the skip, the
"no CI reported" grace path emits merge_ready and dispatches a monitoring
session whose only possible action is to wait for the base PR.

Observed: gptme/gptme#6429 (base ``fix-6417``, no CI, Greptile 5/5) was
dispatched as merge_ready on 2026-12-17 and again on 2026-12-18.

An unknown default branch must NOT suppress a real merge_ready (fail open).
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "github" / "activity-gate.sh"

TEST_REPO = "testorg/testrepo"
TEST_PR = 42
TEST_HEAD_SHA = "deadbeef1234"

# Fake gh: drives check_merge_ready. The PR is CLEAN/MERGEABLE and old enough to
# clear the no-CI grace window. TEST_BASE_REF controls the PR's base branch;
# TEST_DEFAULT_BRANCH controls what `gh repo view` reports (empty = unresolved).
FAKE_GH = r"""#!/usr/bin/env python3
from __future__ import annotations
import os, sys, json

argv = sys.argv[1:]
repo = os.environ.get("TEST_REPO", "testorg/testrepo")
pr_number = int(os.environ.get("TEST_PR_NUMBER", "42"))
head_sha = os.environ.get("TEST_HEAD_SHA", "abc123")
base_ref = os.environ.get("TEST_BASE_REF", "master")
default_branch = os.environ.get("TEST_DEFAULT_BRANCH", "master")
rollup = json.loads(os.environ.get("TEST_ROLLUP_JSON", "null"))

if not argv:
    sys.exit(2)

# `gh repo view <repo> --json defaultBranchRef --jq '.defaultBranchRef.name'`
if argv[0] == "repo" and len(argv) > 1 and argv[1] == "view":
    if not default_branch:
        sys.exit(1)
    print(default_branch)
    sys.exit(0)

if argv[0] == "pr" and len(argv) > 1 and argv[1] == "comment":
    sys.exit(0)

if argv[0] == "pr" and len(argv) > 1 and argv[1] == "list":
    pr = [{
        "number": pr_number,
        "title": "Test PR #%d" % pr_number,
        "baseRefName": base_ref,
        "updatedAt": os.environ.get("TEST_UPDATED_AT", "2026-06-12T00:00:00Z"),
        "comments": [],
        "latestReviews": [],
        "statusCheckRollup": rollup,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "headRefOid": head_sha,
        "isDraft": False,
    }]
    print(json.dumps(pr))
    sys.exit(0)

if argv[0] == "repo" and len(argv) > 1 and argv[1] == "list":
    sys.exit(0)

if argv[0] in ("issue", "run") and len(argv) > 1 and argv[1] == "list":
    print("[]")
    sys.exit(0)

if argv[0] == "api" and len(argv) > 1:
    path = argv[1]
    jq = argv[argv.index("--jq") + 1] if "--jq" in argv else ""
    if path == "repos/" + repo and "permissions" in jq:
        print("true")
        sys.exit(0)
    if "--jq" in argv:
        sys.exit(0)
    print("[]")
    sys.exit(0)

sys.exit(0)
"""


def _run_gate(
    tmp: Path,
    state_dir: Path,
    *,
    base_ref: str,
    default_branch: str = "master",
    rollup: object = None,
) -> subprocess.CompletedProcess[str]:
    fake_gh = tmp / "gh"
    fake_gh.write_text(FAKE_GH)
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["TEST_REPO"] = TEST_REPO
    env["TEST_PR_NUMBER"] = str(TEST_PR)
    env["TEST_HEAD_SHA"] = TEST_HEAD_SHA
    env["TEST_BASE_REF"] = base_ref
    env["TEST_DEFAULT_BRANCH"] = default_branch
    env["TEST_ROLLUP_JSON"] = json.dumps(rollup)
    # The script caches PR data under GH_CACHE_DIR, which defaults from the host
    # env; without pinning it every test in this module (and any earlier run)
    # shares one cache entry and reads the wrong baseRefName.
    env["GH_CACHE_DIR"] = str(state_dir / "gh-cache")
    for key in (
        "MERGE_READY_NO_CI_GRACE",
        "BOT_USERNAME",
        "GH_CACHE_TTL_PR",
        "GH_CACHE_TTL_LIVE_PR",
    ):
        env.pop(key, None)
    env["PATH"] = f"{tmp}:{env['PATH']}"

    return subprocess.run(
        [
            str(SCRIPT),
            "--author",
            "test-author",
            "--org",
            "testorg",
            "--repo",
            TEST_REPO,
            "--state-dir",
            str(state_dir),
            "--format",
            "jsonl",
        ],
        capture_output=True,
        text=True,
        env=env,
    )


def test_stacked_base_suppresses_merge_ready() -> None:
    """Base is another PR's branch → no merge_ready emit."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()

        result = _run_gate(tmp, state_dir, base_ref="fix-6417")
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" not in result.stdout, result.stdout


def test_default_base_still_emits_merge_ready() -> None:
    """Base is the default branch → merge_ready emits as before."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()

        result = _run_gate(tmp, state_dir, base_ref="master")
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" in result.stdout, result.stdout


def test_non_default_base_with_ci_evidence_still_emits() -> None:
    """A PR into feat/* with green CI is a legitimate merge target (P1 guard)."""
    rollup = [
        {
            "__typename": "CheckRun",
            "name": "tests",
            "conclusion": "SUCCESS",
            "checkSuite": {"workflowRun": {"workflow": {"name": "Tests"}}},
        }
    ]
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()

        result = _run_gate(tmp, state_dir, base_ref="feat/new-ui", rollup=rollup)
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" in result.stdout, result.stdout


def test_unresolved_default_branch_fails_open() -> None:
    """Unknown default branch must not suppress a real merge_ready."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        state_dir = tmp / "state"
        state_dir.mkdir()

        result = _run_gate(tmp, state_dir, base_ref="fix-6417", default_branch="")
        assert result.returncode in (0, 1), result.stderr
        assert "merge_ready" in result.stdout, result.stdout
