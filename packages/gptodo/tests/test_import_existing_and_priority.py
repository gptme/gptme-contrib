"""`import` skips issues that already have a task, and reads priority labels as words."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.lib import map_priority_from_labels

URL = "https://github.com/o/r/issues/2"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "tasks/archive/2026").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    issue = {"number": 2, "title": "Two", "state": "open", "labels": [], "url": URL, "body": ""}
    issue |= {"tracking_ref": URL, "source": "github"}
    monkeypatch.setattr("gptodo.cli.fetch_github_issues", lambda *a, **k: [issue])
    return tmp_path


def _task(path: Path, tracking: str, state: str = "active") -> None:
    path.write_text(
        f"---\nstate: {state}\ncreated: 2026-12-01\ntracking: {tracking}\n---\n# Earlier\n"
    )


def _imported() -> int:
    args = ["import", "--source", "github", "--repo", "o/r", "--json"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    count: int = json.loads(result.output)["count"]
    return count


@pytest.mark.parametrize("where", ["archive/two.md", "archive/2026/two.md"])
def test_import_skips_an_issue_whose_task_was_archived(repo: Path, where: str) -> None:
    _task(repo / "tasks" / where, f"[{URL}]", "done")
    assert _imported() == 0
    assert list((repo / "tasks").glob("*.md")) == []


@pytest.mark.parametrize(
    "tracking",
    [
        "['o/r#2']",
        "'o/r#2'",
        "'O/R#2'",
        URL,
        f"{URL}#issuecomment-1",
        "https://github.com/o/r/pull/2",
    ],
)
def test_import_knows_every_spelling_of_the_reference(repo: Path, tracking: str) -> None:
    _task(repo / "tasks/short.md", tracking)
    assert _imported() == 0


@pytest.mark.parametrize("tracking", ["'o/r#22'", "'o/other#2'", "7", "[]", "not a reference"])
def test_import_still_creates_a_task_for_another_issue(repo: Path, tracking: str) -> None:
    _task(repo / "tasks/other.md", tracking)
    assert _imported() == 1


def test_status_github_agrees_about_archived_tasks(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo / "tasks/archive/two.md", "'o/r#2'", "done")
    result = CliRunner().invoke(cli, ["status", "--github", "--repo", "o/r"])
    assert result.exit_code == 0, result.output
    assert "1 untracked" not in result.output


@pytest.mark.parametrize(
    ("label", "priority"),
    [
        ("workflow", None),
        ("slow", None),
        ("allow-list", None),
        ("syntax-highlighting", None),
        ("low", "low"),
        ("priority:low", "low"),
        ("priority/medium", "medium"),
        ("High Priority", "high"),
        ("priority_urgent", "high"),
        ("P0-critical", "high"),
    ],
)
def test_priority_comes_from_whole_words(label: str, priority: str | None) -> None:
    assert map_priority_from_labels(["bug", label]) == priority
