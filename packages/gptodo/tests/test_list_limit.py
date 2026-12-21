"""`gptodo list --limit`: bounded table output, complete machine output by default."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import DEFAULT_LIST_LIMIT, cli

N = DEFAULT_LIST_LIMIT + 7


@pytest.fixture()
def tasks_dir(tmp_path: Path, monkeypatch) -> Path:
    d = tmp_path / "tasks"
    d.mkdir()
    for i in range(N):
        (d / f"task-{i:03d}.md").write_text(
            f"---\nstate: todo\ncreated: 2026-06-01T00:{i // 60:02d}:{i % 60:02d}+00:00\n---\n# t{i}\n"
        )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(d))
    monkeypatch.setenv("TASKS_REPO_ROOT", str(tmp_path))
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    return d


def _run(*args: str):
    return CliRunner().invoke(cli, ["list", *args])


def test_table_is_bounded_by_default_with_footer(tasks_dir: Path) -> None:
    out = _run().stdout
    assert out.count("task-") == DEFAULT_LIST_LIMIT
    assert "7 more task(s) omitted" in out
    # date sort keeps the newest tasks
    assert f"task-{N - 1:03d}" in out and "task-000" not in out


def test_limit_zero_is_unbounded(tasks_dir: Path) -> None:
    out = _run("--limit", "0").stdout
    assert out.count("task-") == N
    assert "omitted" not in out


def test_json_and_jsonl_stay_complete_by_default(tasks_dir: Path) -> None:
    payload = json.loads(_run("--json").stdout)
    assert payload["count"] == N and "omitted" not in payload
    assert len(_run("--jsonl").stdout.strip().splitlines()) == N


def test_explicit_limit_applies_to_json_and_reports_omitted(tasks_dir: Path) -> None:
    payload = json.loads(_run("--json", "--limit", "5").stdout)
    assert payload["count"] == 5 and payload["omitted"] == N - 5


def test_non_date_sort_keeps_first_n(tasks_dir: Path) -> None:
    out = _run("--sort", "name", "--limit", "3").stdout
    assert out.count("task-") == 3 and "task-000" in out and f"task-{N - 1:03d}" not in out
