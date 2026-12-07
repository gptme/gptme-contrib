"""git-safe-commit on old bash: macOS /bin/bash is 3.2, the script needs bash >= 4."""

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_COMMIT = REPO_ROOT / "scripts" / "git" / "git-safe-commit"


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "test-branch")
    git("config", "user.email", "test@test.com")
    git("config", "user.name", "Test")
    git("config", "core.hooksPath", "/dev/null")
    (tmp_path / "README.md").write_text("init")
    git("add", "README.md")
    git("commit", "-m", "init")
    return tmp_path


def test_safe_commit_runs_under_env_bash_with_version_guard():
    """macOS /bin/bash is 3.2; the script needs bash >= 4 (declare -A, local -n).

    It must not hard-code /bin/bash, and the version guard must run before the
    first bash-4-only statement.
    """
    text = SAFE_COMMIT.read_text()
    assert text.splitlines()[0] == "#!/usr/bin/env bash"
    guard = text.index('"${BASH_VERSINFO[0]}" -lt 4')
    assert guard < text.index("declare -A")
    assert guard < text.index("local -n")


def test_safe_commit_reexec_guard_not_leaked_to_hooks(git_repo: Path):
    """The re-exec loop guard is unset before hooks and nested runs start."""
    hooks = git_repo / "hooks"
    hooks.mkdir()
    seen = git_repo / "hook-env.txt"
    hook = hooks / "commit-msg"
    hook.write_text(
        f'#!/bin/sh\necho "reexec=${{GIT_SAFE_COMMIT_REEXEC-unset}}" > "{seen}"\n'
    )
    hook.chmod(0o755)
    subprocess.run(
        ["git", "config", "core.hooksPath", str(hooks)],
        cwd=git_repo,
        check=True,
        capture_output=True,
    )
    (git_repo / "test.txt").write_text("hello")

    result = subprocess.run(
        [str(SAFE_COMMIT), "test.txt", "-m", "test: guard env"],
        cwd=git_repo,
        capture_output=True,
        text=True,
        env={**os.environ, "GIT_SAFE_COMMIT_REEXEC": "1"},
    )
    assert result.returncode == 0, result.stderr
    assert seen.read_text().strip() == "reexec=unset"


def _bash_major(path: str) -> int:
    out = subprocess.run(
        [path, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True
    )
    return int(out.stdout.strip() or 0)


@pytest.mark.skipif(
    not Path("/bin/bash").exists()
    or _bash_major("/bin/bash") >= 4
    or not any(
        Path(p).exists() and _bash_major(p) >= 4
        for p in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash")
    ),
    reason="needs an old /bin/bash (macOS) plus a Homebrew bash >= 4",
)
def test_safe_commit_reexecs_from_old_bin_bash(git_repo: Path):
    """Invoked through bash 3.2 (macOS /bin/bash), it re-execs and commits."""
    (git_repo / "test.txt").write_text("hello")
    result = subprocess.run(
        ["/bin/bash", str(SAFE_COMMIT), "test.txt", "-m", "test: old bash"],
        cwd=git_repo,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "invalid option" not in result.stderr
