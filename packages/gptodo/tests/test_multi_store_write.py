"""GPTODO_TASKS_PATH writes: each command acts in the owning store (gptme-contrib#2667)."""

from __future__ import annotations

import os
from pathlib import Path

import frontmatter
import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _task(directory: Path, name: str, state: str = "todo") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.md"
    path.write_text(f"---\nstate: {state}\ncreated: 2026-12-01T10:00:00+00:00\n---\n\n# {name}\n")
    return path


def _state(path: Path) -> str:
    return str(frontmatter.load(path).metadata["state"])


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    # Store dirs are named tasks/: single-store commands read find_repo_root()/"tasks".
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.setenv("GPTODO_AGENT_NAME", "tester")
    monkeypatch.chdir(tmp_path)
    personal, team = tmp_path / "personal" / "tasks", tmp_path / "team" / "tasks"
    _task(personal, "write-report")
    _task(personal, "shared-name")
    _task(team, "shared-name")
    _task(team, "deploy")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={personal}{os.pathsep}team={team}")
    return personal, team


def _run(*args: str):
    return CliRunner().invoke(cli, list(args), catch_exceptions=False)


def test_edit_plain_id_acts_in_the_owning_store(stores):
    personal, team = stores
    result = _run("edit", "deploy", "--set", "priority", "high")
    assert result.exit_code == 0, result.output
    assert frontmatter.load(team / "deploy.md").metadata["priority"] == "high"
    assert not (personal / "deploy.md").exists()
    # The routing is per command: the env var is restored afterwards.
    assert "GPTODO_TASKS_DIR" not in os.environ


def test_store_prefix_addresses_a_colliding_id(stores):
    personal, team = stores
    result = _run("edit", "shared-name", "--set", "state", "active")
    assert result.exit_code == 2
    assert "me:shared-name" in result.output and "team:shared-name" in result.output

    result = _run("edit", "team:shared-name", "--set", "state", "active")
    assert result.exit_code == 0, result.output
    assert _state(team / "shared-name.md") == "active"
    assert _state(personal / "shared-name.md") == "todo"


def test_edit_refuses_ids_from_different_stores(stores):
    result = _run("edit", "write-report", "deploy", "--set", "priority", "low")
    assert result.exit_code == 2
    assert "different stores" in result.output


def test_claim_and_show_route_to_the_owning_store(stores):
    _, team = stores
    result = _run("claim", "team:deploy")
    assert result.exit_code == 0, result.output
    assert _state(team / "deploy.md") == "active"
    result = _run("show", "deploy")
    assert result.exit_code == 0, result.output


def test_add_store_creates_in_named_store_and_prints_store_id(stores):
    personal, team = stores
    result = CliRunner().invoke(cli, ["add", "New thing", "--store", "team"], input="")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "team:new-thing"
    assert (team / "new-thing.md").exists()

    result = CliRunner().invoke(cli, ["add", "Default thing"], input="")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "me:default-thing"
    assert (personal / "default-thing.md").exists()

    result = CliRunner().invoke(cli, ["add", "Nope", "--store", "nope"], input="")
    assert result.exit_code == 2
    assert "unknown store" in result.output


def test_archive_requires_store_with_several_stores(stores):
    result = _run("archive", "--dry-run")
    assert result.exit_code == 2
    assert "--store" in result.output
    assert _run("archive", "--dry-run", "--store", "team").exit_code == 0


def test_store_directory_not_named_tasks_is_refused_for_writes(tmp_path, monkeypatch):
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    _task(tmp_path / "inbox", "item")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"in={tmp_path / 'inbox'}")
    result = _run("edit", "item", "--set", "priority", "low")
    assert result.exit_code == 2
    assert "must be named 'tasks'" in result.output


def test_single_store_add_output_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tmp_path / "tasks"))
    result = CliRunner().invoke(cli, ["add", "Plain task"], input="")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "plain-task"
    result = CliRunner().invoke(cli, ["add", "X", "--store", "a"], input="")
    assert result.exit_code == 2


def test_show_numeric_id_matches_the_merged_list_numbering(stores):
    # ``list`` numbers the tasks of every store together; ``show N`` must open
    # the task ``list`` printed as N, even when it lives in a later store.
    listing = _run("list").output
    line = next(ln for ln in listing.splitlines() if "team:deploy" in ln)
    number = next(tok for tok in line.replace(".", " ").split() if tok.isdigit())
    result = _run("show", number)
    assert result.exit_code == 0, result.output
    assert "deploy" in result.output


