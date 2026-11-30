"""Tests for the self-merge gate's own sensitive paths and authority reasons.

These live in their own module rather than in ``test_self_merge_check.py``
because that file is already over the 2,000-line ratchet limit; new coverage
for the gate's authority code goes here so the oversized file does not grow.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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
