"""Regression tests for load_tasks error surfacing.

A task file with broken YAML frontmatter (e.g. an unquoted ``next_action: foo
\\`:1\\` bar`` that PyYAML mis-parses as a mapping) was previously dropped
silently — the file disappeared from the loaded list, the loader logged to
stderr, and ``gptodo check`` reported "All N tasks verified" with the wrong
N. The ``errors_out`` parameter lets callers detect this case.
"""

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import load_tasks


VALID_TASK = """\
---
state: backlog
created: 2026-04-27T00:00:00+00:00
---
# Valid Task
"""

# Real reproducer from session 21b1 (2026-04-27): an unquoted next_action that
# embeds a backtick-colon-digit-backtick (`\`:1\``) makes PyYAML attempt a
# mapping parse inside the continuation and the entire frontmatter block fails.
BROKEN_TASK = """\
---
state: backlog
created: 2026-04-27T00:00:00+00:00
next_action: Run user-testing loop on `v0.31.1.dev202604277` (or later) on
  display `:1` — verify settings polish from #2247/#2248 in packaged build,
  then complete one real in-app message/tool roundtrip
---
# Broken Task
"""


def commit_task_fixtures(repo_root: Path, author: str = "Poison Author") -> None:
    """Commit task fixtures so warning attribution exercises real git history."""
    subprocess.run(["git", "init", "--quiet"], cwd=repo_root, check=True)
    subprocess.run(["git", "add", "tasks"], cwd=repo_root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            f"user.name={author}",
            "-c",
            "user.email=poison@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--no-verify",
            "--quiet",
            "-m",
            "test fixtures",
        ],
        cwd=repo_root,
        check=True,
    )


def test_load_tasks_appends_to_errors_out_when_yaml_invalid(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "valid.md").write_text(VALID_TASK)
    (tasks_dir / "broken.md").write_text(BROKEN_TASK)

    errors: list[tuple[Path, str]] = []
    tasks = load_tasks(tasks_dir, errors_out=errors)

    assert len(tasks) == 1, "broken file should not appear in the loaded list"
    assert tasks[0].name == "valid"
    assert len(errors) == 1, f"broken file should be reported in errors_out, got: {errors}"
    file, msg = errors[0]
    assert file.name == "broken.md"
    assert msg, "error message must not be empty"


def test_load_tasks_default_behavior_unchanged(tmp_path: Path) -> None:
    """Without errors_out, behavior matches the legacy contract: silent drop."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "valid.md").write_text(VALID_TASK)
    (tasks_dir / "broken.md").write_text(BROKEN_TASK)

    tasks = load_tasks(tasks_dir)

    assert len(tasks) == 1
    assert tasks[0].name == "valid"


def test_check_command_surfaces_unloadable_files(tmp_path: Path, monkeypatch) -> None:
    """`gptodo check` must fail loud — not report success — when a task file
    is unloadable. Previously the success line read 'All N tasks verified'
    with N silently low."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "valid.md").write_text(VALID_TASK)
    (tasks_dir / "broken.md").write_text(BROKEN_TASK)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check"])

    assert result.exit_code == 1, (
        f"check must exit non-zero when a file is unloadable, "
        f"got {result.exit_code}\noutput: {result.output}"
    )
    assert "Unloadable Task Files" in result.output
    assert "broken.md" in result.output
    # Must NOT claim success
    assert "tasks verified successfully" not in result.output


def test_check_targeted_file_surfaces_unloadable(tmp_path: Path, monkeypatch) -> None:
    """`gptodo check tasks/broken.md` must also fail loud — the early-return
    path in the task_files branch must not suppress load_errors (P1 gap)."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "valid.md").write_text(VALID_TASK)
    (tasks_dir / "broken.md").write_text(BROKEN_TASK)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/broken.md"])

    assert result.exit_code == 1, (
        f"check tasks/broken.md must exit non-zero when the file is unloadable, "
        f"got {result.exit_code}\noutput: {result.output}"
    )
    assert "Unloadable Task Files" in result.output
    assert "broken.md" in result.output


def test_check_targeted_file_warns_on_out_of_scope_unloadable(tmp_path: Path, monkeypatch) -> None:
    """A broken sibling must not poison a scoped check of a valid task."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "valid.md").write_text(VALID_TASK)
    (tasks_dir / "broken.md").write_text(BROKEN_TASK)
    commit_task_fixtures(tmp_path)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/valid.md"])

    assert result.exit_code == 0, result.output
    assert "Out-of-scope unloadable task files" in result.output
    assert "tasks/broken.md" in result.output
    assert "last committed author: Poison Author" in result.output
    assert "All 1 tasks verified successfully" in result.output


