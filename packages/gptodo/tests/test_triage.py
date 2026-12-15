"""Tests for the report-only waiting-stock triage engine (``gptodo.triage``)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from gptodo.frontmatter_compat import frontmatter
from gptodo.triage import (
    REASON_DEADLINE_UNEVALUATED,
    REASON_REARMED,
    REASON_RESOLVED_REF,
    REASON_TERMINAL_DEPENDENCY,
    TriageFinding,
    triage,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
PAST = (NOW - timedelta(days=1)).isoformat()
FUTURE = (NOW + timedelta(days=1)).isoformat()


def _write(tasks: Path, name: str, **meta: Any) -> Path:
    tasks.mkdir(parents=True, exist_ok=True)
    meta.setdefault("state", "waiting")
    meta.setdefault("created", "2026-12-01")
    path = tasks / f"{name}.md"
    path.write_text(frontmatter.dumps(frontmatter.Post(f"# {name}\n", **meta)))
    return path


def _receipts(tmp_path: Path, receipts: dict[str, dict[str, Any]]) -> None:
    """Receipts live next to ``tasks/`` in ``state/gate-receipts.json``."""
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "gate-receipts.json").write_text(json.dumps(receipts))


def _findings(tmp_path: Path, reason: str | None = None) -> list[TriageFinding]:
    found = triage(tmp_path / "tasks", now=NOW)
    return [f for f in found if reason is None or f.reason == reason]


def _names(findings: list[TriageFinding]) -> list[str]:
    return sorted(f.task for f in findings)


# --- resolved refs: only a receipt bound to the current ref counts -----------


def test_resolved_pr_receipt_for_current_ref_is_reported(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "a", gate={"kind": "pr", "ref": "o/r#1"})
    _receipts(
        tmp_path,
        {
            "a": {
                "task": "a",
                "last_checked": "2026-12-13T00:00:00+00:00",
                "result": "resolved",
                "source": "gate:pr o/r#1 (graphql)",
                "detail": "state MERGED",
            }
        },
    )
    found = _findings(tmp_path, REASON_RESOLVED_REF)
    assert _names(found) == ["a"]
    assert "MERGED" in found[0].detail


def test_changed_ref_is_not_resolved_by_receipt_for_old_ref(tmp_path: Path) -> None:
    # The receipt says o/r#1 merged; the task now waits on o/r#2. Not resolved.
    _write(tmp_path / "tasks", "a", gate={"kind": "pr", "ref": "o/r#2"})
    _receipts(
        tmp_path,
        {
            "a": {
                "task": "a",
                "last_checked": "2026-12-13T00:00:00+00:00",
                "result": "resolved",
                "source": "gate:pr o/r#1 (graphql)",
                "detail": "state MERGED",
            }
        },
    )
    assert _findings(tmp_path, REASON_RESOLVED_REF) == []


def test_waiting_receipt_is_not_reported_as_resolved(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "a", gate={"kind": "issue", "ref": "o/r#5"})
    _receipts(
        tmp_path,
        {
            "a": {
                "task": "a",
                "last_checked": "2026-12-13T00:00:00+00:00",
                "result": "waiting",
                "source": "gate:issue o/r#5 (graphql)",
                "detail": "state OPEN",
            }
        },
    )
    assert _findings(tmp_path, REASON_RESOLVED_REF) == []


def test_resolved_time_receipt_needs_the_same_deadline(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "t", gate={"kind": "time", "deadline": PAST})
    _write(
        tmp_path / "tasks",
        "moved",
        gate={"kind": "time", "deadline": (NOW - timedelta(hours=2)).isoformat()},
    )
    _receipts(
        tmp_path,
        {
            "t": {
                "task": "t",
                "last_checked": "2026-12-13T00:00:00+00:00",
                "result": "resolved",
                "source": "gate:time " + (NOW - timedelta(days=1)).isoformat(),
                "detail": "deadline reached",
            },
            "moved": {
                "task": "moved",
                "last_checked": "2026-12-13T00:00:00+00:00",
                "result": "resolved",
                "source": "gate:time " + (NOW - timedelta(days=1)).isoformat(),
                "detail": "deadline reached",
            },
        },
    )
    assert _names(_findings(tmp_path, REASON_RESOLVED_REF)) == ["t"]


def test_task_without_receipt_is_not_reported_resolved(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "a", gate={"kind": "pr", "ref": "o/r#1"})
    assert _findings(tmp_path, REASON_RESOLVED_REF) == []


def test_corrupt_receipts_read_as_empty_and_do_not_crash(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "a", gate={"kind": "pr", "ref": "o/r#1"})
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "gate-receipts.json").write_text("{not json")
    assert _findings(tmp_path, REASON_RESOLVED_REF) == []


def test_triage_never_touches_the_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("triage must not run subprocesses or probes")

    monkeypatch.setattr(subprocess, "run", boom)
    _write(tmp_path / "tasks", "a", gate={"kind": "pr", "ref": "o/r#1"})
    _write(tmp_path / "tasks", "b", depends=["https://github.com/o/r/issues/9"])
    assert triage(tmp_path / "tasks", now=NOW) == []


# --- terminal task dependencies ---------------------------------------------


def test_waiting_task_whose_all_deps_are_terminal_is_reported(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "done-dep", state="done")
    _write(tasks, "cancelled-dep", state="cancelled")
    _write(tasks, "w", depends=["done-dep", "cancelled-dep"])
    found = _findings(tmp_path, REASON_TERMINAL_DEPENDENCY)
    assert _names(found) == ["w"]
    assert "done-dep" in found[0].detail and "cancelled-dep" in found[0].detail


def test_one_open_dependency_blocks_the_finding(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "done-dep", state="done")
    _write(tasks, "open-dep", state="todo")
    _write(tasks, "w", depends=["done-dep", "open-dep"])
    assert _findings(tmp_path, REASON_TERMINAL_DEPENDENCY) == []


def test_missing_dependency_is_not_terminal(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "w", depends=["no-such-task"])
    assert _findings(tmp_path, REASON_TERMINAL_DEPENDENCY) == []


def test_url_dependency_is_unknown_so_not_flagged(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "done-dep", state="done")
    _write(tasks, "w", depends=["done-dep", "https://github.com/o/r/issues/9"])
    assert _findings(tmp_path, REASON_TERMINAL_DEPENDENCY) == []


def test_requires_takes_precedence_over_depends(tmp_path: Path) -> None:
    # Mirrors gate_watch/_load_task_info: a nonempty requires wins over depends.
    tasks = tmp_path / "tasks"
    _write(tasks, "done-dep", state="done")
    _write(tasks, "open-dep", state="todo")
    _write(tasks, "w", requires=["done-dep"], depends=["open-dep"])
    assert _names(_findings(tmp_path, REASON_TERMINAL_DEPENDENCY)) == ["w"]


def test_dependency_in_archive_counts_as_terminal(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks / "archive", "old-dep", state="done")
    _write(tasks, "w", depends=["old-dep"])
    assert _names(_findings(tmp_path, REASON_TERMINAL_DEPENDENCY)) == ["w"]


def test_non_waiting_task_is_never_flagged_for_dependencies(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "done-dep", state="done")
    _write(tasks, "t", state="todo", depends=["done-dep"])
    assert _findings(tmp_path, REASON_TERMINAL_DEPENDENCY) == []


# --- passed deadline without a receipt at/after it --------------------------


def test_passed_deadline_with_no_receipt_is_reported(tmp_path: Path) -> None:
    _write(
        tmp_path / "tasks",
        "d",
        gate={
            "kind": "decision",
            "actor": "erik",
            "question": "y/n",
            "default": "no",
            "deadline": PAST,
            "on_timeout": "escalate",
            "reversible": False,
        },
    )
    found = _findings(tmp_path, REASON_DEADLINE_UNEVALUATED)
    assert _names(found) == ["d"]


def test_receipt_before_the_deadline_does_not_count(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "d", gate={"kind": "pr", "ref": "o/r#1", "deadline": PAST})
    _receipts(
        tmp_path,
        {
            "d": {
                "task": "d",
                "last_checked": (NOW - timedelta(days=2)).isoformat(),
                "result": "waiting",
                "source": "gate:pr o/r#1 (graphql)",
                "detail": "state OPEN",
            }
        },
    )
    assert _names(_findings(tmp_path, REASON_DEADLINE_UNEVALUATED)) == ["d"]


def test_receipt_at_or_after_the_deadline_clears_the_finding(tmp_path: Path) -> None:
    deadline = (NOW - timedelta(hours=1)).isoformat()
    _write(tmp_path / "tasks", "d", gate={"kind": "pr", "ref": "o/r#1", "deadline": deadline})
    _receipts(
        tmp_path,
        {
            "d": {
                "task": "d",
                "last_checked": (NOW - timedelta(minutes=30)).isoformat(),
                "result": "timeout",
                "source": "gate:pr o/r#1 (graphql)",
                "detail": "deadline passed",
            }
        },
    )
    assert _findings(tmp_path, REASON_DEADLINE_UNEVALUATED) == []


def test_future_deadline_is_not_flagged(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "d", gate={"kind": "time", "deadline": FUTURE})
    assert _findings(tmp_path, REASON_DEADLINE_UNEVALUATED) == []


def test_deadline_finding_ignores_non_waiting_tasks(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "d", state="done", gate={"kind": "time", "deadline": PAST})
    assert _findings(tmp_path, REASON_DEADLINE_UNEVALUATED) == []


# --- rearmed waiting spells ---------------------------------------------------


def test_three_waiting_spells_are_reported(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "r", waiting_spell_count=3)
    found = _findings(tmp_path, REASON_REARMED)
    assert _names(found) == ["r"]
    assert "3" in found[0].detail


def test_two_waiting_spells_are_not_reported(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "r", waiting_spell_count=2)
    assert _findings(tmp_path, REASON_REARMED) == []


def test_garbage_spell_count_is_ignored(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "r", waiting_spell_count="many")
    assert _findings(tmp_path, REASON_REARMED) == []


def test_rearm_counted_only_for_waiting_tasks(tmp_path: Path) -> None:
    _write(tmp_path / "tasks", "r", state="todo", waiting_spell_count=5)
    assert _findings(tmp_path, REASON_REARMED) == []


# --- contract -------------------------------------------------------------------


def test_triage_is_read_only(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "done-dep", state="done")
    _write(tasks, "w", depends=["done-dep"], waiting_spell_count=4)
    _write(tasks, "d", gate={"kind": "time", "deadline": PAST})
    _receipts(tmp_path, {})
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    triage(tasks, now=NOW)
    after = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after


def test_findings_are_sorted_by_task_then_reason(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    _write(tasks, "z", waiting_spell_count=3)
    _write(tasks, "a", waiting_spell_count=3, gate={"kind": "time", "deadline": PAST})
    keys = [(f.task, f.reason) for f in triage(tasks, now=NOW)]
    assert keys == sorted(keys)


def test_finding_is_a_plain_dataclass_with_three_fields() -> None:
    finding = TriageFinding(task="t", reason=REASON_REARMED, detail="x")
    assert (finding.task, finding.reason, finding.detail) == ("t", REASON_REARMED, "x")
