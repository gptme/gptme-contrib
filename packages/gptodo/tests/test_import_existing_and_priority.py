"""`import` skips issues that already have a task, and reads priority labels as words."""

from __future__ import annotations

import json
import os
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
        f"[7, {{ignored: value}}, ['nested'], '{URL}']",
    ],
)
def test_import_knows_every_spelling_of_the_reference(repo: Path, tracking: str) -> None:
    _task(repo / "tasks/short.md", tracking)
    assert _imported() == 0


@pytest.mark.parametrize(
    "tracking",
    [
        "'o/r#22'",
        "'o/other#2'",
        "'other/r#2'",
        "https://github.com/other/r/issues/2",
        "7",
        "[]",
        "not a reference",
        f"{{url: '{URL}'}}",
    ],
)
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


@pytest.mark.parametrize("field", ["related", "blocks"])
def test_references_do_not_own_an_issue(repo: Path, field: str) -> None:
    path = repo / "tasks/other.md"
    _task(path, "[]")
    path.write_text(path.read_text().replace("tracking: []", f"{field}: [{URL}]"))
    assert _imported() == 1


@pytest.mark.parametrize("ref", ["http://github.com/o/r/issues/2", "https://example.org/2"])
def test_import_keeps_exact_matching_for_unparsed_urls(
    repo: Path, monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    issue = {
        "number": 2,
        "title": "Two",
        "state": "open",
        "labels": [],
        "url": ref,
        "body": "",
        "tracking_ref": ref,
        "source": "github",
    }
    monkeypatch.setattr("gptodo.cli.fetch_github_issues", lambda *a, **k: [issue])
    _task(repo / "tasks/earlier.md", f"[{ref}]")
    assert _imported() == 0


@pytest.mark.parametrize("where", ["two.md", "archive/2026/two.md"])
def test_linear_import_skips_existing_identifier(
    repo: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    ref = "https://linear.app/team/issue/ENG-2/new-title"
    issue = {
        "number": "ENG-2",
        "title": "Two",
        "state": "open",
        "labels": [],
        "url": ref,
        "body": "",
        "tracking_ref": ref,
        "source": "linear",
    }
    monkeypatch.setattr("gptodo.cli.fetch_linear_issues", lambda *a, **k: [issue])
    _task(
        repo / "tasks" / where,
        "['https://linear.app/team/issue/eng-2/old-title']",
        "done",
    )
    result = CliRunner().invoke(cli, ["import", "--source", "linear", "--team", "ENG", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["count"] == 0
    assert list((repo / "tasks").rglob("*.md")) == [repo / "tasks" / where]


def test_status_with_no_tasks_directory(repo: Path) -> None:
    (repo / "tasks/archive/2026").rmdir()
    (repo / "tasks/archive").rmdir()
    (repo / "tasks").rmdir()
    result = CliRunner().invoke(cli, ["status", "--github", "--repo", "o/r"])
    assert result.exit_code == 0, result.output
    assert "1 untracked" in result.output
    assert not (repo / "tasks").exists()


@pytest.mark.parametrize("where", ["two.md", "archive/2026/two.md"])
@pytest.mark.parametrize("tracking", [f"[{URL}]", "'O/R#2'"])
@pytest.mark.parametrize("store", [None, "team"])
def test_status_and_import_share_all_named_stores(
    repo: Path, monkeypatch: pytest.MonkeyPatch, where: str, tracking: str, store: str | None
) -> None:
    personal = repo / "personal/tasks"
    team = repo.with_name(f"{repo.name}-team") / "tasks"
    personal.mkdir(parents=True)
    (team / "archive/2026").mkdir(parents=True)
    _task(team / where, tracking, "done")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={personal}{os.pathsep}team={team}")

    result = CliRunner().invoke(cli, ["status", "--github", "--repo", "o/r"])
    assert result.exit_code == 0, result.output
    assert "1 untracked" not in result.output
    args = ["import", "--source", "github", "--repo", "o/r", "--json"]
    if store:
        args.extend(["--store", store])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["count"] == 0
    assert list(personal.rglob("*.md")) == []
    assert list(team.rglob("*.md")) == [team / where]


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
        ("low-critical", "high"),
        ("low medium", "medium"),
        ("low-hanging-fruit", "low"),
        ("HighPriority", None),
    ],
)
def test_priority_comes_from_whole_words(label: str, priority: str | None) -> None:
    assert map_priority_from_labels(["bug", label]) == priority
