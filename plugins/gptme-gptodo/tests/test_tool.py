"""Tests for gptodo tool plugin."""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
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
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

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


@pytest.fixture
def isolated_tmux(workspace):
    """Route real tmux calls to a private socket, and always clean it up."""
    tmux = shutil.which("tmux")
    if not tmux:
        pytest.skip("tmux is required for background delegation")
    socket = f"gptodo-plugin-test-{uuid.uuid4().hex}"
    bin_dir = workspace.parent / "bin"
    # Keep this test away from the user's tmux server and configuration.
    tmux_shim = bin_dir / "tmux"
    tmux_shim.write_text(
        f'#!/bin/sh\nexec {shlex.quote(tmux)} -L {socket} -f /dev/null "$@"\n'
    )
    tmux_shim.chmod(0o755)
    try:
        yield
    finally:
        subprocess.run(
            [tmux, "-L", socket, "kill-server"], capture_output=True, check=False
        )


def _finished_session():
    deadline = time.monotonic() + 10
    while True:
        (session,) = json.loads(gptodo_tool.list_agents())
        if session["status"] != "running":
            return session
        assert time.monotonic() < deadline, session
        time.sleep(0.1)


def test_failed_background_agent_is_visible_and_can_be_retried(
    workspace, isolated_tmux
):
    """Use a real, isolated tmux; the agent is a deterministic stand-in."""
    agent = workspace.parent / "bin" / "gptme"
    agent.write_text("#!/bin/sh\necho 'agent failed after starting'\nexit 1\n")
    output = gptodo_tool.delegate("Inspect the failed run")
    session_id = _session_id(output)
    session = _finished_session()
    assert session["status"] == "failed"
    assert session["task_id"] == "inspect-the-failed-run"
    status = gptodo_tool.check_agent(session_id)
    assert "Status: failed" in status
    assert "agent failed after starting" in status
    assert "inspect-the-failed-run" in gptodo_tool.list_tasks("waiting")
    task = workspace / "tasks" / "inspect-the-failed-run.md"
    assert "state: waiting" in task.read_text()

    # The coordinator explicitly retries the same task, without making a duplicate.
    agent.write_text("#!/bin/sh\necho 'retry succeeded'\n")
    retry = gptodo_tool.delegate(
        "Retry after checking the partial work",
        task_id=session["task_id"],
        background=False,
    )
    assert "Status: completed" in gptodo_tool.check_agent(_session_id(retry))
    assert len(list((workspace / "tasks").glob("*.md"))) == 1


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("external_store", [False, True])
@pytest.mark.parametrize(
    "selector", [None, "work:some-work", "work:some-work.md", "some-work"]
)
def test_delegate_with_named_store(
    workspace, monkeypatch, request, background, external_store, selector
):
    if background:
        request.getfixturevalue("isolated_tmux")
    root = workspace.parent / "external" if external_store else workspace
    tasks = root / "tasks"
    tasks.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={tasks}")
    agent = workspace.parent / "bin" / "gptme"
    agent.write_text('#!/bin/sh\nprintf "agent cwd: %s\\n" "$PWD"\n')
    if selector:
        assert gptodo_tool.add_task("Some work") == "Created task: work:some-work"

    output = gptodo_tool.delegate("Some work", task_id=selector, background=background)
    session_id = _session_id(output)
    session = _finished_session()
    assert session["task_id"] == "work:some-work"
    assert session["status"] == "completed"
    status = gptodo_tool.check_agent(session_id)
    assert f"agent cwd: {workspace}" in status
    assert (tasks / "some-work.md").exists()
    assert (workspace / "state" / "sessions" / f"{session_id}.json").exists()


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("named_store", [False, True])
@pytest.mark.parametrize("populated", [False, True])
def test_numeric_prompt_delegates_the_created_file(
    workspace, monkeypatch, request, background, named_store, populated
):
    if background:
        request.getfixturevalue("isolated_tmux")
    tasks = workspace / "tasks"
    if populated:
        # Positional selector 123 would point to a different, older task.
        for i in range(123):
            (tasks / f"decoy-{i:03}.md").write_text(
                "---\nstate: backlog\ncreated: 2020-01-01T00:00:00+00:00\n---\n"
            )
    if named_store:
        monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={tasks}")
    output = gptodo_tool.delegate("123", background=background)
    _session_id(output)
    session = _finished_session()
    assert session["status"] == "completed"
    assert session["task_id"] == ("work:123" if named_store else "123")
    assert "state: waiting" in (tasks / "123.md").read_text()


@pytest.mark.parametrize("background", [False, True])
def test_numeric_selector_still_selects_a_row_without_a_matching_file(
    workspace, request, background
):
    if background:
        request.getfixturevalue("isolated_tmux")
    gptodo_tool.add_task("Some work")
    output = gptodo_tool.delegate(
        "Do the first task", task_id="1", background=background
    )
    _session_id(output)
    assert _finished_session()["task_id"] == "some-work"


