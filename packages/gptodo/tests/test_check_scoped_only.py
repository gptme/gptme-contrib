"""Tests for `gptodo check --scoped-only`: lazy live + archived dependency resolution."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo import cli as cli_mod
from gptodo import utils as utils_mod
from gptodo.cli import cli


TASK_TEMPLATE = """\
---
state: todo
created: 2026-12-31T00:00:00+00:00
{extra}---
# Task
"""


def _write_task(path: Path, extra: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TASK_TEMPLATE.format(extra=extra))


def test_scoped_only_skips_unrelated_siblings(tmp_path: Path, monkeypatch) -> None:
    """`--scoped-only` loads only the targeted file (and its deps), not all tasks/*.md."""
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "target.md", extra="requires: [live-dep, archived-dep]\n")
    _write_task(tasks_dir / "live-dep.md")
    _write_task(tasks_dir / "archive" / "archived-dep.md")
    _write_task(tasks_dir / "unrelated-1.md")
    _write_task(tasks_dir / "unrelated-2.md")
    (tasks_dir / "unrelated-broken.md").write_text("---\nstate: [unclosed\n---\n")

    loaded_paths: list[Path | None] = []
    orig_load_tasks = cli_mod.load_tasks

    def spy_load_tasks(directory: Path, *args, single_file: Path | None = None, **kwargs):
        loaded_paths.append(single_file)
        return orig_load_tasks(directory, *args, single_file=single_file, **kwargs)

    monkeypatch.setattr(cli_mod, "load_tasks", spy_load_tasks)
    monkeypatch.setattr(utils_mod, "load_tasks", spy_load_tasks)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["check", "--scoped-only", "tasks/target.md"])
    assert result.exit_code == 0, result.output
    assert "All 1 tasks verified successfully" in result.output
    assert loaded_paths == [
        tasks_dir / "target.md",
        tasks_dir / "live-dep.md",
        tasks_dir / "archive" / "archived-dep.md",
    ]


def test_scoped_only_resolves_live_and_archived_deps(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "target.md", extra="requires: [live-dep, archived-dep]\n")
    _write_task(tasks_dir / "live-dep.md")
    _write_task(tasks_dir / "archive" / "archived-dep.md")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "--scoped-only", "tasks/target.md"])
    assert result.exit_code == 0, result.output
    assert "not found" not in result.output


def test_scoped_only_detects_missing_dependency(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "target.md", extra="requires: [does-not-exist]\n")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "--scoped-only", "tasks/target.md"])
    assert result.exit_code == 1, result.output
    assert "Dependency 'does-not-exist' not found" in result.output


def test_scoped_only_detects_live_cycle(tmp_path: Path, monkeypatch) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "a.md", extra="requires: [b]\n")
    _write_task(tasks_dir / "b.md", extra="requires: [a]\n")

    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["check", "--scoped-only", "tasks/a.md"])
    assert result.exit_code == 1, result.output
    assert "Circular dependency detected involving task a" in result.output


def test_scoped_only_malformed_live_dep_exists_and_malformed_target_fails(
    tmp_path: Path, monkeypatch
) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "target.md", extra="requires: [broken-dep]\n")
    (tasks_dir / "broken-dep.md").write_text("---\nstate: [unclosed\n---\n")

    monkeypatch.chdir(tmp_path)
    ok = CliRunner().invoke(cli, ["check", "--scoped-only", "tasks/target.md"])
    assert ok.exit_code == 0, ok.output

    bad = CliRunner().invoke(cli, ["check", "--scoped-only", "tasks/broken-dep.md"])
    assert bad.exit_code == 1, bad.output
    assert "Unloadable Task Files" in bad.output


@pytest.mark.parametrize("dependency", ["123", "2026-01-01", "null", "true", "1.5", "a" * 300])
@pytest.mark.parametrize("transitive", [False, True])
def test_malformed_dependencies_match_default_report(
    tmp_path: Path, monkeypatch, dependency: str, transitive: bool
) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(
        tasks_dir / "target.md",
        extra=f"requires: [{'live-dep' if transitive else dependency}]\n",
    )
    if transitive:
        _write_task(tasks_dir / "live-dep.md", extra=f"requires: [{dependency}]\n")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    default = runner.invoke(cli, ["check", "tasks/target.md"])
    scoped = runner.invoke(cli, ["check", "--scoped-only", "tasks/target.md"])
    assert default.exit_code == (0 if transitive else 1), default.output
    assert scoped.exit_code == default.exit_code, repr(scoped.exception)
    assert scoped.output == default.output
    if not transitive:
        assert "Dependency Issues:" in scoped.output
        assert "not found" in scoped.output


@pytest.mark.parametrize("location", ["tasks", "tasks/sub", "elsewhere"])
def test_default_check_keeps_top_level_dependency_ids(
    tmp_path: Path, monkeypatch, location: str
) -> None:
    _write_task(tmp_path / "tasks" / "a.md", extra="requires: [b]\n")
    dependency_path = tmp_path / location / "b.md"
    _write_task(dependency_path)
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    default = runner.invoke(cli, ["check", "tasks/a.md", str(dependency_path)])
    scoped = runner.invoke(cli, ["check", "--scoped-only", "tasks/a.md", str(dependency_path)])
    assert default.exit_code == (0 if location == "tasks" else 1), default.output
    if location != "tasks":
        assert "Dependency 'b' not found" in default.output
    assert scoped.exit_code == default.exit_code, scoped.output
    assert scoped.output == default.output


@pytest.mark.parametrize("location", ["tasks/sub", "elsewhere"])
def test_noncanonical_scoped_dependencies_stay_missing(
    tmp_path: Path, monkeypatch, location: str
) -> None:
    _write_task(tmp_path / "tasks" / "a.md", extra="requires: [b]\n")
    dependency_path = tmp_path / location / "b.md"
    _write_task(dependency_path, extra="requires: [a]\n")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    files = ["tasks/a.md", str(dependency_path)]
    default = runner.invoke(cli, ["check", *files])
    scoped = runner.invoke(cli, ["check", "--scoped-only", *files])
    assert default.exit_code == 1, default.output
    assert "Dependency 'b' not found" in default.output
    assert scoped.exit_code == default.exit_code, scoped.output
    assert scoped.output == default.output


@pytest.mark.skipif(len(Path(r"b\c").parts) != 1, reason="Backslash is a path separator")
def test_scoped_only_resolves_posix_backslash_filename(tmp_path: Path, monkeypatch) -> None:
    _write_task(tmp_path / "tasks" / "a.md", extra="requires: [b\\c]\n")
    _write_task(tmp_path / "tasks" / r"b\c.md")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    default = runner.invoke(cli, ["check", "tasks/a.md"])
    scoped = runner.invoke(cli, ["check", "--scoped-only", "tasks/a.md"])
    assert default.exit_code == 0, default.output
    assert scoped.exit_code == default.exit_code, scoped.output
    assert scoped.output == default.output


@pytest.mark.parametrize("archive_first", [False, True])
def test_scoped_archive_cannot_shadow_live_cycle(
    tmp_path: Path, monkeypatch, archive_first: bool
) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "a.md", extra="requires: [b]\n")
    _write_task(tasks_dir / "b.md", extra="requires: [a]\n")
    _write_task(tasks_dir / "archive" / "b.md")
    monkeypatch.chdir(tmp_path)
    files = ["tasks/a.md", "tasks/archive/b.md"]
    if archive_first:
        files.reverse()

    runner = CliRunner()
    default = runner.invoke(cli, ["check", *files])
    scoped = runner.invoke(cli, ["check", "--scoped-only", *files])
    assert default.exit_code == 1, default.output
    assert "Circular dependency detected involving task a" in default.output
    assert scoped.exit_code == default.exit_code, scoped.output
    assert scoped.output == default.output


@pytest.mark.parametrize("dependency", ["Foo", "foo"])
@pytest.mark.parametrize("malformed", [False, True])
def test_scoped_only_matches_exact_stems_on_case_insensitive_filesystem(
    tmp_path: Path, monkeypatch, dependency: str, malformed: bool
) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "target.md", extra=f"requires: [{dependency}]\n")
    actual = tasks_dir / "foo.md"
    _write_task(actual)
    if malformed:
        actual.write_text("---\nstate: [unclosed\n---\n")
    alias = tasks_dir / "Foo.md"

    # Simulate case-insensitive stat/open while directory enumeration retains
    # the stored spelling, as on default APFS/NTFS. Run the real CLI on Linux too.
    original_stat = Path.stat
    original_open = Path.open

    def casefold_stat(path, *args, **kwargs):
        return original_stat(actual if path == alias else path, *args, **kwargs)

    def casefold_open(path, *args, **kwargs):
        return original_open(actual if path == alias else path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", casefold_stat)
    monkeypatch.setattr(Path, "open", casefold_open)
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    default = runner.invoke(cli, ["check", "tasks/target.md"])
    scoped = runner.invoke(cli, ["check", "--scoped-only", "tasks/target.md"])
    assert default.exit_code == (1 if dependency == "Foo" else 0), default.output
    assert scoped.exit_code == default.exit_code, scoped.output
    # Lazy mode intentionally omits warnings about unselected malformed files.
    assert ("Dependency 'Foo' not found" in scoped.output) == (dependency == "Foo")
    if not malformed:
        assert scoped.output == default.output


@pytest.mark.parametrize("suffix", [".txt", ".markdown", ""])
def test_non_markdown_scoped_file_cannot_shadow_live_task(
    tmp_path: Path, monkeypatch, suffix: str
) -> None:
    tasks_dir = tmp_path / "tasks"
    _write_task(tasks_dir / "a.md")
    selected = tasks_dir / f"a{suffix}"
    _write_task(selected, extra="requires: [a]\n")
    monkeypatch.chdir(tmp_path)

    runner = CliRunner()
    default = runner.invoke(cli, ["check", str(selected)])
    scoped = runner.invoke(cli, ["check", "--scoped-only", str(selected)])
    assert default.exit_code == 0, default.output
    assert scoped.exit_code == default.exit_code, scoped.output
    assert scoped.output == default.output
