"""Tests for the self-merge gate's own sensitive paths and authority reasons.

These live in their own module rather than in ``test_self_merge_check.py``
because that file is already over the 2,000-line ratchet limit; new coverage
for the gate's authority code goes here so the oversized file does not grow.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "github"
    / "self-merge-check.py"
)
spec = importlib.util.spec_from_file_location("self_merge_check", MODULE_PATH)
if spec is None or spec.loader is None:
    pytest.skip(f"Could not load module from {MODULE_PATH}", allow_module_level=True)
self_merge_check = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = self_merge_check
spec.loader.exec_module(self_merge_check)


@pytest.mark.parametrize(
    "path",
    [
        # Moved out of gptme-contrib-lib into gptme_review by #2655.
        "packages/gptme-review/src/gptme_review/merge_policy.py",
        "packages/gptme-review/src/gptme_review/merge_policy.toml",
        # blocking_shortfall decides whether an AI review blocks a merge.
        "packages/gptme-review/src/gptme_review/policy.py",
    ],
)
def test_classify_review_policy_modules_blocked(path: str) -> None:
    assert self_merge_check.is_sensitive_path(path)
    category, reasons = self_merge_check.classify_category([path])
    assert category is None
    assert any("sensitive" in reason.lower() for reason in reasons)


@pytest.mark.parametrize(
    "path, expected_reason",
    [
        (
            "packages/gptme-review/src/gptme_review/merge_policy.py",
            "Merge policy authority changes require human merge",
        ),
        (
            "packages/gptme-review/src/gptme_review/policy.py",
            "Review policy authority changes require human merge",
        ),
    ],
)
def test_gate_authority_reasons_unconditional(path: str, expected_reason: str) -> None:
    """Gate-authority paths hold even when an allowlist would waive the prefix stop."""
    assert self_merge_check._gate_authority_reasons([path]) == [expected_reason]


def test_gate_authority_reasons_ignore_unrelated_paths() -> None:
    assert self_merge_check._gate_authority_reasons(["scripts/other.py"]) == []


def test_gate_authority_reasons_hold_the_whole_review_package() -> None:
    """Every review-package module is unconditional authority, not just policy.

    An allowlist can waive the sensitive-prefix stop, so the modules that
    produce the merge evidence must also be held unconditionally (erik,
    2026-11-30, matching bob#1650).
    """
    assert self_merge_check._gate_authority_reasons(
        ["packages/gptme-review/src/gptme_review/writer.py"]
    ) == ["Review package produces merge evidence; changes require human merge"]


def _evaluate_pr_with_files(files: list[dict]) -> Any:
    """Run evaluate_pr on a canned PR payload, independent of GitHub access."""
    pr_data = {
        "author": {"login": "TimeToBuildBob"},
        "title": "Test PR",
        "url": "https://github.com/gptme/gptme-contrib/pull/999",
        "files": files,
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        "isDraft": False,
        "state": "OPEN",
        "reviewDecision": None,
        "headRefOid": "abc123def456",
        "labels": [],
    }
    with (
        patch.object(self_merge_check, "fetch_pr", return_value=pr_data),
        patch.object(self_merge_check, "get_gh_user", return_value="TimeToBuildBob"),
        patch.object(self_merge_check, "merge_permission", return_value=True),
        patch.object(self_merge_check, "ai_review_abstained", return_value=False),
        patch.object(
            self_merge_check, "_fetch_contrib_pr_file_shapes", return_value=[]
        ),
        patch.object(self_merge_check, "_fetch_pr_file_shapes", return_value=[]),
        patch.object(self_merge_check, "run_gh_bytes", return_value=None),
        patch.object(
            self_merge_check, "_fetch_greptile_review_data", return_value=([], [])
        ),
        patch.object(
            self_merge_check,
            "fetch_greptile_status",
            return_value={"has_review": True, "unresolved": 0, "total": 1},
        ),
        patch.object(self_merge_check, "greptile_summary_score", return_value=5),
        patch.object(
            self_merge_check, "greptile_summary_reviewed_commit", return_value=None
        ),
        patch.object(
            self_merge_check,
            "fetch_unresolved_human_threads",
            return_value={"unresolved": 0, "total": 0, "authors": []},
        ),
    ):
        return self_merge_check.evaluate_pr(
            "gptme/gptme-contrib", 999, workspace_repos=["gptme/gptme-contrib"]
        )


def test_evaluate_pr_holds_a_change_to_policy_py() -> None:
    result = _evaluate_pr_with_files(
        [{"path": "packages/gptme-review/src/gptme_review/policy.py"}]
    )
    assert not result.eligible
    assert "Review policy authority changes require human merge" in result.reasons


@pytest.mark.parametrize(
    "files",
    [
        # Renamed onto policy.py: only the rename destination names it. The
        # source must NOT start with ``policy`` or it would satisfy the bare
        # ``startswith(".../gptme_review/policy")`` prefix on its own and the
        # test could not show that the destination triggers the hold.
        [
            {
                "path": "packages/gptme-review/src/gptme_review/policy.py",
                "previous_path": "packages/gptme-review/src/gptme_review/review_rules.py",
                "status": "renamed",
            }
        ],
        # Renamed away from policy.py: only the rename source names it. The
        # destination must NOT start with ``policy`` (e.g. ``policy_impl.py``
        # would), so only ``previous_path`` can trigger the hold.
        [
            {
                "path": "packages/gptme-review/src/gptme_review/review_rules.py",
                "previous_path": "packages/gptme-review/src/gptme_review/policy.py",
                "status": "renamed",
            }
        ],
    ],
)
def test_evaluate_pr_holds_a_rename_that_touches_policy_py(files: list[dict]) -> None:
    result = _evaluate_pr_with_files(files)
    assert not result.eligible
    assert "Review policy authority changes require human merge" in result.reasons
