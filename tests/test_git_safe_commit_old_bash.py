"""git-safe-commit on old bash: macOS /bin/bash is 3.2, the script needs bash >= 4."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_COMMIT = REPO_ROOT / "scripts" / "git" / "git-safe-commit"

# Drop git routing and git-safe-commit settings inherited from the caller (for
# example when pytest runs inside a pre-commit hook), so the fixture and the
# script under test only ever touch tmp_path.
CLEAN_ENV = {
    k: v
    for k, v in os.environ.items()
    if not k.startswith(("GIT_", "PRE_COMMIT", "PREK"))
}


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=tmp_path, env=CLEAN_ENV, check=True, capture_output=True
        )

    git("init", "-b", "test-branch")
    git("config", "user.email", "test@test.com")
    git("config", "user.name", "Test")
    git("config", "core.hooksPath", "/dev/null")
    (tmp_path / "README.md").write_text("init")
    git("add", "README.md")
    git("commit", "-m", "init")
    return tmp_path


def test_safe_commit_runs_under_env_bash_with_version_guard():
    """macOS /bin/bash is 3.2; the script needs bash >= 4.4 (local -n, mapfile -d).

    It must not hard-code /bin/bash, and the version guard must run before the
    first bash-4-only statement.
    """
    text = SAFE_COMMIT.read_text()
    assert text.splitlines()[0] == "#!/usr/bin/env bash"
    guard = text.index('exec "$_gsc_bash" "$0" "$@"')
    # >= 4.4: namerefs need 4.3, `mapfile -d` needs 4.4.
    assert '[ "${BASH_VERSINFO[1]}" -ge 4 ]' in text[:guard]
    # First real use of each feature (the guard comment mentions them too).
    assert guard < text.index("declare -A GSC_")
    assert guard < text.index("local -n _gsc_map")
    assert guard < text.index("mapfile -d '' ")


def _bash_major(path: str) -> int:
    out = subprocess.run(
        [path, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True
    )
    return int(out.stdout.strip() or 0)


@pytest.mark.skipif(
    shutil.which("flock") is None
    or not Path("/bin/bash").exists()
    or _bash_major("/bin/bash") >= 4
    or not any(
        Path(p).exists() and _bash_major(p) >= 4
        for p in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash")
    ),
    reason="needs an old /bin/bash (macOS), a Homebrew bash >= 4, and flock",
)
def test_safe_commit_reexecs_from_old_bin_bash(git_repo: Path):
    """Invoked through bash 3.2 (macOS /bin/bash), it re-execs and commits.

    No environment marker can turn that into a false "install bash" error.
    """
    (git_repo / "test.txt").write_text("hello")
    result = subprocess.run(
        ["/bin/bash", str(SAFE_COMMIT), "test.txt", "-m", "test: old bash"],
        cwd=git_repo,
        capture_output=True,
        text=True,
        env={**CLEAN_ENV, "GIT_SAFE_COMMIT_REEXEC": "1"},
    )
    assert result.returncode == 0, result.stderr
    assert "invalid option" not in result.stderr
