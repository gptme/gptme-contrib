"""Regression test: `gptodo check` must not report a false "not found"
dependency for tasks archived under tasks/archive/. The default
`load_tasks(tasks_dir)` call uses a non-recursive glob, so it never sees
`tasks/archive/<id>.md`; any live task depending on an archived-but-done task
previously failed validation. See
tasks/gptodo-check-archived-dependency-false-positive.md for the incident.
"""

from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import _task_path_order


DEPENDENT_TASK = """\
---
state: backlog
created: 2026-09-18T00:00:00+00:00
depends: [archived-dep]
---
# Dependent Task
"""

ARCHIVED_DEP_TASK = """\
---
state: done
created: 2026-09-01T00:00:00+00:00
---
# Archived Dependency
"""


def _write_fixtures(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    archive_dir = tasks_dir / "archive"
    archive_dir.mkdir()

    (tasks_dir / "foo.md").write_text(DEPENDENT_TASK)
    (archive_dir / "archived-dep.md").write_text(ARCHIVED_DEP_TASK)


def test_check_scoped_finds_archived_dependency(tmp_path: Path, monkeypatch) -> None:
    """A live task depending on an archived-but-done task must pass a scoped
    check — the path pre-commit's validate-tasks hook exercises."""
    _write_fixtures(tmp_path)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/foo.md"])

    assert result.exit_code == 0, result.output
    assert "not found" not in result.output
    assert "All 1 tasks verified successfully" in result.output


def test_check_full_run_finds_archived_dependency(tmp_path: Path, monkeypatch) -> None:
    """Same fix, exercised via the full (no-args) check path."""
    _write_fixtures(tmp_path)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check"])

    assert result.exit_code == 0, result.output
    assert "Dependency Issues" not in result.output


def test_check_full_run_does_not_validate_archived_tasks(tmp_path: Path, monkeypatch) -> None:
    """Archived tasks are resolved for dependency lookups, but not pulled
    into the full "check all" validation count — only tasks/*.md are."""
    _write_fixtures(tmp_path)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check"])

    assert result.exit_code == 0, result.output
    assert "All 1 tasks verified successfully" in result.output


def test_check_unparseable_archived_dependency_still_exists(tmp_path: Path, monkeypatch) -> None:
    """An archived file that fails to parse still exists on disk, so a live
    task requiring it must not get a false "not found" dependency error."""
    _write_fixtures(tmp_path)
    (tmp_path / "tasks/archive/archived-dep.md").write_text("---\nstate: [unclosed\n---\n")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/foo.md"])

    assert "not found" not in result.output, result.output
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("first_malformed", [False, True])
@pytest.mark.parametrize("sibling_dirs", [False, True])
def test_check_duplicate_archive_stem_uses_first_parseable(
    tmp_path: Path, monkeypatch, scoped: bool, first_malformed: bool, sibling_dirs: bool
) -> None:
    """Cycle checks take the first archived match, in path order, that parses.

    Path order: a directory's own files first, then its subdirectories by name.
    """
    _write_fixtures(tmp_path)
    archive_dir = tmp_path / "tasks/archive"
    nested = archive_dir / "subdir"
    nested.mkdir()
    cyclic = ARCHIVED_DEP_TASK.replace("state: done", "state: done\nrequires: [foo]")
    first = archive_dir / "archived-dep.md"
    second = nested / "archived-dep.md"
    if sibling_dirs:
        # "2025" sorts before "subdir"; both are subdirectories.
        first = archive_dir / "2025" / "archived-dep.md"
        first.parent.mkdir()
        (archive_dir / "archived-dep.md").unlink()  # the fixture's top-level copy
    first.write_text("---\nstate: [unclosed\n---\n" if first_malformed else cyclic)
    second.write_text(cyclic if first_malformed else ARCHIVED_DEP_TASK)
    assert _task_path_order(first) < _task_path_order(second)

    monkeypatch.chdir(tmp_path)
    args = ["check", "tasks/foo.md"] if scoped else ["check"]
    result = CliRunner().invoke(cli, args)

    assert result.exit_code != 0, result.output
    assert "Circular dependency detected involving task foo" in result.output
