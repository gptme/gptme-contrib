"""Tests for gptodo tool plugin."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from gptme_gptodo.tools import gptodo_tool
from gptme_gptodo.tools.gptodo_tool import tool


def test_tool_spec():
    """Test that tool spec is properly defined."""
    assert tool.name == "gptodo"
    assert tool.desc
    assert tool.instructions
    assert tool.functions
    assert len(tool.functions) == 6


def test_functions_registered():
    """Test that all expected functions are registered."""
    func_names = {f.name for f in tool.functions}
    expected = {
        "delegate",
        "check_agent",
        "list_agents",
        "list_tasks",
        "task_status",
        "add_task",
    }
    assert func_names == expected


def test_list_tasks_requests_unbounded_output(monkeypatch):
    """The tool hands the whole listing to the agent.

    `gptodo list` now bounds its table to the newest 50 tasks by default, which
    would silently hide older tasks from an agent using this tool.
    """
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str, timeout: int = 30) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(gptodo_tool, "_run_gptodo", fake_run)
    gptodo_tool.list_tasks(state="all")
    gptodo_tool.list_tasks()
    assert calls == [
        ("list", "--limit", "0"),
        ("list", "--limit", "0", "--active-only"),
    ]


# --- Against the real gptodo CLI, with a stand-in for the agent it starts ---


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """An empty task workspace, this checkout's `gptodo`, and a `gptme` that only
    prints its last argument."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    source = Path(__file__).parents[3] / "packages" / "gptodo" / "src"
    scripts = {
        "gptodo": f'PYTHONPATH={shlex.quote(str(source))} exec {shlex.quote(sys.executable)} -m gptodo "$@"',
        "gptme": 'for last; do :; done\necho "agent got: $last"',
    }
    for name, script in scripts.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{script}\n")
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("GPTODO_TASKS_PATH", raising=False)
    monkeypatch.delenv("GPTODO_TASKS_DIR", raising=False)

    repo = tmp_path / "repo"
    (repo / "tasks").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    return repo


def _session_id(output: str) -> str:
    match = re.search(r"agent_[0-9a-f]{8}", output)
    assert match, output
    return match.group()


def test_delegate_without_a_task_creates_one_and_runs_it(workspace):
    prompt = "Fix the login test\n\n--- keep [this] line ---"
    output = gptodo_tool.delegate(prompt, background=False)

    task = workspace / "tasks" / "fix-the-login-test.md"
    assert "Created task: fix-the-login-test\n" in output
    assert "--- keep [this] line ---" in task.read_text()
    # Nobody else is offered the task while the agent works on it.
    ready = subprocess.run(
        ["gptodo", "ready", "--json"], capture_output=True, text=True
    )
    assert ready.returncode == 0, ready.stderr
    assert "fix-the-login-test" not in ready.stdout

    session_id = _session_id(output)
    status = gptodo_tool.check_agent(session_id)
    assert "Status: completed" in status
    assert "agent got: " in status
    assert prompt in status

    (session,) = json.loads(gptodo_tool.list_agents())
    assert (session["session_id"], session["status"]) == (session_id, "completed")


def test_delegate_for_an_existing_task(workspace):
    gptodo_tool.add_task("Some task")
    # A prompt that starts with a dash is still a prompt.
    output = gptodo_tool.delegate("- do it", task_id="some-task", background=False)

    assert "Created task" not in output
    assert "\n- do it" in gptodo_tool.check_agent(_session_id(output))
    assert len(list((workspace / "tasks").glob("*.md"))) == 1


def test_delegate_reports_what_went_wrong(workspace):
    assert "empty" in gptodo_tool.delegate("  \n ")
    assert "not found" in gptodo_tool.delegate("x", task_id="nope", background=False)

    # The task made for it is not left waiting for an agent that never started.
    output = gptodo_tool.delegate("Some work", agent_type="nope", background=False)
    assert "Error" in output
    assert "task_id='some-work'" in output
    task = (workspace / "tasks" / "some-work.md").read_text()
    assert "state: backlog" in task
    assert "waiting_for" not in task


def test_add_task_stores_the_description(workspace):
    output = gptodo_tool.add_task("Fix auth", "The login returns 500", priority="high")

    assert output == "Created task: fix-auth"
    text = (workspace / "tasks" / "fix-auth.md").read_text()
    assert "The login returns 500" in text
    assert "priority: high" in text


def test_list_tasks_filters_by_state(workspace):
    assert gptodo_tool.list_tasks("done") == "0 done tasks"

    gptodo_tool.add_task("Open one")
    (workspace / "tasks" / "old-one.md").write_text(
        "---\nstate: done\ncreated: 2026-01-01T00:00:00+00:00\n---\n\n# Old one\n"
    )

    assert gptodo_tool.list_tasks("done") == "1 done tasks\nold-one (no priority)"
    assert gptodo_tool.list_tasks("new") == "1 backlog tasks\nopen-one (medium)"
    both = gptodo_tool.list_tasks("all")
    assert "open-one" in both and "old-one" in both


def test_delegate_says_when_the_task_could_not_go_to_the_backlog(monkeypatch):
    answers = {"add": (True, "some-work"), "spawn": (False, "no tmux")}
    monkeypatch.setattr(
        gptodo_tool,
        "_call_gptodo",
        lambda command, *args, **kwargs: answers.get(
            command, (False, "task is locked")
        ),
    )
    output = gptodo_tool.delegate("Some work")
    assert "no tmux" in output
    assert "still waiting" in output and "task is locked" in output
    assert "is in the backlog" not in output
