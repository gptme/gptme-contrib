"""``pre-push.localGuard``: a command of the machine's own may refuse a push."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "dotfiles/.config/git/hooks/pre-push"
URL = "https://example.com/some/repo.git"


@pytest.fixture
def push(tmp_path: Path):
    """Run the hook in a small repo; ``setup`` adds git config (scope, value)."""
    repo = tmp_path / "repo"
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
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

    def run(scope: str = "", guard: Path | None = None):
        if scope:
            git("config", scope, "pre-push.localGuard", str(guard))
        proc = subprocess.run(
            [str(HOOK), "origin", URL],
            cwd=repo,
            env=env,
            input=line,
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


def test_a_repository_cannot_set_the_guard(push, tmp_path):
    proc, _ = push("--local", _guard(tmp_path, 1))
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "seen").exists()


def test_a_missing_guard_warns_and_does_not_block(push, tmp_path):
    proc, _ = push("--global", tmp_path / "gone")
    assert proc.returncode == 0, proc.stderr
    assert "not an executable file" in proc.stderr


def test_no_guard_no_output(push):
    proc, _ = push()
    assert proc.returncode == 0 and "localGuard" not in proc.stderr
