"""What `gptodo plan` counts as the impact of finishing a task."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import PLAN_STATE_WEIGHTS, cli
from gptodo.utils import get_canonical_states


def _plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **dependents: str) -> dict:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    head = "---\ncreated: 2026-01-01T00:00:00\n"
    (tasks / "base.md").write_text(f"{head}state: active\n---\n# base\n")
    for name, state in dependents.items():
        (tasks / f"{name}.md").write_text(f"{head}state: {state}\ndepends: [base]\n---\n# {name}\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["plan", "base", "--json"], catch_exceptions=False)
    impact: dict = json.loads(result.output)["impact_analysis"]
    return impact


def test_every_open_state_has_a_weight() -> None:
    """A new state needs a decision here, not a silent zero."""
    finished = {"done", "cancelled", "expired", "ready_for_review"}
    assert set(PLAN_STATE_WEIGHTS) == set(get_canonical_states()) - finished


def test_scheduled_work_counts_more_than_the_backlog(tmp_path, monkeypatch) -> None:
    impact = _plan(tmp_path, monkeypatch, a="active", t="todo", b="backlog")
    score = {row["task"]: row["impact_contribution"] for row in impact["dependent_tasks"]}
    assert score["a"] > score["t"] > score["b"]


@pytest.mark.parametrize("state", ["waiting", "draft", "someday"])
def test_zero_weight_states_are_not_counted_or_scored(tmp_path, monkeypatch, state) -> None:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    head = "---\ncreated: 2026-01-01T00:00:00\n"
    (tasks / "base.md").write_text(f"{head}state: active\n---\n# base\n")
    (tasks / "deferred.md").write_text(
        f"{head}state: {state}\npriority: high\ndepends: [base]\n---\n# deferred\n"
    )
    (tasks / "inflight.md").write_text(f"{head}state: active\ndepends: [base]\n---\n# inflight\n")
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["plan", "base", "--json"], catch_exceptions=False)
    impact: dict = json.loads(result.output)["impact_analysis"]
    assert impact["would_unblock"] == 1
    assert [row["task"] for row in impact["dependent_tasks"]] == ["inflight"]
    assert impact["score"] == 3.0


@pytest.mark.parametrize("state", ["waiting", "draft", "someday", None])
def test_no_scored_dependents_does_not_claim_a_leaf(tmp_path, monkeypatch, state) -> None:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    head = "---\ncreated: 2026-01-01T00:00:00\n"
    (tasks / "base.md").write_text(f"{head}state: active\n---\n# base\n")
    if state is not None:
        (tasks / "deferred.md").write_text(
            f"{head}state: {state}\ndepends: [base]\n---\n# deferred\n"
        )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["plan", "base"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "No active, todo or backlog task depends on this task." in result.output
    assert "Low impact." in result.output
    assert "Few or no active, todo or backlog dependents." in result.output
    assert "leaf" not in result.output.lower()


@pytest.mark.parametrize("state", ["done", "cancelled", "expired", "ready_for_review"])
def test_a_finished_task_is_not_unblocked(tmp_path, monkeypatch, state) -> None:
    impact = _plan(tmp_path, monkeypatch, over=state, open="todo")
    assert impact["would_unblock"] == 1
    assert [row["task"] for row in impact["dependent_tasks"]] == ["open"]
