from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUNNERS = ROOT / "scripts" / "runs" / "autonomous"


def _write_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _copy_runner(
    name: str, workspace: Path, replacements: dict[str, str] | None = None
) -> Path:
    runner = workspace / "scripts" / "runs" / "autonomous" / name
    runner.parent.mkdir(parents=True, exist_ok=True)
    content = (RUNNERS / name).read_text()
    for old, new in (replacements or {}).items():
        assert old in content
        content = content.replace(old, new)
    runner.write_text(content)
    runner.chmod(0o755)
    return runner


def _clean_environment(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    temp_dir = tmp_path / "tmp"
    home.mkdir()
    temp_dir.mkdir()
    env = os.environ.copy()
    env.update({"HOME": str(home), "TMPDIR": str(temp_dir)})
    env.pop("INVOCATION_ID", None)
    return env


def test_gptme_manual_run_allows_unset_invocation_id_under_nounset(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    runner = _copy_runner(
        "autonomous-run.sh",
        workspace,
        {
            'AGENT_NAME="YourAgent"': 'AGENT_NAME="TestAgent"',
            'WORKSPACE="/path/to/your/workspace"': f'WORKSPACE="{workspace}"',
        },
    )
    call_log = tmp_path / "gptme-call.log"
    _write_executable(
        workspace / "bin" / "gptme",
        # gptme sends a file's text only for @path, a bare path as it stands
        '#!/bin/sh\ncase "$2" in\n'
        '@*) cat "${2#@}" ;;\n*) echo "$2" ;;\nesac > "$GPTME_CALL_LOG"\n',
    )
    env = _clean_environment(tmp_path)
    env["GPTME_CALL_LOG"] = str(call_log)

    result = subprocess.run(
        ["bash", "-u", str(runner)],
        cwd=workspace,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout
    assert "**Run Type**: Manual" in call_log.read_text()
    assert "Autonomous run completed successfully" in result.stdout


def _prepare_cc_runner(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner = _copy_runner(
        "autonomous-run-cc.sh",
        workspace,
        {'AGENT_NAME="YourAgent"': 'AGENT_NAME="TestAgent"'},
    )
    _write_executable(
        workspace / "scripts" / "build-system-prompt.sh",
        '#!/bin/sh\nprintf "test system prompt\\n"\n',
    )
    _write_executable(
        workspace / "bin" / "git",
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$GIT_CALL_LOG"\n',
    )
    _write_executable(
        workspace / "bin" / "claude",
        """#!/bin/sh
if [ -n "${CLAUDE_ARGS_LOG:-}" ]; then
    printf '%s\n' "$@" > "$CLAUDE_ARGS_LOG"
fi
if [ "${CLAUDE_MODE:-exit}" = "result-then-hang" ]; then
    printf '%s\n' '{"type":"result","subtype":"success","is_error":false}'
    sleep 30
elif [ "${CLAUDE_MODE:-exit}" = "silent" ]; then
    printf '%s\n' '{"type":"system","subtype":"init"}'
    sleep 30
elif [ "${CLAUDE_MODE:-exit}" = "hold" ]; then
    : > "$CLAUDE_STARTED_FILE"
    while [ ! -f "$CLAUDE_RELEASE_FILE" ]; do
        sleep 0.02
    done
elif [ "${CLAUDE_MODE:-exit}" = "spin" ]; then
    while :; do :; done
fi
exit "${CLAUDE_EXIT_CODE:-0}"
""",
    )
    env = _clean_environment(tmp_path)
    git_log = tmp_path / "git-call.log"
    env["GIT_CALL_LOG"] = str(git_log)
    return runner, git_log, env


@pytest.mark.parametrize(
    ("mode", "claude_exit", "runner_args", "expected_exit", "expected_log"),
    [
        ("exit", "17", [], 17, "finished (exit: 17)"),
        ("spin", "0", ["--timeout", "0.05"], 124, "timed out after 0.05s"),
    ],
)
def test_cc_failure_paths_still_push_and_log_completion(
    tmp_path: Path,
    mode: str,
    claude_exit: str,
    runner_args: list[str],
    expected_exit: int,
    expected_log: str,
) -> None:
    runner, git_log, env = _prepare_cc_runner(tmp_path)
    env.update({"CLAUDE_MODE": mode, "CLAUDE_EXIT_CODE": claude_exit})

    result = subprocess.run(
        [str(runner), *runner_args],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )

    assert result.returncode == expected_exit, result.stdout
    assert "push origin master" in git_log.read_text().splitlines()
    assert expected_log in result.stdout
    assert f"finished (exit: {expected_exit})" in result.stdout


WATCHDOG_MODULE = (
    ROOT
    / "packages"
    / "gptme-runloops"
    / "src"
    / "gptme_runloops"
    / "claude_watchdog.py"
)


def _enable_watchdog(env: dict[str, str]) -> None:
    env.update(
        {
            "AGENT_CLAUDE_WATCHDOG": "1",
            "AGENT_CLAUDE_WATCHDOG_CMD": f"{sys.executable} {WATCHDOG_MODULE}",
            "AGENT_CLAUDE_WATCHDOG_IDLE_FREE": "0.5",
            "AGENT_CLAUDE_WATCHDOG_GRACE": "0.5",
            "AGENT_CLAUDE_WATCHDOG_KILL_AFTER": "1",
            "AGENT_CLAUDE_WATCHDOG_POLL": "0.05",
        }
    )


def test_cc_runner_without_watchdog_keeps_claude_args(tmp_path: Path) -> None:
    runner, _, env = _prepare_cc_runner(tmp_path)
    args_log = tmp_path / "claude-args.log"
    env["CLAUDE_ARGS_LOG"] = str(args_log)
    env.pop("AGENT_CLAUDE_WATCHDOG", None)

    result = subprocess.run(
        [str(runner)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )

    assert result.returncode == 0, result.stdout
    args = args_log.read_text().splitlines()
    assert args[:2] == ["-p", "--dangerously-skip-permissions"]
    assert "--output-format" not in args
    assert "watchdog" not in result.stdout.lower()


@pytest.mark.parametrize(
    ("mode", "expected_exit", "expected_outcome", "expected_log"),
    [
        ("result-then-hang", 0, "ok", None),
        ("silent", 75, "hang", "Session outcome: hang (stopped by watchdog)"),
    ],
)
def test_cc_runner_watchdog_records_verdict(
    tmp_path: Path,
    mode: str,
    expected_exit: int,
    expected_outcome: str,
    expected_log: str | None,
) -> None:
    runner, git_log, env = _prepare_cc_runner(tmp_path)
    args_log = tmp_path / "claude-args.log"
    env.update({"CLAUDE_MODE": mode, "CLAUDE_ARGS_LOG": str(args_log)})
    _enable_watchdog(env)

    start = time.monotonic()
    result = subprocess.run(
        [str(runner)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=20,
    )

    assert time.monotonic() - start < 10, "fake session was not stopped early"
    assert result.returncode == expected_exit, result.stdout
    assert "Hang watchdog enabled" in result.stdout
    assert "--output-format\nstream-json\n--verbose" in args_log.read_text()
    verdict_lines = [
        line for line in result.stdout.splitlines() if "Watchdog verdict: " in line
    ]
    assert len(verdict_lines) == 1, result.stdout
    verdict = json.loads(verdict_lines[0].split("Watchdog verdict: ", 1)[1])
    assert verdict["outcome"] == expected_outcome
    if expected_log:
        assert expected_log in result.stdout
    assert "push origin master" in git_log.read_text().splitlines()
    assert f"finished (exit: {expected_exit})" in result.stdout


def test_cc_runner_watchdog_missing_command_fails_loudly(tmp_path: Path) -> None:
    runner, _, env = _prepare_cc_runner(tmp_path)
    env.update(
        {
            "AGENT_CLAUDE_WATCHDOG": "1",
            "AGENT_CLAUDE_WATCHDOG_CMD": "no-such-watchdog-command",
        }
    )

    result = subprocess.run(
        [str(runner)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )

    assert result.returncode == 2, result.stdout
    assert "no-such-watchdog-command' was not found" in result.stdout


def test_cc_runner_lock_excludes_overlapping_processes(tmp_path: Path) -> None:
    runner, _, env = _prepare_cc_runner(tmp_path)
    started = tmp_path / "claude-started"
    release = tmp_path / "claude-release"
    env.update(
        {
            "CLAUDE_MODE": "hold",
            "CLAUDE_STARTED_FILE": str(started),
            "CLAUDE_RELEASE_FILE": str(release),
        }
    )

    first = subprocess.Popen(
        [str(runner)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 5
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.exists(), "first runner did not reach Claude"

        second = subprocess.run(
            [str(runner)],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=5,
        )

        assert second.returncode == 1
        assert "Another autonomous run is active" in second.stdout
    finally:
        release.touch()
        first_stdout, _ = first.communicate(timeout=5)

    assert first.returncode == 0, first_stdout

    third = subprocess.run(
        [str(runner)],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=5,
    )
    assert third.returncode == 0, third.stdout


def test_autonomous_loop_direct_mode_runs_n_times(tmp_path: Path) -> None:
    """Tier-0 direct mode (-d) runs the run script N times without systemd."""
    workspace = tmp_path / "workspace"
    loop = _copy_runner("autonomous-loop.sh", workspace)
    call_log = tmp_path / "runs.log"
    run_script = workspace / "run.sh"
    _write_executable(run_script, f'#!/bin/bash\necho run >> "{call_log}"\n')

    env = _clean_environment(tmp_path)
    env["AGENT_LOOP_COOLDOWN"] = "0"
    result = subprocess.run(
        [str(loop), "-d", "-r", str(run_script), "-n", "2"],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout
    assert "Mode: direct" in result.stdout
    assert call_log.read_text().count("run") == 2


def test_autonomous_loop_direct_mode_continues_on_failure(tmp_path: Path) -> None:
    """A non-zero run exit is one failed session, not a loop abort."""
    workspace = tmp_path / "workspace"
    loop = _copy_runner("autonomous-loop.sh", workspace)
    run_script = workspace / "fail.sh"
    _write_executable(run_script, "#!/bin/bash\nexit 1\n")

    env = _clean_environment(tmp_path)
    env["AGENT_LOOP_COOLDOWN"] = "0"
    result = subprocess.run(
        [str(loop), "-d", "-r", str(run_script), "-n", "2"],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )
    # Loop completes its requested runs even though every session failed.
    assert result.returncode == 0, result.stdout
    assert "2 failed to start" in result.stdout


def test_autonomous_loop_direct_mode_errors_without_run_script(tmp_path: Path) -> None:
    """Direct mode with no resolvable run command fails loudly (exit 1)."""
    workspace = tmp_path / "workspace"
    loop = _copy_runner("autonomous-loop.sh", workspace)

    env = _clean_environment(tmp_path)
    result = subprocess.run(
        [str(loop), "-d", "-n", "1"],
        cwd=str(tmp_path / "home"),
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
    )
    assert result.returncode == 1
    assert "could not find an autonomous run script" in result.stdout
