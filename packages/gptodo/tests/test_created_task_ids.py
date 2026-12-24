"""Commands that create task files must create ids the other commands can use."""

import pytest
import yaml
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.lib import generate_task_filename

TASK = "---\nstate: active\ncreated: 2026-01-01T00:00:00+00:00\n---\n# Parent\n"


@pytest.fixture
def tasks(tmp_path, monkeypatch):
    path = tmp_path / "tasks"
    path.mkdir()
    monkeypatch.chdir(tmp_path)
    return path


def meta(path):
    return yaml.safe_load(path.read_text().split("---\n")[1])


@pytest.mark.parametrize(
    "bad", ["a/b", "../esc", "a\\b", ".hidden", "_x", "", " ", "..", "2", "0123.md"]
)
def test_invalid_subtask_name_writes_nothing(tasks, bad):
    parent = tasks / "parent.md"
    parent.write_text(TASK)

    result = CliRunner().invoke(cli, ["subtask", "parent", "-n", "ok", "-n", bad])

    assert result.exit_code == 2, result.output
    assert "Invalid subtask name" in result.output
    assert parent.read_text() == TASK
    assert [p.name for p in tasks.parent.rglob("*.md")] == ["parent.md"]


@pytest.mark.parametrize("parent", ["2026-12-24", "0123", "yes", "12:30", "null", "a: b", "x #y"])
def test_spawned_from_loads_back_as_the_parent_id(tasks, parent):
    (tasks / f"{parent}.md").write_text(TASK)

    result = CliRunner().invoke(cli, ["subtask", parent, "-n", "child"])

    assert result.exit_code == 0, result.output
    assert meta(tasks / "child.md")["spawned_from"] == parent


def test_fan_in_completes_a_parent_with_a_date_id(tasks):
    parent = tasks / "2026-12-24.md"
    parent.write_text(TASK)
    runner = CliRunner()
    args = ["subtask", "2026-12-24", "-n", "part-a", "--mode", "fan-out-fan-in"]
    assert runner.invoke(cli, args).exit_code == 0

    child = tasks / "part-a.md"
    child.write_text(child.read_text().replace("- [ ]", "- [x]"))
    result = runner.invoke(cli, ["edit", "part-a", "--set", "state", "done"])

    assert result.exit_code == 0, result.output
    assert meta(parent)["state"] == "done"


def test_spawned_tasks_records_the_real_id_of_a_name_containing_dot_md(tasks):
    parent = tasks / "parent.md"
    parent.write_text(TASK)

    result = CliRunner().invoke(cli, ["subtask", "parent", "-n", "v1.md-notes"])

    assert result.exit_code == 0, result.output
    assert (tasks / "v1.md-notes.md").exists()
    assert meta(parent)["spawned_tasks"] == ["v1.md-notes"]


@pytest.mark.parametrize("title", ["日本語のバグ", "!!!", ""])
def test_import_filename_without_ascii_title_is_addressable(title):
    assert generate_task_filename(title, 12, "github") == "task-12.md"
