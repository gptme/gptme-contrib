"""``gptodo add --next-action`` records the first step at creation."""

from __future__ import annotations

from pathlib import Path

import frontmatter
import pytest
from click.testing import CliRunner

from gptodo.cli import cli


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "tasks").mkdir()
    (tmp_path / "gptme.toml").write_text('[agent]\nname = "Bob"\n')
    monkeypatch.chdir(tmp_path)
    for name in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT", "GPTODO_TASKS_PATH", "GPTODO_AGENT_NAME"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _add(*args: str):
    return CliRunner().invoke(cli, ["add", *args, "Some task"], input="")


@pytest.mark.parametrize(
    "value",
    ["Run the tests", 'Fix: read "a: b" #1 first', "Ask Zoë 🚀", "first line\nsecond line"],
)
def test_next_action_loads_back_unchanged(workspace: Path, value: str) -> None:
    result = _add("--state", "todo", "--next-action", f"  {value} ")
    assert result.exit_code == 0, result.output
    task = frontmatter.load(workspace / "tasks" / "some-task.md")
    assert task["next_action"] == value


def test_next_action_works_on_a_waiting_task(workspace: Path) -> None:
    result = _add("--state", "waiting", "--waiting-for", "v2", "--next-action", "Test v2")
    assert result.exit_code == 0, result.output
    task = frontmatter.load(workspace / "tasks" / "some-task.md")
    assert (task["next_action"], task["waiting_for"]) == ("Test v2", "v2")


def test_without_the_flag_no_field_is_written(workspace: Path) -> None:
    assert _add().exit_code == 0
    assert "next_action" not in frontmatter.load(workspace / "tasks" / "some-task.md").metadata


@pytest.mark.parametrize(
    "args",
    [
        ("--next-action", "  "),
        ("--state", "done", "--next-action", "x"),
        ("--state", "cancelled", "--next-action", "x"),
    ],
)
def test_refused_before_a_file_is_written(workspace: Path, args: tuple[str, ...]) -> None:
    result = _add(*args)
    assert result.exit_code == 2
    assert "--next-action" in result.output
    assert not list((workspace / "tasks").iterdir())
