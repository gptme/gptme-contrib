"""What somebody meets who only has the README: empty, blocked and broken workspaces."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from gptodo import __version__
from gptodo.cli import cli
from gptodo.hints import dependency_blockers
from gptodo.utils import build_dependency_universe, is_task_ready, load_tasks


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "tasks").mkdir()
    monkeypatch.chdir(tmp_path)
    for name in ("GPTODO_TASKS_DIR", "GPTODO_TASKS_PATH", "TASKS_REPO_ROOT"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def write(root: Path, name: str, state: str = "todo", extra: str = "") -> Path:
    path = root / "tasks" / f"{name}.md"
    path.write_text(f"---\nstate: {state}\ncreated: 2026-01-01\n{extra}---\n# {name}\n")
    return path


def run(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args), env={"COLUMNS": "200"})


def git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    no_hooks = ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(root), *identity, *no_hooks, *args], check=True)


def test_version() -> None:
    result = run("--version")
    assert result.exit_code == 0
    assert __version__ in result.output


@pytest.mark.parametrize("command", ["status", "ready", "next", "lint"])
@pytest.mark.parametrize("readme", [False, True])
def test_empty_workspace_says_how_to_start(workspace: Path, command: str, readme: bool) -> None:
    if readme:
        (workspace / "tasks" / "README.md").write_text("# About these tasks\n")
    result = run(command)
    assert result.exit_code == 0
    assert str(workspace / "tasks") in result.output
    assert "gptodo add" in result.output


@pytest.mark.parametrize("command", ["ready", "next"])
def test_a_renamed_dependency_is_named(workspace: Path, command: str) -> None:
    write(workspace, "newsletter", extra="requires: [landing-page]\n")
    output = run(command).output
    assert "newsletter: landing-page does not exist" in output


def test_finished_but_uncommitted_dependency_is_explained(workspace: Path) -> None:
    write(workspace, "one")
    write(workspace, "two", extra="requires: [one]\n")
    git(workspace, "init", "-q")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "tasks")
    assert run("edit", "one", "--set", "state", "done").exit_code == 0

    assert "two: one is done, but that change is not committed" in run("ready").output
    explained = run("explain", "two").output
    assert "not committed to git yet" in explained
    assert "NOT READY" in explained

    git(workspace, "commit", "-qam", "one is done")
    assert "two" in run("next").output
    assert "VERDICT: READY" in run("explain", "two").output


def test_blockers_agree_with_is_task_ready(workspace: Path) -> None:
    url = "https://github.com/o/r/issues/1"
    write(workspace, "open")
    write(workspace, "closed", state="done")
    write(workspace, "free")
    write(workspace, "needs-open", extra="requires: [open]\n")
    write(workspace, "needs-closed", extra="requires: [closed]\n")
    write(workspace, "needs-missing", extra="depends: [nowhere]\n")
    write(workspace, "needs-itself", extra="depends: [needs-itself]\n")
    write(workspace, "needs-url", extra=f"requires: ['{url}']\n")
    tasks_dir = workspace / "tasks"
    tasks = {t.name: t for t in load_tasks(tasks_dir)}
    universe = build_dependency_universe(tasks, tasks_dir)
    for cache in (None, {url: {"state": "OPEN"}}, {url: {"state": "CLOSED"}}):
        for task in tasks.values():
            ready = is_task_ready(task, universe, cache)
            assert ready == (not dependency_blockers(task, universe, cache)), task.name


@pytest.mark.parametrize(
    ("added", "warning"),
    [
        ("nowhere", "a stays blocked: nowhere does not exist"),
        ("a", "a now depends on itself"),
        ("c", "a -> c -> b -> a"),
        ("free", None),
        ("finished", None),
        ("behind-finished", None),
        ("team:elsewhere", None),
        ("https://github.com/o/r/issues/1", None),
    ],
)
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_adding_a_dependency_that_cannot_resolve_warns(
    workspace: Path, added: str, warning: str | None, flags: list[str]
) -> None:
    write(workspace, "a")
    write(workspace, "b", extra="requires: [a]\n")
    write(workspace, "c", extra="requires: [b]\n")
    write(workspace, "free")
    write(workspace, "finished", state="done", extra="requires: [a]\n")
    write(workspace, "behind-finished", extra="requires: [finished]\n")
    result = run("edit", "a", "--add", "requires", added, *flags)
    assert result.exit_code == 0
    if flags:
        json.loads(result.stdout)
    if warning is None:
        assert "Warning" not in result.stderr
    else:
        assert warning in result.stderr


def test_no_warning_for_depends_that_requires_overrides(workspace: Path) -> None:
    write(workspace, "free")
    write(workspace, "a", extra="requires: [free]\n")
    assert "Warning" not in run("edit", "a", "--add", "depends", "nowhere").stderr


@pytest.mark.parametrize("folder", ["tasks", "tasks/archive/2026"])
def test_an_unreadable_dependency_is_not_called_missing(workspace: Path, folder: str) -> None:
    write(workspace, "a")
    broken = write(workspace, "broken", extra="tags:\n\t- x\n")
    (workspace / folder).mkdir(parents=True, exist_ok=True)
    broken.rename(workspace / folder / "broken.md")
    result = run("edit", "a", "--add", "requires", "broken")
    assert "a stays blocked: broken could not be read" in result.stderr
    assert "a: broken could not be read" in run("ready").output


@pytest.mark.parametrize("command", ["ready", "next"])
def test_empty_stores_are_named_instead_of_the_default_directory(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    write(workspace, "tabbed", extra="tags:\n\t- x\n")  # not in any store
    for name in ("mine", "team"):
        (workspace / name / "tasks").mkdir(parents=True)
    stores = [workspace / name / "tasks" for name in ("mine", "team")]
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"mine={stores[0]}:team={stores[1]}")
    output = run(command).output
    assert all(str(store) in output for store in stores)
    assert "could not be read" not in output
    assert "gptodo add" in output


def test_check_names_the_circle(workspace: Path) -> None:
    write(workspace, "a", extra="requires: [b]\n")
    write(workspace, "b", extra="requires: [a]\n")
    assert "task a: a -> b -> a" in run("check").output


def test_lint_reports_the_line_of_a_file_that_is_not_utf8(workspace: Path) -> None:
    path = write(workspace, "cafe")
    path.write_bytes(path.read_bytes().replace(b"# cafe", b"# caf\xe9"))
    result = run("lint")
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Not UTF-8 text (byte 0xe9 in line 5)" in result.output


@pytest.mark.parametrize("args", [["show"], ["edit", "--set", "priority", "high"]])
def test_unreadable_file_is_not_called_missing(workspace: Path, args: list[str]) -> None:
    write(workspace, "good")
    write(workspace, "tabbed", extra="tags:\n\t- x\n")
    result = run(args[0], "tabbed", *args[1:])
    assert result.exit_code == 1
    assert "exists but could not be read" in result.output


def test_unreadable_file_with_brackets_in_its_name(workspace: Path) -> None:
    write(workspace, "fix-[x]-x", extra="tags:\n\t- x\n")
    write(workspace, "a[red]b", extra="tags:\n\t- x\n")
    for name in ("fix-[x]-x", "a[red]b"):
        assert f"Task {name} not found" in run("show", name).output


def test_the_readme_is_not_called_unreadable(workspace: Path) -> None:
    (workspace / "tasks" / "README.md").write_text("# About these tasks\n")
    result = run("show", "README")
    assert result.exit_code == 1
    assert "could not be read" not in result.output


@pytest.mark.parametrize("command", [[], ["import"]])
def test_help_has_no_control_characters(command: list[str]) -> None:
    assert "\b" not in run(*command, "--help").output


def test_a_title_in_place_of_the_id_gets_a_suggestion(workspace: Path) -> None:
    write(workspace, "buy-a-domain")
    result = run("show", "Buy a domain")
    assert result.exit_code == 1
    assert "did you mean buy-a-domain?" in result.output


def test_show_says_what_a_task_waits_for(workspace: Path) -> None:
    write(workspace, "logo", state="waiting", extra="waiting_for: Anna's reply\nwait: 2099-01-15\n")
    output = run("show", "logo").output
    assert "Anna's reply" in output
    assert "2099-01-15" in output


def test_import_without_gh_fails_and_says_why(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(workspace))
    args = ["import", "--source", "github", "--repo", "o/r"]
    result = run(*args)
    assert result.exit_code == 1
    assert "gh) is not installed" in result.output
    as_json = run(*args, "--json")
    assert as_json.exit_code == 1
    assert "not installed" in json.loads(as_json.stdout)["error"]


@pytest.mark.parametrize(
    "title",
    [
        "Investigate why the nightly backup job fails on the staging cluster",
        "Fix the import/export page",
    ],
)
def test_title_instead_of_id_names_the_id_that_add_gave(workspace: Path, title: str) -> None:
    added = CliRunner().invoke(cli, ["add", title], input="")
    assert added.exit_code == 0, added.output
    (file,) = (workspace / "tasks").glob("*.md")
    result = run("show", title)
    assert result.exit_code != 0
    assert f"did you mean {file.stem}?" in result.output
