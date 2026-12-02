"""GPTODO_TASKS_PATH: `ready` covers every store (gptme-contrib#2667)."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _task(directory: Path, name: str, state: str = "todo", extra: str = "") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-12-01T10:00:00+00:00\n{extra}---\n\n# {name}\n"
    )


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    for var in ("GPTODO_TASKS_DIR", "TASKS_REPO_ROOT", "CASCADE_COORDINATION_AGENT", "AGENT_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    personal, team = tmp_path / "me" / "tasks", tmp_path / "team" / "tasks"
    personal.mkdir(parents=True)
    team.mkdir(parents=True)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={personal}{os.pathsep}team={team}")
    return personal, team


def _run(*args: str):
    return CliRunner().invoke(cli, list(args), catch_exceptions=False)


def _ready(*args: str) -> list[str]:
    result = _run("ready", "--json", *args)
    assert result.exit_code == 0, result.output
    return sorted(t["id"] for t in json.loads(result.stdout)["ready_tasks"])


def test_ready_covers_every_store(dirs):
    personal, team = dirs
    _task(personal, "write-report")
    _task(team, "deploy")
    assert _ready() == ["me:write-report", "team:deploy"]
    assert "team:deploy" in _run("ready").output


def test_plain_dep_resolves_in_its_own_store(dirs):
    personal, team = dirs
    _task(personal, "prep", state="done")
    _task(team, "prep", state="someday")
    _task(personal, "ship", extra="requires: [prep]\n")
    _task(team, "ship", extra="requires: [prep]\n")
    assert _ready() == ["me:ship"]


def test_cross_store_requires_gates_readiness(dirs):
    personal, team = dirs
    _task(team, "deploy", state="someday")
    _task(personal, "announce", extra='requires: ["team:deploy"]\n')
    assert _ready() == []
    _task(team, "deploy", state="done")
    assert _ready() == ["me:announce"]


def test_archived_dep_resolves(dirs):
    personal, _ = dirs
    _task(personal / "archive", "old", state="done")
    _task(personal, "next-step", extra="requires: [old]\n")
    assert _ready() == ["me:next-step"]


def test_overdue_covers_every_store(dirs):
    _, team = dirs
    _task(
        team,
        "recheck",
        state="waiting",
        extra="waiting_for: reply\nwait: 2026-01-01T00:00:00+00:00\n",
    )
    result = _run("ready", "--overdue", "--json")
    assert [t["id"] for t in json.loads(result.stdout)["overdue_tasks"]] == ["team:recheck"]


def test_skip_claimed_matches_plain_claim_ids(dirs, tmp_path, monkeypatch):
    personal, team = dirs
    _task(personal, "free")
    _task(team, "held")
    monkeypatch.setattr("gptodo.cli.find_repo_root", lambda _cwd: tmp_path)
    db = tmp_path / "state" / "coordination" / "coord.db"
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE work (task_id, status, expires_at, claimer)")
        conn.execute("INSERT INTO work VALUES ('cascade:task:held', 'claimed', NULL, 'x')")
    assert _ready("--skip-claimed") == ["me:free"]


def test_single_store_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    tasks_dir = tmp_path / "tasks"
    _task(tasks_dir, "only")
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tasks_dir))
    monkeypatch.chdir(tmp_path)
    assert _ready() == ["only"]
    result = _run("edit", "only", "--set", "priority", "low", "--json")
    assert json.loads(result.stdout)["tasks"][0]["id"] == "only"


def test_bare_filename_is_a_name(dirs):
    _, team = dirs
    _task(team, "deploy")
    result = _run("show", "deploy.md")
    assert result.exit_code == 0, result.output
    assert "# deploy" in result.output


def test_bare_filename_in_several_stores_is_ambiguous(dirs):
    for directory in dirs:
        _task(directory, "deploy")
    result = _run("edit", "deploy.md", "--set", "priority", "low")
    assert result.exit_code == 2
    assert "several stores" in result.output


def test_bare_filename_of_a_file_in_the_cwd_store_is_that_file(dirs, monkeypatch):
    personal, team = dirs
    for directory in dirs:
        _task(directory, "deploy")
    monkeypatch.chdir(team)
    assert _run("edit", "deploy.md", "--set", "priority", "low").exit_code == 0
    assert "priority: low" in (team / "deploy.md").read_text()
    assert "priority: low" not in (personal / "deploy.md").read_text()


def test_existing_file_outside_every_store_is_not_a_name(dirs):
    personal, team = dirs
    _task(team, "README")
    (personal.parent.parent / "README.md").write_text("# notes\n")
    result = _run("edit", "README.md", "--set", "priority", "low")
    assert result.exit_code == 2
    assert "not inside any store" in result.output
    assert "priority" not in (team / "README.md").read_text()


def test_numeric_md_filename_is_not_a_list_number(dirs):
    _, team = dirs
    _task(team, "deploy")
    result = _run("show", "1.md")
    assert result.exit_code == 2
    assert "not inside any store" in result.output


def test_edit_json_error_id_for_path_selector_names_the_store(dirs):
    _, team = dirs
    _task(team, "deploy")
    result = _run("edit", str(team / "deploy.md"), "--set", "nope", "x", "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["id"] == "team:deploy"


@pytest.mark.parametrize("given", ["deploy", "team:deploy"])
def test_edit_json_id_names_the_store(dirs, given):
    _, team = dirs
    _task(team, "deploy")
    result = _run("edit", given, "--set", "priority", "low", "--json")
    assert json.loads(result.stdout)["tasks"][0]["id"] == "team:deploy"


def test_edit_json_error_id_names_the_store(dirs):
    _, team = dirs
    _task(team, "deploy")
    result = _run("edit", "team:deploy", "--set", "nope", "x", "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["id"] == "team:deploy"
