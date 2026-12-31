"""Tests for `gptodo check --scoped-only`: lazy live + archived dependency resolution."""

from pathlib import Path

from click.testing import CliRunner

from gptodo import cli as cli_mod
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
    _write_task(tasks_dir / "target.md")
    _write_task(tasks_dir / "unrelated-1.md")
    _write_task(tasks_dir / "unrelated-2.md")
    (tasks_dir / "unrelated-broken.md").write_text("---\nstate: [unclosed\n---\n")

    loaded_paths: list[Path | None] = []
    orig_load_tasks = cli_mod.load_tasks

    def spy_load_tasks(directory: Path, *args, single_file: Path | None = None, **kwargs):
        loaded_paths.append(single_file)
        return orig_load_tasks(directory, *args, single_file=single_file, **kwargs)

    monkeypatch.setattr(cli_mod, "load_tasks", spy_load_tasks)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, ["check", "--scoped-only", "tasks/target.md"])
    assert result.exit_code == 0, result.output
    assert "All 1 tasks verified successfully" in result.output
    assert loaded_paths == [tasks_dir / "target.md"]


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
