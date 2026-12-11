"""GPTODO_TASKS_PATH: several named task stores read as one overlay (gptme-contrib#2667)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.utils import get_task_stores, parse_tasks_path


def _task(directory: Path, name: str, state: str = "todo", **extra: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"state: {state}", "created: 2026-12-01T10:00:00+00:00"]
    lines += [f"{k}: {v}" for k, v in extra.items()]
    lines += ["---", "", f"# {name}", ""]
    (directory / f"{name}.md").write_text("\n".join(lines))


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    personal, team = tmp_path / "personal", tmp_path / "team"
    _task(personal, "write-report")
    _task(personal, "shared-name", state="active")
    _task(team, "shared-name")
    _task(team, "deploy", requires="[shared-name]")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={personal}:team={team}")
    return personal, team


def test_parse_tasks_path_rejects_malformed_and_duplicates():
    assert parse_tasks_path("") == []
    assert [n for n, _ in parse_tasks_path("a=/x:b=/y")] == ["a", "b"]
    for bad in ("nodir", "=/x", "a=", "a=/x:a=/y"):
        with pytest.raises(ValueError):
            parse_tasks_path(bad)


def test_tasks_dir_keeps_meaning_one_store(stores, monkeypatch):
    personal, _ = stores
    assert [n for n, _ in get_task_stores() or []] == ["me", "team"]
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(personal))
    assert get_task_stores() is None


def test_list_json_merges_stores_with_store_field(stores):
    result = CliRunner().invoke(cli, ["list", "--json"])
    assert result.exit_code == 0, result.output
    tasks = json.loads(result.output)["tasks"]
    got = sorted((t["store"], t["id"]) for t in tasks)
    assert got == [
        ("me", "shared-name"),
        ("me", "write-report"),
        ("team", "deploy"),
        ("team", "shared-name"),
    ]


def test_list_text_prefixes_store_and_resolves_deps_in_same_store(stores):
    result = CliRunner().invoke(cli, ["list"])
    assert result.exit_code == 0, result.output
    assert "me:write-report" in result.output
    assert "team:shared-name" in result.output
    # team:deploy requires shared-name -> team:shared-name, not "missing"
    assert "(missing)" not in result.output


def test_single_store_output_has_no_store_field(tmp_path, monkeypatch):
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    _task(tmp_path / "tasks", "solo")
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tmp_path / "tasks"))
    result = CliRunner().invoke(cli, ["list", "--json"])
    assert result.exit_code == 0, result.output
    (task,) = json.loads(result.output)["tasks"]
    assert task["id"] == "solo" and "store" not in task


def test_malformed_tasks_path_is_a_usage_error(tmp_path, monkeypatch):
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.setenv("GPTODO_TASKS_PATH", "oops")
    result = CliRunner().invoke(cli, ["list", "--json"])
    assert result.exit_code == 2
    assert "NAME=DIR" in result.output


@pytest.fixture
def tasks_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Two stores named ``tasks`` (``show`` routes into one store's repo)."""
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    me, team = tmp_path / "me" / "tasks", tmp_path / "team" / "tasks"
    _task(me, "write-report")
    _task(team, "deploy")
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={me}:team={team}")
    return me, team


def test_show_plain_id_finds_task_archived_in_non_default_store(tasks_stores):
    """gptme-contrib#3074: route an archived id to the store that archived it."""
    _, team = tasks_stores
    _task(team / "archive" / "2026", "old-release", state="done")
    result = CliRunner().invoke(cli, ["show", "old-release"])
    assert result.exit_code == 0, result.output
    assert "old-release" in result.output


def test_plain_id_archived_in_two_stores_is_ambiguous(tasks_stores):
    me, team = tasks_stores
    _task(me / "archive", "old-release", state="done")
    _task(team / "archive", "old-release", state="done")
    result = CliRunner().invoke(cli, ["show", "old-release"])
    assert result.exit_code != 0
    assert "several stores" in result.output + str(result.exception)
