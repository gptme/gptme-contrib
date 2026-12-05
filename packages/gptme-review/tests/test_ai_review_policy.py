"""Shared AI-review blocking policy consumed by merge gates and renderers."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
from gptme_review.policy import blocking_shortfall  # noqa: E402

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
    assert blocking_shortfall([_row(isResolved=True, replied=True)]) == []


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
            [_row(isResolved=True, retired_unchanged=True, replied=True)]
        )
        == []
    )
    assert blocking_shortfall([_row(severity="P2", retired_unchanged=True)]) == []


def test_explicit_disposition_or_supersession_clears() -> None:
    assert blocking_shortfall([_row(disposition={"reason": "rejected"})]) == []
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