def test_out_of_scope_unloadable_dependency_does_not_poison_target(
    tmp_path: Path, monkeypatch
) -> None:
    """A known broken dependency exists even though its metadata cannot load."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    dependent = VALID_TASK.replace("---\n# Valid Task", "requires: [broken]\n---\n# Valid Task")
    (tasks_dir / "valid.md").write_text(dependent)
    (tasks_dir / "broken.md").write_text(BROKEN_TASK)
    commit_task_fixtures(tmp_path)

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "tasks/valid.md"])

    assert result.exit_code == 0, result.output
    assert "Out-of-scope unloadable task files" in result.output
    assert "Dependency 'broken' not found" not in result.output


def test_load_tasks_skips_directory_readme(tmp_path: Path) -> None:
    """gptme/gptme-contrib#3769: tasks/README.md is not a task, at any depth."""
    (tmp_path / "README.md").write_text("# notes\n")
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "README.md").write_text("# archive notes\n")
    (tmp_path / "real.md").write_text("---\nstate: todo\ncreated: 2026-12-01\n---\n# real\n")

    for recursive in (False, True):
        errors: list[tuple[Path, str]] = []
        tasks = load_tasks(tmp_path, recursive, errors_out=errors)
        assert [t.path.name for t in tasks] == ["real.md"]
        assert errors == []


def test_ready_and_lint_ignore_directory_readme(tmp_path: Path, monkeypatch) -> None:
    """gptme/gptme-contrib#3769: `ready` must not hand out tasks/README.md and
    `lint` must not report it as a schema error."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "README.md").write_text("# notes\n")
    (tasks_dir / "valid.md").write_text(VALID_TASK)

    monkeypatch.chdir(tmp_path)
    ready = CliRunner().invoke(cli, ["ready"])
    lint = CliRunner().invoke(cli, ["lint"])

    assert ready.exit_code == 0, ready.output
    assert "README" not in ready.output
    assert "README" not in lint.output


def test_lint_skips_directory_readme_passed_as_explicit_path(tmp_path: Path, monkeypatch) -> None:
    """gptme/gptme-contrib#3807 review: pre-commit hands `lint` the staged path
    `tasks/README.md`; it must agree with the no-argument sweep, not exit 1."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "README.md").write_text("# notes\n")
    (tasks_dir / "archive").mkdir()
    (tasks_dir / "archive" / "README.md").write_text("# archive notes\n")
    (tasks_dir / "valid.md").write_text(VALID_TASK)
    monkeypatch.chdir(tmp_path)

    for argv in (
        ["lint", "tasks/README.md"],
        ["lint", "./tasks/README.md"],
        ["lint", str(tasks_dir / "README.md")],
        ["lint", "tasks/README.md", "tasks/valid.md"],
        ["lint", "tasks/archive/README.md"],
    ):
        result = CliRunner().invoke(cli, argv)
        assert result.exit_code == 0, (argv, result.output)
        assert "README" not in result.output, (argv, result.output)


def test_lint_skips_readme_with_relative_tasks_dir_env(tmp_path: Path, monkeypatch) -> None:
    """gptme/gptme-contrib#3807 review: the README filter compares paths
    lexically, so it relies on the tasks dir being absolute even when
    GPTODO_TASKS_DIR is relative and the argument is absolute."""
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    (tasks_dir / "README.md").write_text("# notes\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_TASKS_DIR", "tasks")

    for argv in (["lint", str(tasks_dir / "README.md")], ["lint", "tasks/README.md"]):
        result = CliRunner().invoke(cli, argv)
        assert result.exit_code == 0, (argv, result.output)
        assert "README" not in result.output, (argv, result.output)


def test_lint_skips_readme_of_another_repo(tmp_path: Path, monkeypatch) -> None:
    """gptme/gptme-contrib#3807 review: lint accepts paths into another repo's
    tasks tree, and load_tasks(single_file=) skips README.md there too."""
    here = tmp_path / "here"
    (here / "tasks").mkdir(parents=True)
    (here / ".git").mkdir()
    other_tasks = tmp_path / "other" / "tasks"
    other_tasks.mkdir(parents=True)
    (other_tasks / "README.md").write_text("# notes\n")
    monkeypatch.chdir(here)

    for argv in (["lint", "../other/tasks/README.md"], ["lint", str(other_tasks / "README.md")]):
        result = CliRunner().invoke(cli, argv)
        assert result.exit_code == 0, (argv, result.output)
        assert "README" not in result.output, (argv, result.output)


