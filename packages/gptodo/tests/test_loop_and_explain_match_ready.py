"""`loop` and `explain` agree with `ready` about which tasks can be worked on."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptodo.cli import cli

DUE = "recur: 24h\nwait: 2026-12-02\nwait_kind: machine\nwaiting_since: '2026-12-01T00:00:00+00:00'"

TASKS = {
    "due": ("waiting", DUE, True),
    "later": ("waiting", DUE.replace("wait: 2026-12-02", "wait: 2999-01-01"), False),
    "person": ("waiting", DUE + "\nwaiting_for: Ada answers", False),
    "probed": ("waiting", DUE + "\nprobe: 'true'", False),
    "child": ("todo", "depends: [archived]", True),
    "blocked": ("todo", "depends: [plain]", False),
    "lost": ("todo", "depends: [nowhere]", False),
    "plain": ("todo", "priority: high", True),
    "deferred": ("someday", "priority: high", False),
    "finished": ("done", "priority: high", False),
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "tasks/archive").mkdir(parents=True)
    for name, (state, extra, _) in TASKS.items():
        _write(tmp_path / f"tasks/{name}.md", state, extra)
    _write(tmp_path / "tasks/archive/archived.md", "done", "priority: low")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(path: Path, state: str, extra: str) -> None:
    path.write_text(f"---\nstate: {state}\ncreated: 2026-12-01\n{extra}\n---\n# {path.stem}\n")


def _run(*args: str) -> str:
    result = CliRunner().invoke(cli, list(args))
    assert result.exit_code == 0, result.output
    return result.stdout


def test_loop_offers_what_ready_offers(repo: Path) -> None:
    expected = {name for name, (_, _, ready) in TASKS.items() if ready}
    offered = json.loads(_run("ready", "--json"))["ready_tasks"]
    assert {task["id"] for task in offered} == expected
    lines = _run("loop", "--dry-run", "-n", "50").splitlines()
    assert {line.split()[1] for line in lines if "(priority:" in line} == expected


@pytest.mark.parametrize("name", list(TASKS))
def test_explain_agrees_with_ready(repo: Path, name: str) -> None:
    ready = TASKS[name][2]
    assert ("VERDICT: READY" in _run("explain", name)) is ready
