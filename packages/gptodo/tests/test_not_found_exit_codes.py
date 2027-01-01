"""A command that cannot find what it was asked for must fail, not exit with 0."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from gptodo.cli import cli


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for day, name in enumerate(("zebra", "apple"), start=1):  # listed by date, not by name
        (tasks / f"{name}.md").write_text(
            f"---\nstate: todo\ncreated: 2026-01-0{day}T00:00:00+00:00\n---\n\n# {name}\n"
        )
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


COMMANDS = [
    ("dep", "tree", "{}"),
    ("dep", "tree", "{}", "--format", "mermaid"),
    ("checker", "{}"),
    ("subtask", "{}", "-n", "child"),
]


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_an_unknown_task_exits_with_1(workspace: Path, command: tuple[str, ...]) -> None:
    result = run(*(arg.format("nope") for arg in command))

    assert result.exit_code == 1, result.output
    assert "Task not found: nope" in result.output
    assert not (workspace / "tasks" / "child.md").exists()


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
@pytest.mark.parametrize("task_id", ["zebra", "zebra.md", "tasks/zebra.md"])
def test_an_existing_task_exits_with_0(command: tuple[str, ...], task_id: str) -> None:
    result = run(*(arg.format(task_id) for arg in command))

    assert result.exit_code == 0, result.output


def test_checker_json_is_printed_before_it_fails() -> None:
    result = run("checker", "nope", "--json")

    assert result.exit_code == 1
    assert json.loads(result.output)["status"] == "failed"


def test_tags_with_an_unknown_state_exits_with_1() -> None:
    result = run("tags", "--state", "nope")

    assert result.exit_code == 1
    assert "Invalid state: nope" in result.output


@pytest.mark.parametrize("command", [*COMMANDS, ("edit", "{}", "--set", "priority", "high")])
def test_a_list_number_is_answered_with_the_name(command: tuple[str, ...]) -> None:
    result = run(*(arg.format("1") for arg in command))

    assert result.exit_code == 1, result.output
    assert "number 1 in gptodo list is zebra" in " ".join(result.output.split())


def test_a_number_beyond_the_list_is_just_not_found() -> None:
    result = run("edit", "3", "--set", "priority", "high")

    assert result.exit_code == 1
    assert "Task not found: 3" in result.output
    assert "gptodo list" not in result.output


def test_no_name_is_guessed_from_a_number_with_several_stores(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``list`` numbers every store together, so row 1 of one store may be another task."""
    other = workspace / "other" / "tasks"
    other.mkdir(parents=True)
    (other / "first.md").write_text(
        "---\nstate: todo\ncreated: 2025-01-01T00:00:00+00:00\n---\n\n# first\n"
    )
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"here={workspace / 'tasks'}:other={other}")

    result = run("dep", "tree", "1")

    assert result.exit_code == 1, result.output
    assert "Task not found: 1" in result.output
    assert "zebra" not in result.output


@pytest.mark.parametrize(("state", "exit_code"), [("done", 1), ("active", 0)])
def test_checker_fails_only_on_a_failed_check(workspace: Path, state: str, exit_code: int) -> None:
    (workspace / "tasks" / "open.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-01-03T00:00:00+00:00\n---\n\n# open\n\n- [ ] step\n"
    )

    result = run("checker", "open")

    assert result.exit_code == exit_code, result.output
