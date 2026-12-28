"""Tests for scripts/git/setup-shared-checkout.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "scripts"
    / "git"
    / "setup-shared-checkout.sh"
)

pytestmark = pytest.mark.skipif(
    shutil.which("flock") is None, reason="flock is required by the commit hook"
)


# Global/system git config (core.hooksPath, init.templateDir) must not change
# which hook runs, for setup and for the git calls the tests make.
_ISOLATED = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_ISOLATED},
    ).stdout.strip()


def _run(repo: Path, *args: str, home: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home), **_ISOLATED}
    return subprocess.run(
        ["bash", str(SCRIPT), *args, str(repo)],
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.fixture(autouse=True)
def isolate_git_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    # These real-Git fixtures can run inside a commit hook. Never let a fixture's
    # git init/config follow the parent hook's repository/index routing.
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    return path


def test_check_reports_missing_then_setup_fixes_everything(
    repo: Path, tmp_path: Path
) -> None:
    before = _run(repo, "--check", home=tmp_path)
    assert before.returncode == 1
    assert "missing: git config safety.sharedCheckout true" in before.stdout

    setup = _run(repo, home=tmp_path)
    assert setup.returncode == 0, setup.stderr
    assert _git(repo, "config", "--bool", "safety.sharedCheckout") == "true"
    assert _git(repo, "config", "pull.ff") == "only"
    assert _git(repo, "config", "rebase.autoStash") == "false"
    assert _git(repo, "config", "merge.autoStash") == "false"

    after = _run(repo, "--check", home=tmp_path)
    assert after.returncode == 0, after.stdout
    assert "ok:" in after.stdout


@pytest.mark.skipif(
    shutil.which("prek") is None and shutil.which("pre-commit") is None,
    reason="needs prek or pre-commit to run a hook",
)
def test_hook_runs_hooks_without_stashing_unstaged_changes(
    repo: Path, tmp_path: Path
) -> None:
    """While hooks run, another session's unstaged edit stays in the tree.

    A plain `prek install` / `pre-commit install` hook stashes unstaged changes
    around the run; the probe hook below would then not see the edit.
    """
    (repo / ".pre-commit-config.yaml").write_text(
        "repos:\n"
        "  - repo: local\n"
        "    hooks:\n"
        "      - id: sees-unstaged-edit\n"
        "        name: sees unstaged edit\n"
        "        entry: sh -c 'grep -q other-session-edit shared.txt && touch hook-saw-edit'\n"
        "        language: system\n"
        "        pass_filenames: false\n"
        "        always_run: true\n"
    )
    (repo / "shared.txt").write_text("committed\n")
    _git(repo, "add", ".pre-commit-config.yaml", "shared.txt")
    _git(repo, "commit", "-q", "--no-verify", "-m", "init")
    assert _run(repo, home=tmp_path).returncode == 0

    (repo / "shared.txt").write_text("committed\nother-session-edit\n")  # unstaged
    (repo / "mine.txt").write_text("mine\n")
    _git(repo, "add", "mine.txt")
    _git(repo, "commit", "-q", "-m", "mine")

    assert (repo / "hook-saw-edit").exists(), "hooks ran on a stashed tree"
    assert "other-session-edit" in (repo / "shared.txt").read_text()
    assert _git(repo, "stash", "list") == ""
    assert _git(repo, "show", "--name-only", "--format=", "HEAD") == "mine.txt"


def test_git_safe_commit_accepts_the_installed_wrapper(
    repo: Path, tmp_path: Path
) -> None:
    """git-safe-commit relaxes its untracked-files guard only for hooks it
    knows don't stash; the setup wrapper must count as one."""
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    assert _run(repo, home=tmp_path).returncode == 0
    (repo / "other-session-new-file.txt").write_text("not mine\n")
    (repo / "mine.txt").write_text("mine\n")
    result = subprocess.run(
        [str(SCRIPT.with_name("git-safe-commit")), "mine.txt", "-m", "mine"],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(tmp_path), **_ISOLATED},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(repo, "show", "--name-only", "--format=", "HEAD") == "mine.txt"
    assert (repo / "other-session-new-file.txt").exists()