@pytest.mark.parametrize("background", [False, True])
def test_numeric_row_still_wins_over_a_numeric_filename(workspace, request, background):
    if background:
        request.getfixturevalue("isolated_tmux")
    tasks = workspace / "tasks"
    (tasks / "fix-auth.md").write_text(
        "---\nstate: backlog\ncreated: 2020-01-01T00:00:00+00:00\n---\n"
    )
    (tasks / "1.md").write_text(
        "---\nstate: backlog\ncreated: 2021-01-01T00:00:00+00:00\n---\n"
    )
    output = gptodo_tool.delegate("Do row one", task_id="1", background=background)
    _session_id(output)
    assert _finished_session()["task_id"] == "fix-auth"


@pytest.mark.parametrize("parallel", [1, 2])
@pytest.mark.parametrize("collision", [False, True])
def test_loop_keeps_its_local_task_with_named_stores(
    workspace, monkeypatch, request, parallel, collision
):
    if parallel > 1:
        request.getfixturevalue("isolated_tmux")
    gptodo_tool.add_task("Some work", "LOCAL_ONLY")
    foreign = workspace.parent / "foreign" / "tasks"
    foreign.mkdir(parents=True)
    if collision:
        local = workspace / "tasks" / "some-work.md"
        (foreign / local.name).write_text(
            local.read_text().replace("LOCAL_ONLY", "FOREIGN")
        )
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"team={foreign}")

    result = subprocess.run(
        ["gptodo", "loop", "--max-tasks", "1", "--parallel", str(parallel)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    session = _finished_session()
    assert session["status"] == "completed"
    assert session["task_id"] == "some-work"
    output = gptodo_tool.check_agent(session["session_id"])
    assert "LOCAL_ONLY" in output
    assert "FOREIGN" not in output


def test_background_standin_survives_login_profile_path_reset(workspace, isolated_tmux):
    home = Path(os.environ["HOME"])
    marker = home / "profile-was-read"
    (home / ".bash_profile").write_text(
        f"PATH=/usr/bin:/bin\nprintf profile-ran > {shlex.quote(str(marker))}\n"
    )
    output = gptodo_tool.delegate("Check the isolated agent")
    session = _finished_session()
    assert marker.read_text() == "profile-ran"
    assert session["status"] == "completed"
    assert "agent got: " in gptodo_tool.check_agent(_session_id(output))


def test_filtered_tasks_preserve_store_identity(workspace, monkeypatch):
    local = workspace / "tasks"
    team = workspace.parent / "team" / "tasks"
    team.mkdir(parents=True)
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={local}{os.pathsep}team={team}")
    for store in ("work", "team"):
        subprocess.run(
            [
                "gptodo",
                "add",
                "--store",
                store,
                "--state",
                "waiting",
                "--waiting-for",
                "fixture",
                "--",
                "Some work",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    output = gptodo_tool.list_tasks("waiting")
    assert "2 waiting tasks" in output
    assert "work:some-work (medium)" in output
    assert "team:some-work (medium)" in output


def test_delegate_for_an_existing_task(workspace):
    gptodo_tool.add_task("Some task")
    # A prompt that starts with a dash is still a prompt.
    output = gptodo_tool.delegate("- do it", task_id="some-task", background=False)

    assert "Created task" not in output
    assert "\n- do it" in gptodo_tool.check_agent(_session_id(output))
    assert len(list((workspace / "tasks").glob("*.md"))) == 1


@pytest.mark.parametrize("background", [False, True])
def test_delegate_preserves_disabled_timeout(
    workspace, monkeypatch, request, background
):
    if background:
        request.getfixturevalue("isolated_tmux")
    real_run = subprocess.run
    deadlines = []

    def observe_deadline(command, **kwargs):
        if command[:2] in (["gptodo", "run"], ["gptodo", "spawn"]):
            deadlines.append(kwargs["timeout"])
        return real_run(command, **kwargs)

    monkeypatch.setattr(gptodo_tool.subprocess, "run", observe_deadline)
    output = gptodo_tool.delegate("Long-running work", timeout=0, background=background)
    assert _finished_session()["status"] == "completed"
    assert "Status: completed" in gptodo_tool.check_agent(_session_id(output))
    assert deadlines == [None]


@pytest.mark.parametrize("background", [False, True])
def test_wrapper_timeout_does_not_requeue_a_live_agent(
    workspace, monkeypatch, request, background
):
    if background:
        request.getfixturevalue("isolated_tmux")
        source = Path(__file__).parents[3] / "packages" / "gptodo" / "src"
        # Real spawn succeeds, but its wrapper stalls before reporting completion.
        (workspace.parent / "bin" / "gptodo").write_text(
            f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(source))} "
            f'{shlex.quote(sys.executable)} -m gptodo "$@"\n'
            'if [ "$1" = spawn ]; then exec /bin/sleep 10; fi\n'
        )
    real_run = subprocess.run
    pid_file = workspace / "agent.pid"
    agent = workspace.parent / "bin" / "gptme"
    agent.write_text(
        f"#!/bin/sh\necho $$ > {shlex.quote(str(pid_file))}\nexec /bin/sleep 10\n"
    )

    def shorten_outer_deadline(command, **kwargs):
        if command[:2] in (["gptodo", "run"], ["gptodo", "spawn"]):
            # Keep the real CLI and child, but reproduce its outer timeout quickly.
            kwargs["timeout"] = 1
        return real_run(command, **kwargs)

    monkeypatch.setattr(gptodo_tool.subprocess, "run", shorten_outer_deadline)
    try:
        output = gptodo_tool.delegate("Some slow work", background=background)
        pid = int(pid_file.read_text())
        os.kill(pid, 0)  # The agent outlived its killed CLI wrapper.
        assert "timed out" in output
        assert "still waiting" in output
        assert "may still be running" in output
        task = (workspace / "tasks" / "some-slow-work.md").read_text()
        assert "state: waiting" in task
        assert "is in the backlog" not in output
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass


def test_delegate_reports_what_went_wrong(workspace):
    assert "empty" in gptodo_tool.delegate("  \n ")
    assert "not found" in gptodo_tool.delegate("x", task_id="nope", background=False)

    # Bad options are refused before any task is made for them.
    assert "unknown agent_type" in gptodo_tool.delegate("Some work", agent_type="nope")
    assert "unknown backend" in gptodo_tool.delegate("Some work", backend="nope")
    assert not list((workspace / "tasks").glob("*.md"))


def test_delegate_keeps_a_prompt_that_opens_with_frontmatter(workspace):
    prompt = "---\nstate: todo\npriority: high\n---\nImplement X"
    output = gptodo_tool.delegate(prompt, background=False)
    assert "Status: completed" in output
    assert "Implement X" in (workspace / "tasks" / "task.md").read_text()


def test_a_failed_foreground_agent_leaves_its_task_waiting(workspace):
    agent = workspace.parent / "bin" / "gptme"
    agent.write_text("#!/bin/sh\necho 'edited a file, then died'\nexit 1\n")
    output = gptodo_tool.delegate("Some work", background=False)
    assert "partial changes" in output
    assert "is in the backlog" not in output
    task = (workspace / "tasks" / "some-work.md").read_text()
    assert "state: waiting" in task


def test_a_refused_spawn_returns_the_task_to_the_backlog(workspace, monkeypatch):
    monkeypatch.setenv("PATH", str(workspace.parent / "bin"))  # no tmux
    output = gptodo_tool.delegate("Some work")
    assert "is in the backlog" in output
    assert "state: backlog" in (workspace / "tasks" / "some-work.md").read_text()


def test_delegate_to_a_numeric_task_file_among_stores(workspace, monkeypatch):
    work, team = workspace / "tasks", workspace / "team-tasks"
    team.mkdir()
    monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={work}{os.pathsep}team={team}")
    for tasks, name, created in (
        (work, "1", "2022"),
        (work, "other", "2020"),
        (team, "x", "2021"),
    ):
        (tasks / f"{name}.md").write_text(
            f"---\nstate: backlog\ncreated: {created}-01-01T00:00:00+00:00\n---\nbody of {name}\n"
        )
    output = gptodo_tool.delegate("Go", task_id="1", background=False)
    # The file 1.md, not row 1 of the merged list (which is `other`).
    assert "for task: 1\n" in output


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


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize("named_store", [False, True])
def test_waiting_recovery_includes_nondefault_pools(
    workspace, monkeypatch, request, background, named_store
):
    if background:
        request.getfixturevalue("isolated_tmux")
    tasks = workspace / "tasks"
    (tasks / "review-work.md").write_text(
        "---\nstate: waiting\nwaiting_for: agent\npool: frontier\n"
        "created: 2020-01-01T00:00:00+00:00\n---\n"
    )
    if named_store:
        monkeypatch.setenv("GPTODO_TASKS_PATH", f"work={tasks}")
    (workspace.parent / "bin" / "gptme").write_text("#!/bin/sh\nexit 1\n")
    task_id = "work:review-work" if named_store else "review-work"
    gptodo_tool.delegate("Review it", task_id=task_id, background=background)
    assert _finished_session()["status"] == "failed"
    output = gptodo_tool.list_tasks("waiting")
    assert "1 waiting tasks" in output
    assert task_id in output


@pytest.mark.parametrize(
    "state",
    [
        "backlog",
        "todo",
        "waiting",
        "ready_for_review",
        "draft",
        "someday",
        "done",
        "cancelled",
        "expired",
        "new",
        "paused",
    ],
)
def test_list_tasks_accepts_canonical_states_and_legacy_aliases(workspace, state):
    wanted = "backlog" if state in ("new", "paused") else state
    assert gptodo_tool.list_tasks(state) == f"0 {wanted} tasks"


@pytest.mark.parametrize("state", ["completed", "in_progress", "open", "", "DONE"])
def test_list_tasks_rejects_unknown_states(workspace, state):
    """Misspellings must not masquerade as an empty queue."""
    result = gptodo_tool.list_tasks(state)
    assert result.startswith("Error: unknown task state"), result
    assert repr(state) in result
    for valid in ("all", "active", "backlog", "todo", "waiting", "done"):
        assert valid in result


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
