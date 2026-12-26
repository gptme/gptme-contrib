"""``ready`` and the short ``status`` views count checkboxes only for tasks they show."""

from pathlib import Path

import pytest
from click.testing import CliRunner
from gptodo import cli as cli_module
from gptodo import utils
from gptodo.cli import cli

BODY = "\n- [x] one\n- [ ] two\n- [-] three (declined: no)\n"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    for name, front in {
        "shown-todo": "state: todo",
        "shown-active": "state: active\npriority: high",
        "blocked": "state: todo\nrequires: [shown-todo]",
        "finished": "state: done",
        "parked": "state: waiting\nwaiting_for: a reply",
        "bad-state": "state: nonsense",
    }.items():
        front += "\ncreated: 2026-01-01T00:00:00+00:00"
        (tasks / f"{name}.md").write_text(f"---\n{front}\n---\n\n# {name}\n{BODY}")
    monkeypatch.setenv("GPTODO_TASKS_DIR", str(tasks))
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "args, counted",
    [
        (["ready"], 2),
        (["ready", "--json"], 2),
        (["ready", "--jsonl"], 2),
        (["status", "--compact"], 4),  # shown-*, blocked and the one with an issue
        (["status", "--summary"], 0),
        (["status", "--full"], 6),
        (["ready", "--overdue"], 6),
    ],
)
def test_same_output_with_fewer_counts(repo, monkeypatch, args, counted):
    calls = []
    real_count = utils.count_subtasks

    def count(content, **kwargs):
        calls.append(content)
        return real_count(content, **kwargs)

    monkeypatch.setattr(utils, "count_subtasks", count)
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert len(calls) == counted

    # The same command with every task counted up front.
    real_load = utils.load_tasks

    def load_all(*a, **kw):
        return real_load(*a, **{**kw, "include_subtasks": True})

    monkeypatch.setattr(utils, "load_tasks", load_all)
    monkeypatch.setattr(cli_module, "load_tasks", load_all)
    monkeypatch.setattr(cli_module, "fill_subtask_counts", lambda tasks: None)
    assert CliRunner().invoke(cli, args).output == result.output


def test_a_task_that_vanished_keeps_no_count(repo):
    tasks = utils.load_tasks(repo / "tasks", include_subtasks=False)
    (repo / "tasks" / "finished.md").unlink()
    utils.fill_subtask_counts(tasks)
    counts = {t.name: t.subtasks.total for t in tasks}
    assert counts["finished"] == 0
    assert counts["shown-todo"] == 3