def test_existing_hook_is_kept_and_rerun_is_idempotent(
    repo: Path, tmp_path: Path
) -> None:
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "pre-commit").write_text("#!/bin/sh\nexit 0\n")

    assert _run(repo, home=tmp_path).returncode == 0
    backups = list(hooks.glob("pre-commit.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_text() == "#!/bin/sh\nexit 0\n"

    rerun = _run(repo, home=tmp_path)
    assert rerun.returncode == 0
    assert "installed" not in rerun.stdout
    assert len(list(hooks.glob("pre-commit.bak.*"))) == 1


def test_hook_path_is_home_relative_when_contrib_is_under_home(
    repo: Path, tmp_path: Path
) -> None:
    # A copy of the scripts under a temporary HOME, independent of where this
    # checkout lives (CI may clone to /src, whose parent is /).
    home = tmp_path / "home"
    scripts = home / "src" / "gptme-contrib" / "scripts" / "git"
    scripts.mkdir(parents=True)
    for name in ("setup-shared-checkout.sh", "pre-commit-auto-stage"):
        shutil.copy2(SCRIPT.with_name(name), scripts / name)
    env = {**os.environ, "HOME": str(home), **_ISOLATED}
    result = subprocess.run(
        ["bash", str(scripts / "setup-shared-checkout.sh"), str(repo)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    hook = (repo / ".git" / "hooks" / "pre-commit").read_text()
    assert 'HOOK="$HOME/src/gptme-contrib/scripts/git/pre-commit-auto-stage"' in hook


def test_hook_path_with_shell_metacharacters_is_escaped(
    repo: Path, tmp_path: Path
) -> None:
    """A checkout path like `contrib$(touch pwned)` must not run code in the hook."""
    contrib = tmp_path / 'odd $(touch pwned) `x` "q"' / "scripts" / "git"
    contrib.mkdir(parents=True)
    for name in (
        "setup-shared-checkout.sh",
        "pre-commit-auto-stage",
        "git-safe-commit",
    ):
        shutil.copy2(SCRIPT.with_name(name), contrib / name)
    env = {**os.environ, "HOME": str(tmp_path / "home"), **_ISOLATED}
    result = subprocess.run(
        ["bash", str(contrib / "setup-shared-checkout.sh"), str(repo)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    (repo / "mine.txt").write_text("mine\n")
    (repo / "untracked-by-someone-else.txt").write_text("x\n")
    commit = subprocess.run(
        [str(contrib / "git-safe-commit"), "mine.txt", "-m", "mine"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
    )
    assert commit.returncode == 0, commit.stdout + commit.stderr
    assert not (repo / "pwned").exists() and not (Path.cwd() / "pwned").exists()


def test_hook_path_is_absolute_outside_home(repo: Path, tmp_path: Path) -> None:
    home = tmp_path / "elsewhere"
    home.mkdir()
    assert _run(repo, home=home).returncode == 0
    hook = (repo / ".git" / "hooks" / "pre-commit").read_text()
    assert f'HOOK="{SCRIPT.with_name("pre-commit-auto-stage")}"' in hook


def test_installs_into_the_common_dir_from_a_linked_worktree(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(worktree))
    assert _run(worktree, home=tmp_path).returncode == 0
    assert (repo / ".git" / "hooks" / "pre-commit").exists()


def test_hooks_path_makes_setup_fail_loudly(repo: Path, tmp_path: Path) -> None:
    _git(repo, "config", "core.hooksPath", ".githooks")
    result = _run(repo, home=tmp_path)
    assert result.returncode == 1
    assert "core.hooksPath" in result.stderr
    # The config part still applied.
    assert _git(repo, "config", "--bool", "safety.sharedCheckout") == "true"


def test_non_executable_hook_is_reported_and_repaired(
    repo: Path, tmp_path: Path
) -> None:
    assert _run(repo, home=tmp_path).returncode == 0
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.chmod(0o644)
    check = _run(repo, "--check", home=tmp_path)
    assert check.returncode == 1 and "executable bit" in check.stdout
    assert _run(repo, home=tmp_path).returncode == 0
    assert os.access(hook, os.X_OK)


def test_per_worktree_override_is_detected_and_fixed(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "config", "--worktree", "rebase.autoStash", "true")
    check = _run(repo, "--check", home=tmp_path)
    assert check.returncode == 1
    assert "rebase.autoStash false (effective: true from worktree" in check.stdout
    assert _run(repo, home=tmp_path).returncode == 0
    assert _git(repo, "config", "--type=bool", "--get", "rebase.autoStash") == "false"
    assert _run(repo, "--check", home=tmp_path).returncode == 0


def test_rejects_non_repo(tmp_path: Path) -> None:
    result = _run(tmp_path, home=tmp_path)
    assert result.returncode == 2
    assert "not a git repository" in result.stderr


@pytest.mark.parametrize("entrypoint", ["main", "linked"])
@pytest.mark.parametrize("target", ["linked", "missing"])
@pytest.mark.parametrize("check", [True, False])
@pytest.mark.parametrize("symlink_repo", [False, True])
def test_shared_core_worktree_is_refused_without_mutation(
    repo: Path,
    tmp_path: Path,
    entrypoint: str,
    target: str,
    check: bool,
    symlink_repo: bool,
) -> None:
    if symlink_repo:
        alias = tmp_path / "repo alias"
        alias.symlink_to(repo, target_is_directory=True)
        repo = alias
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    linked = tmp_path / "linked checkout"
    _git(repo, "worktree", "add", "-q", "--detach", str(linked))
    assert _run(repo, home=tmp_path).returncode == 0
    config = repo / ".git" / "config"
    destination = linked if target == "linked" else tmp_path / "missing checkout"
    _git(repo, "config", "--local", "core.worktree", str(destination))
    before = config.read_bytes()
    root = repo if entrypoint == "main" else linked
    result = _run(root, *(["--check"] if check else []), home=tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "core.worktree" in result.stderr
    assert str(config.resolve()) in result.stderr
    assert "Do not restore" in result.stderr
    assert "--no-verify" in result.stderr
    assert "--unset-all core.worktree" in result.stderr
    assert "uv older than 0.11.8" in result.stderr
    assert config.read_bytes() == before
    assert "ok:" not in result.stdout


def test_submodule_core_worktree_is_not_a_shared_config_leak(
    repo: Path, tmp_path: Path
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q")
    _git(
        source,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
    )
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(source),
        "sub",
    )
    sub = repo / "sub"
    config = repo / ".git" / "modules" / "sub" / "config"
    before = config.read_bytes()
    assert _git(sub, "config", "--get", "core.worktree")
    assert _run(sub, home=tmp_path).returncode == 0
    assert _run(sub, "--check", home=tmp_path).returncode == 0
    # Setup changes its safety settings, but must preserve core.worktree.
    assert _git(sub, "config", "--get", "core.worktree") == "../../../sub"
    assert b"worktree = ../../../sub" in before


@pytest.mark.parametrize("gitdir_name", ["metadata", ".git"])
def test_separate_git_dir_core_worktree_is_preserved(
    tmp_path: Path, gitdir_name: str
) -> None:
    repo = tmp_path / "checkout"
    gitdir = tmp_path / gitdir_name
    repo.mkdir()
    _git(repo, "init", "-q", "--separate-git-dir", str(gitdir))
    _git(repo, "config", "core.worktree", str(repo))
    before_setup = (gitdir / "config").read_bytes()
    # The basename heuristic also refuses a separate Git dir named .git.
    expected = 1 if gitdir_name == ".git" else 0
    assert _run(repo, home=tmp_path).returncode == expected
    if expected:
        assert (gitdir / "config").read_bytes() == before_setup
    before = (gitdir / "config").read_bytes()
    assert _run(repo, "--check", home=tmp_path).returncode == expected
    assert (gitdir / "config").read_bytes() == before
    assert _git(repo, "config", "core.worktree") == str(repo)


def test_per_worktree_core_worktree_is_not_a_shared_config_leak(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "config", "extensions.worktreeConfig", "true")
    _git(repo, "config", "--worktree", "core.worktree", str(repo))
    assert _run(repo, home=tmp_path).returncode == 0
    assert _run(repo, "--check", home=tmp_path).returncode == 0
    assert _git(repo, "config", "--worktree", "core.worktree") == str(repo)


def test_shared_core_worktree_equal_to_main_is_warned_not_removed(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "config", "core.worktree", str(repo))
    before = (repo / ".git" / "config").read_bytes()
    result = _run(repo, "--check", home=tmp_path)
    assert result.returncode == 1
    assert "core.worktree is set" in result.stderr
    assert (repo / ".git" / "config").read_bytes() == before
