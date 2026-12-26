"""``pre-push.localGuard``: a command of the machine's own may refuse a push."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "dotfiles/.config/git/hooks/pre-push"
URL = "https://example.com/some/repo.git"


@pytest.fixture(params=[False, True], ids=["clean-caller", "agent-caller"])
def caller_environment(request, monkeypatch):
    variables = {
        "AGENT_WORKTREE_PUSH_GUARD_DENY": "1",
        "BOB_WORKTREE_PUSH_GUARD_DENY": "1",
        "BOB_AUTONOMOUS_AGENT_ID": "test-local-guard",
        "CC_SESSION_ID": "test-local-guard",
        "BOB_SKIP_REPO_PREPUSH": "1",
    }
    for key, value in variables.items():
        if request.param:
            monkeypatch.setenv(key, value)
        else:
            monkeypatch.delenv(key, raising=False)
    return variables


@pytest.fixture
def push(tmp_path: Path, caller_environment):
    """Run the hook in a small repo; ``setup`` adds git config (scope, value)."""
    repo = tmp_path / "repo"
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "LANG": "C",
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    repo.mkdir()
    (tmp_path / "gitconfig").write_text("[user]\nname = t\nemail = t@example.com\n")
    git("init", "-q", "-b", "work")
    git("-c", "core.hooksPath=/dev/null", "commit", "-q", "--allow-empty", "-m", "one")
    line = f"refs/heads/work {git('rev-parse', 'HEAD')} refs/heads/work {'0' * 40}\n"

    def run(
        scope: str = "",
        guard: Path | str | None = None,
        *,
        ref_lines: str | None = None,
    ):
        if scope:
            git("config", scope, "pre-push.localGuard", str(guard))
        proc = subprocess.run(
            [str(HOOK), "origin", URL],
            cwd=repo,
            env=env,
            input=line if ref_lines is None else ref_lines,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc, line

    return run


def _guard(tmp_path: Path, rc: int) -> Path:
    guard = tmp_path / "my guard"
    guard.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp_path}/seen"\n'
        f'env > "{tmp_path}/guard-env"\n'
        f'cat >> "{tmp_path}/seen"\nexit {rc}\n'
    )
    guard.chmod(0o755)
    return guard


@pytest.mark.parametrize("rc", [0, 3])
def test_the_guard_sees_the_push_and_its_exit_code_decides(push, tmp_path, rc):
    proc, line = push("--global", _guard(tmp_path, rc))
    assert (tmp_path / "seen").read_text() == f"origin\n{URL}\n{line}"
    assert proc.returncode == (1 if rc else 0), proc.stderr
    assert ("refused by" in proc.stderr) is bool(rc)


@pytest.mark.parametrize("rc", [0, 3])
def test_guard_can_decide_without_reading_stdin(push, tmp_path, rc):
    guard = tmp_path / "argument-only-guard"
    guard.write_text(f'#!/bin/sh\n[ "$1" = origin ] || exit 9\nexit {rc}\n')
    guard.chmod(0o755)
    # One real pre-push ref tuple larger than the pipe buffer makes the writer
    # hit EPIPE when the guard exits without reading, without a timing loop.
    _, line = push()
    line = line.replace("refs/heads/work ", "refs/heads/" + "x" * 65536 + " ", 1)
    proc, _ = push("--global", guard, ref_lines=line)
    assert proc.returncode == (1 if rc else 0), proc.stderr
    assert ("refused by" in proc.stderr) is bool(rc)


def test_guard_environment_is_isolated(push, tmp_path, caller_environment):
    proc, _ = push("--global", _guard(tmp_path, 0))
    assert proc.returncode == 0, proc.stderr
    env = dict(
        line.split("=", 1) for line in (tmp_path / "guard-env").read_text().splitlines()
    )
    assert not caller_environment.keys() & env.keys()
    assert env["HOME"] == str(tmp_path)


def test_a_repository_cannot_set_the_guard(push, tmp_path):
    proc, _ = push("--local", _guard(tmp_path, 1))
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "seen").exists()


@pytest.mark.parametrize("setting", ["./scripts/check-push", "scripts/check-push"])
def test_relative_guard_cannot_run_repository_code(push, tmp_path, setting):
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir()
    guard = scripts / "check-push"
    guard.write_text(f'#!/bin/sh\ntouch "{tmp_path}/repo-code-ran"\nexit 0\n')
    guard.chmod(0o755)
    proc, _ = push("--global", setting)
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "repo-code-ran").exists()
    assert "must be an absolute path" in proc.stderr


def test_a_missing_guard_warns_and_does_not_block(push, tmp_path):
    proc, _ = push("--global", tmp_path / "gone")
    assert proc.returncode == 0, proc.stderr
    assert "not an executable file" in proc.stderr


def test_no_guard_no_output(push):
    proc, _ = push()
    assert proc.returncode == 0 and "localGuard" not in proc.stderr
