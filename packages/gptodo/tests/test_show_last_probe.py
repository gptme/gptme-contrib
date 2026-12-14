"""``gptodo show`` surfaces the latest wait-sweep probe receipt for waiting tasks."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli


def _task(repo: Path, name: str, state: str) -> None:
    (repo / "tasks" / f"{name}.md").write_text(
        f"---\nstate: {state}\ncreated: 2026-01-01T00:00:00+00:00\n---\n# {name}\n"
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "tasks").mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    return tmp_path


def _show(repo: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> str:
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(cli, ["show", name])
    assert result.exit_code == 0, result.output
    return result.output


def test_waiting_task_shows_latest_probe_receipt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _task(repo, "gated", "waiting")
    _task(repo, "busy", "active")
    now = datetime.now(timezone.utc)
    rows = [
        {"task_id": "gated", "exit_code": 1, "ts": (now - timedelta(hours=3)).isoformat()},
        {"task_id": "busy", "exit_code": 0, "ts": now.isoformat()},
        {
            "task_id": "gated",
            "exit_code": 1,
            "result": "fail",
            "source": "graphql-batch",
            "ts": (now - timedelta(minutes=7)).isoformat(),
        },
    ]
    (repo / "state").mkdir()
    (repo / "state" / "probe-history.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows) + "not json\n"
    )

    output = _show(repo, monkeypatch, "gated")
    assert "Last probe" in output
    assert "7m ago: fail (graphql-batch, exit 1)" in output
    # Only waiting tasks carry the row.
    assert "Last probe" not in _show(repo, monkeypatch, "busy")


def test_no_history_file_means_no_row(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _task(repo, "gated", "waiting")
    assert "Last probe" not in _show(repo, monkeypatch, "gated")
