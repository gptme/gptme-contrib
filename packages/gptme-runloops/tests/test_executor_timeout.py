"""A timed-out agent CLI is stopped together with the tools it started.

These run real processes: a fake ``claude``/``grok``/``codex`` on PATH that prints
a line, starts a background tool that edits the workspace later, and hangs.
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from gptme_runloops.utils.execution import run_captured
from gptme_runloops.utils.executor import get_executor

AGENT = """#!/bin/bash
echo "partial progress"
( sleep 3; touch "$PWD/late-edit" ) &
touch "$PWD/started"
sleep 60
"""


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "grok", "codex"):
        (bin_dir / name).write_text(AGENT)
        (bin_dir / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _wait_for(path: Path, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} never appeared"
        time.sleep(0.02)


def _assert_no_late_edit(workspace: Path) -> None:
    assert (workspace / "started").exists(), "the fake agent never ran"
    time.sleep(3.5)
    assert not (workspace / "late-edit").exists(), "a tool outlived the timeout"


@pytest.mark.parametrize("backend", ["claude-code", "grok-build"])
def test_execute_timeout_stops_tools_and_prints_partial_output(
    backend, workspace, capfd
):
    result = get_executor(backend).execute("do work", workspace, timeout=2)

    assert result.timed_out and result.exit_code == 124
    _assert_no_late_edit(workspace)
    assert "partial progress" in capfd.readouterr().out


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
def test_run_once_timeout_stops_tools_and_keeps_stdout_clean(backend, workspace, capfd):
    result = get_executor(backend).run_once("do work", workspace, timeout=2)

    assert result.timed_out and result.exit_code == 124
    _assert_no_late_edit(workspace)
    captured = capfd.readouterr()
    assert "partial progress" in captured.err
    assert captured.out == "", "stdout belongs to the run CLI's JSON"


def test_sigterm_to_the_loop_stops_the_agent(workspace):
    """The agent has its own session, so ``timeout N gptme-runloops`` misses it."""
    code = (
        "import sys; from pathlib import Path\n"
        "from gptme_runloops.utils.executor import get_executor\n"
        "get_executor('claude-code').execute('x', Path(sys.argv[1]), timeout=60)\n"
    )
    loop = subprocess.Popen([sys.executable, "-c", code, str(workspace)])
    try:
        _wait_for(workspace / "started")
        loop.send_signal(signal.SIGTERM)
        assert loop.wait(timeout=20) == -signal.SIGTERM
    finally:
        loop.kill()
        loop.wait()
    _assert_no_late_edit(workspace)


def test_run_captured_restores_signal_handlers(tmp_path):
    before = signal.getsignal(signal.SIGTERM)
    run_captured(["true"], cwd=tmp_path, env=dict(os.environ), timeout=20)
    assert signal.getsignal(signal.SIGTERM) is before


def test_sigterm_during_the_timeout_cleanup_does_not_stop_the_kill(workspace):
    """A tool that ignores SIGTERM still gets SIGKILL when a signal lands meanwhile."""
    agent = (
        "trap 'touch got-term' TERM; touch started\n"
        "( trap '' TERM; sleep 6; touch late-edit ) &\n"
        "while :; do sleep 0.1; done\n"
    )
    code = (
        "import os, sys; from pathlib import Path\n"
        "from gptme_runloops.utils import execution as e\n"
        "e._kill_process_group.__defaults__ = (2.0,)\n"
        "e.run_captured(['bash', '-c', sys.argv[2]], cwd=Path(sys.argv[1]),"
        " env=dict(os.environ), timeout=1)\n"
    )
    loop = subprocess.Popen([sys.executable, "-c", code, str(workspace), agent])
    try:
        _wait_for(workspace / "got-term")
        loop.send_signal(signal.SIGTERM)
        assert loop.wait(timeout=20) == -signal.SIGTERM
    finally:
        loop.kill()
        loop.wait()
    time.sleep(6)
    assert not (workspace / "late-edit").exists(), "the interrupted kill left a tool"


def test_sigterm_after_ctrl_c_does_not_stop_the_kill(workspace):
    """Ctrl-C starts the cleanup; a SIGTERM during it must wait for the SIGKILL."""
    agent = (
        "trap 'touch got-term' TERM; touch started\n"
        "( trap '' TERM; sleep 6; touch late-edit ) &\n"
        "while :; do sleep 0.1; done\n"
    )
    code = (
        "import os, sys; from pathlib import Path\n"
        "from gptme_runloops.utils import execution as e\n"
        "e._kill_process_group.__defaults__ = (2.0,)\n"
        "e.run_captured(['bash', '-c', sys.argv[2]], cwd=Path(sys.argv[1]),"
        " env=dict(os.environ), timeout=60)\n"
    )
    loop = subprocess.Popen([sys.executable, "-c", code, str(workspace), agent])
    try:
        _wait_for(workspace / "started")
        loop.send_signal(signal.SIGINT)
        _wait_for(workspace / "got-term")
        loop.send_signal(signal.SIGTERM)
        assert loop.wait(timeout=20) == -signal.SIGTERM
    finally:
        loop.kill()
        loop.wait()
    time.sleep(6)
    assert not (workspace / "late-edit").exists(), "the interrupted kill left a tool"


def test_run_captured_returns_output(tmp_path):
    r = run_captured(
        ["bash", "-c", "echo out; echo err >&2; exit 3"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout=20,
    )
    assert (r.returncode, r.stdout, r.stderr) == (3, "out\n", "err\n")


def test_run_captured_gives_no_stdin():
    """The caller's stdin is a pipe held open here, so inheriting it would block."""
    code = (
        "import os; from pathlib import Path\n"
        "from gptme_runloops.utils.execution import run_captured\n"
        "run_captured(['cat'], cwd=Path('/'), env=dict(os.environ), timeout=5)\n"
    )
    with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE) as loop:
        assert loop.wait(timeout=30) == 0


def test_timeout_is_bounded_when_a_detached_process_holds_the_pipe(tmp_path):
    """A descendant that left the group must not hang the timeout path."""
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as e:
        run_captured(
            ["bash", "-c", "echo partial; setsid sleep 40 & sleep 60"],
            cwd=tmp_path,
            env=dict(os.environ),
            timeout=1,
        )
    assert time.monotonic() - start < 30
    assert e.value.stdout == "partial\n"


def test_sigterm_between_the_timeout_and_the_hold_still_kills(workspace):
    """gptme/gptme-contrib#3812 review: that SIGTERM skipped the kill altogether."""
    agent = "touch started; ( sleep 4; touch late-edit ) & wait\n"
    code = (
        "import os, signal, sys; from contextlib import contextmanager\n"
        "from pathlib import Path\n"
        "from gptme_runloops.utils import execution as e\n"
        "original = e._sigterm_raises\n"
        "@contextmanager\n"
        "def signal_first():\n"
        "    with original() as hold:\n"
        "        def late_hold():\n"
        "            if not sent:\n"
        "                sent.append(1)\n"
        "                os.kill(os.getpid(), signal.SIGTERM)\n"
        "            hold()\n"
        "        sent = []\n"
        "        yield late_hold\n"
        "e._sigterm_raises = signal_first\n"
        "e.run_captured(['bash', '-c', sys.argv[2]], cwd=Path(sys.argv[1]),"
        " env=dict(os.environ), timeout=1)\n"
    )
    loop = subprocess.run(
        [sys.executable, "-c", code, str(workspace), agent], timeout=20
    )
    assert loop.returncode == -signal.SIGTERM
    assert (workspace / "started").exists()
    time.sleep(4)
    assert not (workspace / "late-edit").exists(), "the timed-out agent kept running"
