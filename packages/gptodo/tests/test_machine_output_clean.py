"""Machine output reaches stdout unwrapped and with nothing in front of it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli
from gptodo.subagent import AgentSession, save_session

LONG = "follow-up-on-the-review-comments-for-the-new-signup-form-in-the-web-application"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "tasks").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "80")
    return tmp_path


def _task(repo: Path, name: str, extra: str) -> None:
    (repo / "tasks" / f"{name}.md").write_text(
        f"---\nstate: active\ncreated: 2026-12-01\n{extra}\n---\n# {name}\n"
    )


def _stdout(*args: str) -> str:
    result = CliRunner().invoke(cli, list(args))
    assert result.exit_code == 0, result.output
    return result.stdout


def test_sessions_json_keeps_a_long_task_name_on_one_line(repo: Path) -> None:
    session = AgentSession(
        session_id="agent_1",
        task_id=LONG,
        agent_type="general",
        backend="gptme",
        started="2026-12-30T00:00:00+00:00",
        status="completed",
    )
    save_session(session, repo)
    assert json.loads(_stdout("sessions", "--json"))[0]["task_id"] == LONG


@pytest.mark.parametrize("args", [["dag"], ["tree", LONG]])
def test_mermaid_nodes_and_edges_stay_on_one_line(repo: Path, args: list[str]) -> None:
    _task(repo, LONG, "depends: [b]")
    _task(repo, "b", "")
    lines = _stdout("dep", *args, "--format", "mermaid").splitlines()
    assert any(LONG in line and line.endswith("]") for line in lines), lines
    edges = [line for line in lines if "-->" in line]
    assert edges
    assert all(len(edge.split("-->")[1].strip()) > 1 for edge in edges)


@pytest.mark.parametrize("mode", ["--full", "--light"])
@pytest.mark.parametrize("tasks", [True, False])
def test_sync_json_prints_only_json_on_stdout(
    repo: Path, monkeypatch: pytest.MonkeyPatch, mode: str, tasks: bool
) -> None:
    url = "https://github.com/o/r/issues/2"
    state = {"state": "OPEN", "source": "github", "updatedAt": "2026-12-12T10:30:00Z"}
    monkeypatch.setattr("gptodo.cli.fetch_url_state", lambda url: state)
    monkeypatch.setattr("gptodo.lib.poll_github_notifications", lambda: [{"url": url}])
    monkeypatch.setattr("gptodo.lib.extract_urls_from_notification", lambda notif: [url])
    if tasks:
        _task(repo, "t", f"tracking: [{url}]")
    output = json.loads(_stdout("sync", mode, "--json"))
    assert output["count"] == int(tasks)


def test_linear_import_warning_is_not_in_the_json(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("gptodo.cli.fetch_linear_issues", lambda *a, **k: [])
    args = ["import", "--source", "linear", "--team", "ENG", "--label", "bug", "--json"]
    assert json.loads(_stdout(*args))["count"] == 0


@pytest.mark.parametrize(
    "args",
    [
        ["sync", "--light", "--full"],
        ["import", "--source", "github"],
        ["import", "--source", "linear"],
    ],
)
def test_usage_errors_are_json_too(repo: Path, args: list[str]) -> None:
    result = CliRunner().invoke(cli, [*args, "--json"])
    assert result.exit_code == 1
    assert "--" in json.loads(result.stdout)["error"]
