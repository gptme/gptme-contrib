"""gptodo refuses or repairs values that it used to store as written, unusable."""

from __future__ import annotations

from pathlib import Path

import frontmatter
import pytest
from click.testing import CliRunner, Result

from gptodo.cli import cli


@pytest.fixture
def tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tasks = tmp_path / "tasks"
    (tasks / "archive" / "2026").mkdir(parents=True)
    for file in ("alpha.md", "beta.md", "archive/2026/old.md"):
        (tasks / file).write_text("---\nstate: todo\ncreated: 2026-12-01\n---\n# T\n")
    monkeypatch.chdir(tmp_path)
    return tasks


def edit(*args: str) -> Result:
    return CliRunner().invoke(cli, ["edit", "alpha", *args])


def depends(tasks: Path) -> object:
    return frontmatter.load(tasks / "alpha.md").metadata.get("depends")


@pytest.mark.parametrize("title", ["", "  ", "\n"])
def test_add_refuses_an_empty_title(tasks: Path, title: str) -> None:
    before = sorted(tasks.iterdir())
    result = CliRunner().invoke(cli, ["add", title], input="")
    assert result.exit_code == 2
    assert "must not be empty" in result.output
    assert sorted(tasks.iterdir()) == before


@pytest.mark.parametrize("given", ["beta", "beta.md", "tasks/beta.md", "./tasks/beta", "ABS"])
def test_a_dependency_given_as_a_file_is_stored_as_its_id(tasks: Path, given: str) -> None:
    given = str(tasks / "beta.md") if given == "ABS" else given
    result = edit("--add", "depends", given)
    assert result.exit_code == 0, result.output
    assert depends(tasks) == ["beta"]
    assert "does not exist" not in result.output


def test_a_path_from_a_subfolder_or_through_a_link(
    tasks: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "link").symlink_to(tmp_path)
    edit("--add", "depends", str(tmp_path / "link" / "tasks" / "beta.md"))
    assert depends(tasks) == ["beta"]
    edit("--remove", "depends", "beta")
    (tmp_path / "gptme.toml").touch()
    (tmp_path / "src").mkdir()
    monkeypatch.chdir(tmp_path / "src")
    result = edit("--add", "depends", "../tasks/beta.md")
    assert depends(tasks) == ["beta"], result.output


def test_one_task_with_the_old_spelling_does_not_spread_it(tasks: Path) -> None:
    (tasks / "gamma.md").write_text(
        "---\nstate: todo\ncreated: 2026-12-01\ndepends: [tasks/beta.md]\n---\n# T\n"
    )
    result = edit("gamma", "--add", "depends", "tasks/beta.md")
    assert result.exit_code == 0, result.output
    assert depends(tasks) == ["beta"]


@pytest.mark.parametrize(
    "given", ["old.md", "tasks/archive/2026/old.md", "archive/2026/old.md", "ABS"]
)
def test_a_dependency_on_an_archived_task_file(tasks: Path, given: str) -> None:
    given = str(tasks / "archive/2026/old.md") if given == "ABS" else given
    edit("--add", "depends", given)
    assert depends(tasks) == ["old"]


@pytest.mark.parametrize(
    "given", ["nope.md", "https://example.com/tasks/beta.md", "../other/tasks/beta.md", "s:beta"]
)
def test_other_dependencies_are_stored_as_given(tasks: Path, given: str) -> None:
    edit("--add", "depends", given)
    assert depends(tasks) == [given]


@pytest.mark.parametrize("given", ["beta", "tasks/beta.md"])
@pytest.mark.parametrize("stored", ["beta", "beta.md", "tasks/beta.md"])
@pytest.mark.parametrize("gone", [False, True])
def test_remove_drops_every_spelling(tasks: Path, stored: str, given: str, gone: bool) -> None:
    if gone:
        (tasks / "beta.md").unlink()
    (tasks / "alpha.md").write_text(
        f"---\nstate: todo\ncreated: 2026-12-01\ndepends: [{stored}]\n---\n# T\n"
    )
    result = edit("--remove", "depends", given)
    assert result.exit_code == 0, result.output
    assert not depends(tasks)


@pytest.mark.parametrize("field", ["tags", "depends", "related"])
def test_an_empty_list_item_is_refused_but_can_be_removed(tasks: Path, field: str) -> None:
    before = (tasks / "alpha.md").read_text()
    result = edit("--add", field, " ")
    assert result.exit_code == 1
    assert "empty value" in result.output
    assert (tasks / "alpha.md").read_text() == before

    (tasks / "alpha.md").write_text(before.replace("state:", f"{field}: ['', x]\nstate:"))
    assert edit("--remove", field, "").exit_code == 0
    assert frontmatter.load(tasks / "alpha.md").metadata[field] == ["x"]
