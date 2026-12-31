"""What an agent did is reported as it was: status, exit code and text."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner, Result

from gptodo.cli import cli
from gptodo.subagent import AgentSession, check_session, load_session, save_session, spawn_agent


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks/t1.md").write_text("---\nstate: todo\ncreated: 2026-12-01\n---\n# T1\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


def _session(repo: Path, output: str | None, status: str = "running") -> None:
    path = repo / "agent.output"
    if output is not None:
        path.write_text(output)
    session = AgentSession(
        session_id="agent_1",
        task_id="t1",
        agent_type="general",
        backend="gptme",
        started="2026-12-30T00:00:00+00:00",
        status=status,  # type: ignore[arg-type]
        tmux_session="gptodo_agent_1",
        output_file=str(path),
    )
    save_session(session, repo)


@pytest.mark.parametrize(
    ("output", "status", "error"),
    [
        ("done\nEXIT_CODE=0\n", "completed", None),
        ("no newline at the endEXIT_CODE=0\n", "completed", None),
        ("make said EXIT_CODE=1, fixed it\nEXIT_CODE=0\n", "completed", None),
        ("I ran make: EXIT_CODE=0\nthen crashed\nEXIT_CODE=1\n", "failed", "Exit code: 1"),
        ("EXIT_CODE=124\n", "failed", "Timed out"),
        ("I ran make: EXIT_CODE=0\nthen", "failed", "Ended without an exit code"),
        ("partial work\n", "failed", "Ended without an exit code"),
        (None, "failed", "Ended without an exit code"),
    ],
)
def test_status_of_an_ended_session(
    repo: Path, monkeypatch: pytest.MonkeyPatch, output: str | None, status: str, error: str | None
) -> None:
    _session(repo, output)
    gone = MagicMock(returncode=1)
    monkeypatch.setattr("gptodo.subagent.subprocess.run", lambda *a, **k: gone)
    session = check_session("agent_1", repo)
    assert session is not None
    assert (session.status, session.error) == (status, error)


def test_output_shows_brackets_as_they_are(repo: Path) -> None:
    text = "wrote [bold] and the report [/home/me/out.txt]"
    _session(repo, text, status="completed")
    result = _run("output", "agent_1")
    assert result.exit_code == 0, result.output
    assert text in result.output


@pytest.mark.parametrize("command", ["run", "spawn", "kill", "output"])
def test_unknown_task_or_session_exits_1(repo: Path, command: str) -> None:
    assert _run(command, "nope").exit_code == 1


@pytest.mark.parametrize(("status", "code"), [("completed", 0), ("failed", 1), ("auth_failed", 1)])
def test_run_exits_with_the_result_of_the_agent(
    repo: Path, monkeypatch: pytest.MonkeyPatch, status: str, code: int
) -> None:
    session = MagicMock(status=status, session_id="agent_1", error="x")
    monkeypatch.setattr("gptodo.cli.spawn_agent", lambda **kwargs: session)
    assert _run("run", "t1").exit_code == code


def test_parallel_loop_counts_the_agents_that_started(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = MagicMock(status="failed", session_id="agent_1", error="no tmux")
    monkeypatch.setattr("gptodo.cli.spawn_agent", lambda **kwargs: session)
    result = _run("loop", "--parallel", "2")
    assert "Spawned 0 of 1 agents" in result.output


@pytest.mark.parametrize(("status", "stored"), [("running", "completed"), ("failed", "failed")])
def test_kill_leaves_an_ended_session_as_it_is(
    repo: Path, monkeypatch: pytest.MonkeyPatch, status: str, stored: str
) -> None:
    _session(repo, "done\nEXIT_CODE=0\n", status=status)
    monkeypatch.setattr("gptodo.subagent.subprocess.run", lambda *a, **k: MagicMock(returncode=1))
    result = _run("kill", "agent_1")
    assert result.exit_code == 0, result.output
    session = load_session("agent_1", repo)
    assert session is not None and session.status == stored


def test_kill_of_an_agent_that_ends_meanwhile_keeps_its_result(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session(repo, "done\nEXIT_CODE=0\n")
    alive = iter([0, 1])  # has-session: there at first, gone after the failed kill
    monkeypatch.setattr(
        "gptodo.subagent.subprocess.run",
        lambda cmd, **k: MagicMock(returncode=1 if "kill-session" in cmd else next(alive)),
    )
    result = _run("kill", "agent_1")
    assert result.exit_code == 0, result.output
    session = load_session("agent_1", repo)
    assert session is not None and session.status == "completed"


def test_kill_that_fails_exits_1_and_keeps_the_session_running(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session(repo, "working")
    monkeypatch.setattr(
        "gptodo.subagent.subprocess.run",
        lambda cmd, **k: MagicMock(returncode=1 if "kill-session" in cmd else 0),
    )
    assert _run("kill", "agent_1").exit_code == 1
    session = load_session("agent_1", repo)
    assert session is not None and session.status == "running"


@pytest.mark.parametrize("backend", ["gptme", "claude"])
def test_spawn_uses_window_scope_for_remain_on_exit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    # tmux <3.0 cannot infer a window option's scope from set-option alone.
    # Reproduce its command-list failure after new-session already succeeded.
    calls: list[list[str]] = []

    def old_tmux(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        option_cmd = cmd[cmd.index(";") + 1 :]
        if "-w" not in option_cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "unknown option: remain-on-exit")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("gptodo.subagent.subprocess.run", old_tmux)
    started = spawn_agent("t1", "go", backend=backend, background=True, workspace=repo)
    assert started.status == "running", started.error
    saved = load_session(started.session_id, repo)
    assert saved is not None and saved.status == "running"
    assert calls[0][calls[0].index(";") + 1 :] == [
        "set-option",
        "-w",
        "-t",
        started.tmux_session,
        "remain-on-exit",
        "off",
    ]


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_an_ended_agent_is_not_running_when_tmux_keeps_dead_panes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Own tmux server and home, with a backend that ends at once
    home = repo / "home"
    (home / "bin").mkdir(parents=True)
    (home / ".tmux.conf").write_text("set-option -g remain-on-exit on\n")
    (home / ".profile").write_text(f"export PATH={home}/bin:$PATH\n")
    agent = home / "bin/gptme"
    agent.write_text("#!/bin/sh\necho hello\n")
    agent.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{home}/bin:{os.environ['PATH']}")
    monkeypatch.delenv("TMUX", raising=False)

    with tempfile.TemporaryDirectory(dir="/tmp") as sockets:  # a socket path must be short
        monkeypatch.setenv("TMUX_TMPDIR", sockets)
        # Another session keeps the server up, so has-session answers for the agent alone
        subprocess.run(["tmux", "new-session", "-d", "-s", "other", "sleep 60"], check=True)
        started = spawn_agent("t1", "go", backend="gptme", background=True, workspace=repo)
        try:
            assert started.status == "running", started.error
            deadline = time.monotonic() + 15
            while (now := check_session(started.session_id, repo)) and now.status == "running":
                assert time.monotonic() < deadline, "still running"
                time.sleep(0.1)
            assert now is not None and (now.status, now.error) == ("completed", None)
        finally:
            # The agent's session too: if this test fails it is still there
            for name in ("other", started.tmux_session or "other"):
                subprocess.run(["tmux", "kill-session", "-t", name], check=False)