def test_path_outside_every_store_is_refused(stores, tmp_path):
    # Commands resolve a path by basename in the store they act on, so routing
    # an outside path to the default store would edit me:write-report.
    personal, _ = stores
    outside = _task(tmp_path / "other" / "tasks", "write-report")
    result = _run("edit", str(outside), "--set", "state", "active")
    assert result.exit_code == 2
    assert "not inside any store" in result.output
    assert _state(personal / "write-report.md") == "todo"
    assert _state(outside) == "todo"


@pytest.mark.parametrize("task_id", ["2.md", "2027.md"])
def test_all_digit_filename_routes_by_name(stores, task_id):
    personal, team = stores
    named = _task(personal if task_id == "2.md" else team, task_id.removesuffix(".md"))
    result = _run("edit", task_id, "--set", "priority", "high")
    assert result.exit_code == 0, result.output
    assert frontmatter.load(named).metadata["priority"] == "high"
    for store in (personal, team):
        for path in store.glob("*.md"):
            if path != named:
                assert "priority" not in frontmatter.load(path).metadata


def test_missing_numeric_filename_does_not_edit_a_list_row(stores):
    personal, team = stores
    result = _run("edit", "2.md", "--set", "priority", "high")
    assert result.exit_code == 2
    assert "not inside any store" in result.output
    for store in (personal, team):
        for path in store.glob("*.md"):
            assert "priority" not in frontmatter.load(path).metadata


def test_existing_numeric_file_outside_stores_is_not_redirected(stores, tmp_path):
    personal, _ = stores
    named = _task(personal, "2")
    outside = _task(tmp_path, "2")
    result = _run("edit", "2.md", "--set", "priority", "high")
    assert result.exit_code == 2
    assert "not inside any store" in result.output
    assert "priority" not in frontmatter.load(named).metadata
    assert "priority" not in frontmatter.load(outside).metadata


def test_ambiguous_numeric_filename_requires_a_store(stores):
    personal, team = stores
    for store in (personal, team):
        _task(store, "2")
    result = _run("edit", "2.md", "--set", "priority", "high")
    assert result.exit_code == 2
    assert "exists in several stores" in result.output
    for store in (personal, team):
        assert "priority" not in frontmatter.load(store / "2.md").metadata


def test_all_digit_task_name_wins_over_row_number(stores):
    """A task named 2.md or 2027.md resolves by name, not by list row (#3070)."""
    personal, team = stores
    named = _task(personal, "2")
    team_only = _task(team, "2027")

    for task_id, path in (("2", named), ("2027", team_only)):
        result = _run("edit", task_id, "--set", "priority", "high")
        assert result.exit_code == 0, result.output
        assert frontmatter.load(path).metadata["priority"] == "high"
    for other in ("write-report", "shared-name", "deploy"):
        for store in (personal, team):
            if (store / f"{other}.md").exists():
                assert "priority" not in frontmatter.load(store / f"{other}.md").metadata


def test_path_in_nested_store_routes_to_the_innermost_store(tmp_path, monkeypatch):
    """A path inside a store nested in another edits that file (#3069)."""
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.setenv("GPTODO_AGENT_NAME", "tester")
    monkeypatch.chdir(tmp_path)
    outer = tmp_path / "ws" / "tasks"
    inner = outer / "vendor" / "team" / "tasks"
    outer_task, inner_task = _task(outer, "deploy"), _task(inner, "deploy")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={outer}{os.pathsep}team={inner}")

    result = _run("edit", str(inner_task), "--set", "priority", "high")

    assert result.exit_code == 0, result.output
    assert frontmatter.load(inner_task).metadata["priority"] == "high"
    assert "priority" not in frontmatter.load(outer_task).metadata


def test_claim_and_add_record_the_callers_agent_not_the_stores(
    stores, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """gptme-contrib#3066: owner comes from the caller's workspace, not the store's gptme.toml."""
    personal, team = stores
    monkeypatch.delenv("GPTODO_AGENT_NAME")
    (tmp_path / "gptme.toml").write_text('[agent]\nname = "Bob"\n')
    (team.parent / "gptme.toml").write_text('[agent]\nname = "Alice"\n')
    monkeypatch.chdir(tmp_path)

    result = _run("claim", "team:deploy")
    assert result.exit_code == 0, result.output
    assert frontmatter.load(team / "deploy.md").metadata["assigned_to"] == "bob"

    result = _run("add", "--store", "team", "A new task")
    assert result.exit_code == 0, result.output
    added = next(p for p in team.glob("*.md") if "new-task" in p.name)
    assert frontmatter.load(added).metadata["assigned_to"] == "bob"