def test_archived_dependency_does_not_resolve_to_archive_readme(tmp_path: Path) -> None:
    """gptme/gptme-contrib#3807 review: `requires: [README]` must not resolve to
    tasks/archive/README.md through the lazy archive lookup `ready`/`check` use."""
    from gptodo.utils import _LazyArchiveTasks  # noqa: PLC0415

    archive = tmp_path / "tasks" / "archive"
    archive.mkdir(parents=True)
    (archive / "README.md").write_text("# archive notes\n")
    (archive / "done.md").write_text(VALID_TASK)

    for preserve in (True, False):
        lazy = _LazyArchiveTasks({}, archive, preserve_load_order=preserve)
        assert not lazy.has_archived("README"), preserve
        assert lazy.get("README") is None, preserve
        assert lazy.get("done") is not None, preserve


def test_load_tasks_single_file_readme_is_not_a_task(tmp_path: Path) -> None:
    """gptme/gptme-contrib#3807 review: `gptodo check tasks/README.md` loads the
    path via single_file=, which must agree with the directory sweep."""
    (tmp_path / "README.md").write_text("# notes\n")
    (tmp_path / "real.md").write_text("---\nstate: todo\ncreated: 2026-12-01\n---\n# real\n")

    errors: list[tuple[Path, str]] = []
    assert load_tasks(tmp_path, single_file=tmp_path / "README.md", errors_out=errors) == []
    assert errors == []
    assert [t.name for t in load_tasks(tmp_path, single_file=tmp_path / "real.md")] == ["real"]


@pytest.mark.parametrize("name", ["readme.md", "Readme.md", "README.MD"])
@pytest.mark.parametrize("text", ["# notes\n", "---\ntitle: Tasks\n---\nstate: of things\n"])
def test_readme_is_not_a_task_in_any_casing(
    tmp_path: Path, monkeypatch, name: str, text: str
) -> None:
    """gptme/gptme-contrib#3807 review: only the exact name README.md was skipped."""
    from gptodo.hints import has_task_files  # noqa: PLC0415
    from gptodo.utils import _LazyArchiveTasks  # noqa: PLC0415

    tasks_dir = tmp_path / "tasks"
    archive = tasks_dir / "archive"
    archive.mkdir(parents=True)
    readme = tasks_dir / name
    readme.write_text(text)
    (archive / name).write_text("# archive notes\n")
    assert not has_task_files(tasks_dir)
    assert load_tasks(tasks_dir, recursive=True) == []
    assert load_tasks(tasks_dir, single_file=readme) == []
    assert not _LazyArchiveTasks({}, archive).has_archived(readme.stem)

    (tasks_dir / "valid.md").write_text(VALID_TASK)
    monkeypatch.chdir(tmp_path)
    for argv in (["ready"], ["lint"], ["lint", f"tasks/{name}"]):
        result = CliRunner().invoke(cli, argv)
        assert result.exit_code == 0, (argv, result.output)
        assert "readme" not in result.output.lower(), (argv, result.output)


def test_a_dependency_on_a_readme_does_not_exist(tmp_path: Path) -> None:
    """gptme/gptme-contrib#4127 review: the hint sent people to a lint that skips it."""
    from gptodo.hints import _missing_dependency  # noqa: PLC0415

    (tmp_path / "readme.md").write_text("# notes\n")
    (tmp_path / "broken.md").write_text("no frontmatter\n")
    assert "does not exist" in _missing_dependency("readme", tmp_path)
    assert "could not be read" in _missing_dependency("broken", tmp_path)


def test_a_task_titled_readme_stays_a_task(tmp_path: Path, monkeypatch) -> None:
    """gptme/gptme-contrib#4127 review: `gptodo add README` writes tasks/readme.md."""
    (tmp_path / "tasks").mkdir()
    monkeypatch.chdir(tmp_path)
    added = CliRunner().invoke(cli, ["add", "README", "--state", "todo"])
    assert added.exit_code == 0, added.output
    assert (tmp_path / "tasks" / "readme.md").is_file()

    ready = CliRunner().invoke(cli, ["ready"])
    assert ready.exit_code == 0, ready.output
    assert "No tasks found" not in ready.output, ready.output
    assert "readme" in ready.output.replace(str(tmp_path), ""), ready.output
