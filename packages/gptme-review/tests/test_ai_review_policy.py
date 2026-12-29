"""Shared AI-review blocking policy consumed by merge gates and renderers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
from gptme_review.policy import blocking_shortfall  # noqa: E402

# Standalone copies (sdist, or the package alone) lack the gptme-contrib files read below.
if Path(__file__).resolve().parents[2].name != "packages":
    pytest.skip("needs a gptme-contrib checkout", allow_module_level=True)

MODULE_PATH = REPO_ROOT / "scripts" / "github" / "self-merge-check.py"
spec = importlib.util.spec_from_file_location(
    "self_merge_check_shared_policy", MODULE_PATH
)
assert spec and spec.loader
smc = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = smc
spec.loader.exec_module(smc)


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "fp": "deadbeef1234",
        "severity": "P1",
        "isResolved": False,
        "replied": False,
        "superseded": False,
        "disposition": None,
    }
    row.update(overrides)
    return row


def test_open_p1_blocks() -> None:
    assert blocking_shortfall([_row()]) == [
        {
            "fp": "deadbeef1234",
            "severity": "P1",
            "reason": "P1 finding is not resolved",
        }
    ]


def test_resolution_requires_reply() -> None:
    assert blocking_shortfall([_row(isResolved=True)]) == [
        {
            "fp": "deadbeef1234",
            "severity": "P1",
            "reason": "P1 finding resolved without a reply (not disposed)",
        }
    ]
    assert (
        blocking_shortfall([_row(isResolved=True, replied=True)])[0]["reason"]
        == "P1 finding has no verified disposition"
    )


def test_retired_on_unchanged_lines_names_the_missing_disposition() -> None:
    """ErikBjare/bob#1810: omission by a later pass is not a disposition."""
    assert blocking_shortfall([_row(isResolved=True, retired_unchanged=True)]) == [
        {
            "fp": "deadbeef1234",
            "severity": "P1",
            "reason": (
                "P1 finding retired by the reviewer on unchanged lines (not "
                "disposed: reply with the fix or the counter-evidence)"
            ),
        }
    ]
    assert (
        blocking_shortfall(
            [
                _row(
                    isResolved=True,
                    retired_unchanged=True,
                    replied=True,
                    disposition={"reason": "accepted-tradeoff"},
                )
            ]
        )
        == []
    )
    assert blocking_shortfall([_row(severity="P2", retired_unchanged=True)]) == []


def test_explicit_disposition_or_supersession_clears() -> None:
    assert blocking_shortfall([_row(disposition={"reason": "accepted-tradeoff"})]) == []
    assert blocking_shortfall([_row(superseded=True)]) == []


def test_unreadable_severity_fails_closed_but_p2_does_not_block() -> None:
    assert blocking_shortfall([_row(severity=None)])[0]["reason"] == (
        "finding with unreadable severity is not resolved"
    )
    assert blocking_shortfall([_row(severity="P2")]) == []
    assert blocking_shortfall([_row(severity="P3")]) == []


def test_unknown_non_null_severity_fails_closed() -> None:
    for severity in ("CRITICAL", "high", "P1 ", ""):
        shortfalls = blocking_shortfall([_row(severity=severity)])
        assert shortfalls
        assert shortfalls[0]["reason"].endswith("finding is not resolved") or (
            shortfalls[0]["reason"]
            == "finding with unreadable severity is not resolved"
        )


def test_merge_gate_imports_the_shared_predicate() -> None:
    # The gate loads the module by path (to avoid the heavy package __init__),
    # so the module objects differ. Pin the same implementation two ways: the
    # defining source file, and the compiled code (a copy at the same path with
    # different logic would still differ in bytecode).
    gate = smc.blocking_shortfall
    assert (
        Path(gate.__code__.co_filename).resolve()
        == Path(blocking_shortfall.__code__.co_filename).resolve()
    )
    assert gate.__name__ == blocking_shortfall.__name__
    assert gate.__code__.co_code == blocking_shortfall.__code__.co_code


def test_block_p2_makes_an_open_p2_block_until_disposed() -> None:
    # Operator decision 2026-12-07: the self-merge gate blocks on any open finding.
    assert blocking_shortfall([_row(severity="P2")], block_p2=True)[0]["reason"] == (
        "P2 finding is not resolved"
    )
    assert blocking_shortfall([_row(severity="P3")], block_p2=True)
    assert (
        blocking_shortfall(
            [_row(severity="P2", isResolved=True, replied=True)], block_p2=True
        )
        == []
    )
    assert (
        blocking_shortfall(
            [_row(severity="P2", disposition={"reason": "won't fix"})], block_p2=True
        )
        == []
    )


def test_block_p2_exempts_reviewer_demoted_non_blocking_rows() -> None:
    # Round-cap and round-2+ test-file demotions have no thread to reply on.
    assert (
        blocking_shortfall([_row(severity="P2", non_blocking=True)], block_p2=True)
        == []
    )
    # The exemption never reaches P0/P1 or an unreadable severity.
    assert blocking_shortfall([_row(severity="P1", non_blocking=True)], block_p2=True)
    assert blocking_shortfall([_row(severity=None, non_blocking=True)], block_p2=True)


def test_fresh_blocking_finding_overrides_carried_demotion() -> None:
    from gptme_review.policy import carried_non_blocking_findings

    fp = "abcdef123456"
    previous = {
        "sha": "a" * 12,
        "non_blocking_findings": [
            {"fp": fp, "severity": "P2", "non_blocking": True},
        ],
    }
    final = {"sha": "a" * 12, "findings": [{"fp": fp, "severity": "P2"}]}
    assert carried_non_blocking_findings(previous, final, "a" * 40) == []


def test_reopened_retired_p2_overrides_demotion_at_gate() -> None:
    row = _row(severity="P2", non_blocking=True, retired_unchanged=True)
    assert blocking_shortfall([row], block_p2=True)[0]["reason"] == (
        "P2 finding is not resolved"
    )
    row["isResolved"] = True
    assert blocking_shortfall([row], block_p2=True) == []
    # Other consumers retain the existing P0/P1-only contract.
    row["isResolved"] = False
    assert blocking_shortfall([row]) == []


def test_gate_demotion_selection_shares_writer_override_contract() -> None:
    from gptme_review.policy import non_blocking_finding_fps

    fp = "abcdef123456"
    marker = {
        "findings": [{"fp": fp, "severity": "P2"}],
        "non_blocking_findings": [
            {"fp": fp, "severity": "P2", "non_blocking": True},
        ],
    }
    assert non_blocking_finding_fps(marker, review_current=True) == set()
    marker["findings"] = []
    assert non_blocking_finding_fps(marker, review_current=True) == {fp}
    assert non_blocking_finding_fps(marker, review_current=False) == set()
