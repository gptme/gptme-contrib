"""GPTODO_TASKS_PATH: `next` picks from every store (gptme-contrib#2667)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _task(
    directory: Path,
    name: str,
    state: str = "todo",
    priority: str = "medium",
    requires: list[str] | None = None,
    created: str = "2026-12-01T10:00:00+00:00",
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    req = f"requires: [{', '.join(requires)}]\n" if requires else ""
    (directory / f"{name}.md").write_text(
        f"---\nstate: {state}\npriority: {priority}\ncreated: {created}\n{req}---\n\n# {name}\n"
    )


@pytest.fixture
def dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)
    monkeypatch.delenv("TASKS_REPO_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    personal, team = tmp_path / "personal", tmp_path / "team-inbox"
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"me={personal}{os.pathsep}team={team}")
    return personal, team


def _next(*args: str) -> dict:
    result = CliRunner().invoke(cli, ["next", "--json", *args], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _ids(result: dict) -> list[str]:
    return [result["next_task"]["id"]] + [t["id"] for t in result["alternatives"]]


def test_next_picks_across_stores_as_store_ids(dirs):
    personal, team = dirs
    _task(personal, "write-report", priority="low")
    _task(team, "deploy", priority="high")
    result = _next()
    assert result["next_task"]["id"] == "team:deploy"
    assert _ids(result) == ["team:deploy", "me:write-report"]


def test_plain_dep_resolves_in_its_own_store(dirs):
    personal, team = dirs
    # Equal ids in two stores: me:prep is done, team:prep is not.
    _task(personal, "prep", state="done")
    _task(team, "prep", priority="low")
    _task(personal, "ship", priority="high", requires=["prep"])
    _task(team, "ship", priority="high", requires=["prep"])
    ids = _ids(_next())
    assert "me:ship" in ids
    # team:ship waits on team:prep; me:prep being done must not release it.
    assert "team:ship" not in ids


def test_cross_store_requires_gates_readiness(dirs):
    personal, team = dirs
    _task(team, "deploy", state="active")
    _task(personal, "announce", priority="high", requires=["team:deploy"])
    assert "me:announce" not in _ids(_next())
    _task(team, "deploy", state="done")
    assert _next()["next_task"]["id"] == "me:announce"


def test_dep_archived_in_its_store_resolves(dirs):
    personal, team = dirs
    _task(personal / "archive", "old-prep", state="done")
    _task(team, "filler", priority="low")
    _task(personal, "follow-up", priority="high", requires=["old-prep"])
    assert _next()["next_task"]["id"] == "me:follow-up"


def test_limit_simulation_unblocks_within_a_store(dirs):
    personal, team = dirs
    _task(team, "prep", priority="high")
    _task(team, "ship", priority="high", requires=["prep"])
    _task(personal, "ship", priority="low", requires=["prep"])
    result = _next("--limit", "3")
    assert [s["task"]["id"] for s in result["sequence"]] == ["team:prep", "team:ship"]
    # me:ship's own prep does not exist, so team:prep finishing must not release it.
    assert result["reachable"] == 2


def test_plain_next_shows_the_task_from_its_store(dirs):
    """The human-readable path must not hand the synthetic ``store:id`` to ``show``."""
    personal, team = dirs
    _task(personal, "write-report", priority="low")
    _task(team, "deploy", priority="high")
    result = CliRunner().invoke(cli, ["next"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert "Next Task" in result.output
    assert "not found" not in result.output
    assert "# deploy" in result.output
    # The File row points at the owning store's file, not the default tasks/.
    assert "team-inbox/deploy.md" in result.output


def test_single_store_next_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    tasks_dir = tmp_path / "tasks"
    _task(tasks_dir, "only")
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tasks_dir))
    monkeypatch.chdir(tmp_path)
    assert _next()["next_task"]["id"] == "only"
