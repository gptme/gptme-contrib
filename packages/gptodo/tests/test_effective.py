"""Tests for `gptodo effective`: which task it shows, and how it names the file."""

from pathlib import Path

import pytest
from click.testing import CliRunner, Result
from rich.console import Console

from gptodo.cli import cli


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace in a folder called ``shop``; ``add-login`` sorts before ``login``."""
    root = tmp_path / "shop"
    tasks = root / "tasks"
    tasks.mkdir(parents=True)
    for name, state in (("add-login", "done"), ("login", "todo")):
        (tasks / f"{name}.md").write_text(
            f"---\nstate: {state}\ncreated: 2026-01-01T00:00:00+00:00\n---\n\n# {name}\n"
        )
    monkeypatch.chdir(root)
    return root


def _effective(task_id: str) -> Result:
    return CliRunner().invoke(cli, ["effective", task_id])


@pytest.mark.parametrize("task_id", ["login", "login.md", "tasks/login.md"])
def test_shows_the_named_task_not_one_that_contains_its_name(workspace: Path, task_id: str) -> None:
    result = _effective(task_id)

    assert result.exit_code == 0, result.output
    assert "Task: login\n" in result.output
    assert "Effective State: todo" in result.output


@pytest.mark.parametrize("task_id", ["shop", "log", "nope"])
def test_an_unknown_name_is_an_error(workspace: Path, task_id: str) -> None:
    """``shop`` is only part of the folder's path, ``log`` only part of a name."""
    result = _effective(task_id)

    assert result.exit_code == 1
    assert f"Task not found: {task_id}" in result.output
    assert "Effective State" not in result.output


def test_an_empty_workspace_is_an_error(workspace: Path) -> None:
    for path in (workspace / "tasks").iterdir():
        path.unlink()

    assert _effective("login").exit_code == 1


def test_a_long_file_path_stays_on_one_line(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gptodo.cli.console", Console(width=40))

    result = _effective("login")

    assert f"File: {workspace / 'tasks' / 'login.md'}\n" in result.output
