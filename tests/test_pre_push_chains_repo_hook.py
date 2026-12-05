"""The global pre-push hook must run the repository's own ``.git/hooks/pre-push``.

``core.hooksPath`` replaces ``<git-dir>/hooks`` wholesale, so a repo-local
pre-push (Bob's brain keeps the gate-authority push guard there) was never run
once a global hooksPath was installed (ErikBjare/bob#1810, session 266d).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "dotfiles" / ".config" / "git" / "hooks" / "pre-push"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path, local_hook: str | None) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "remote", "add", "origin", str(tmp_path / "nonexistent.git"))
    (repo / "f").write_text("x\n")
    _git(repo, "add", "f")
    # Global hooksPath of the real machine would reject the fixture commit.
    _git(repo, "-c", "commit.gpgSign=false", "commit", "--no-verify", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    if local_hook is not None:
        path = repo / ".git" / "hooks" / "pre-push"
        path.write_text(local_hook)
        path.chmod(0o755)
    return repo, head


def _run(
    repo: Path,
    head: str,
    env: dict[str, str] | None = None,
    *,
    hook: Path = HOOK,
    url: str = "git@example.com:o/r.git",
    stdin: str | None = None,
):
    # A feature-branch push to a non-origin remote name keeps the unrelated
    # master/force-reset guards out of the way.
    line = f"refs/heads/feat {head} refs/heads/feat {'0' * 40}\n"
    full_env = {
        **os.environ,
        "COORDINATION_DB": str(repo.parent / "coord.db"),
        "AGENT_WORKSPACE": str(repo.parent),
        **(env or {}),
    }
    for var in (
        "BOB_SKIP_REPO_PREPUSH",
        "BOB_SKIP_PREPUSH_TESTS",
        "BOB_SKIP_GLOBAL_PREPUSH",
    ):
        if not env or var not in env:
            full_env.pop(var, None)
    return subprocess.run(
        [str(hook), "mirror", url],
        cwd=repo,
        input=line if stdin is None else stdin,
        capture_output=True,
        text=True,
        timeout=60,
        env=full_env,
    )


RECORDER = """#!/bin/bash
cat > "$(dirname "$0")/../recorded-stdin"
printf '%s|%s|%s|%s\\n' "$1" "$2" "${BOB_SKIP_PREPUSH_TESTS-unset}" \\
    "${BOB_SKIP_REPO_PREPUSH-unset}" > "$(dirname "$0")/../recorded-env"
exit ${LOCAL_HOOK_RC:-0}
"""


def test_repo_local_hook_runs_with_args_and_stdin(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, RECORDER)
    proc = _run(repo, head)
    assert proc.returncode == 0, proc.stderr
    git_dir = repo / ".git"
    assert head in (git_dir / "recorded-stdin").read_text()
    remote, url, tests, repo_skip = (
        (git_dir / "recorded-env").read_text().strip().split("|")
    )
    assert (remote, url) == ("mirror", "git@example.com:o/r.git")
    # Chain must not recurse, and must not newly turn on the slow test phase.
    assert repo_skip == "1"
    assert tests == "1"


def test_repo_local_hook_denial_blocks_the_push(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, RECORDER)
    proc = _run(repo, head, env={"LOCAL_HOOK_RC": "1"})
    assert proc.returncode == 1
    assert (repo / ".git" / "recorded-stdin").read_text().split() == [
        "refs/heads/feat",
        head,
        "refs/heads/feat",
        "0" * 40,
    ]


def test_opt_in_to_prepush_tests_is_honoured(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, RECORDER)
    proc = _run(repo, head, env={"BOB_SKIP_PREPUSH_TESTS": "0"})
    assert proc.returncode == 0, proc.stderr
    assert (repo / ".git" / "recorded-env").read_text().split("|")[2] == "0"


def test_skip_env_disables_the_chain(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, RECORDER)
    proc = _run(repo, head, env={"BOB_SKIP_REPO_PREPUSH": "1", "LOCAL_HOOK_RC": "1"})
    assert proc.returncode == 0, proc.stderr
    assert not (repo / ".git" / "recorded-stdin").exists()


def test_no_repo_local_hook_is_fine(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, None)
    assert _run(repo, head).returncode == 0


@pytest.mark.parametrize("local_rc", ["0", "23"])
def test_local_hook_runs_before_branch_claim_and_disarm(
    tmp_path: Path, local_rc: str
) -> None:
    """A rejected push must not claim its branch or disarm its PR."""
    install = tmp_path / "install"
    hooks = install / "dotfiles" / ".config" / "git" / "hooks"
    shutil.copytree(HOOK.parent, hooks)
    scripts = install / "scripts" / "hooks"
    scripts.mkdir(parents=True)
    for name in ("worktree-push-guard", "disarm_auto_merge.py"):
        script = scripts / name
        script.write_text(
            "#!/bin/sh\ncat >/dev/null\n" 'printf "%s\\n" "${0##*/}" >> "$ORDER_LOG"\n'
        )
        script.chmod(0o755)
    repo, head = _repo(
        tmp_path, RECORDER.replace("cat >", 'echo local >> "$ORDER_LOG"\ncat >')
    )
    log = tmp_path / "order.log"
    proc = _run(
        repo,
        head,
        env={
            "LOCAL_HOOK_RC": local_rc,
            "ORDER_LOG": str(log),
            "GIT_CEILING_DIRECTORIES": str(install),
        },
        hook=hooks / "pre-push",
        url="git@github.com:gptme/gptme.git",
    )
    assert proc.returncode == int(local_rc), proc.stderr
    expected = ["local"]
    if local_rc == "0":
        expected += ["worktree-push-guard", "disarm_auto_merge.py"]
    assert log.read_text().splitlines() == expected


def test_local_hook_runs_without_readlink_f(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, RECORDER)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    readlink = bin_dir / "readlink"
    readlink.write_text("#!/bin/sh\nexit 1\n")
    readlink.chmod(0o755)
    proc = _run(
        repo,
        head,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "LOCAL_HOOK_RC": "23"},
    )
    assert proc.returncode == 23, proc.stderr
    assert head in (repo / ".git" / "recorded-stdin").read_text()


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_local_hook_alias_of_global_hook_does_not_recurse(
    tmp_path: Path, link: str
) -> None:
    repo, head = _repo(tmp_path, None)
    local = repo / ".git" / "hooks" / "pre-push"
    hooks = tmp_path / "install" / "dotfiles" / ".config" / "git" / "hooks"
    shutil.copytree(HOOK.parent, hooks)
    hook = hooks / "pre-push"
    if link == "symlink":
        local.symlink_to(hook)
    else:
        local.hardlink_to(hook)
    proc = _run(repo, head, hook=hook)
    assert proc.returncode == 0, proc.stderr


def test_local_hook_receives_eof_for_empty_updates(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, RECORDER)
    proc = _run(repo, head, stdin="")
    assert proc.returncode == 0, proc.stderr
    assert (repo / ".git" / "recorded-stdin").read_bytes() == b""


def test_local_hook_can_accept_without_reading_large_input(tmp_path: Path) -> None:
    repo, head = _repo(tmp_path, "#!/bin/sh\nexit 0\n")
    line = f"refs/heads/feat {head} refs/heads/feat {'0' * 40}\n"
    proc = _run(repo, head, stdin=line * 1000)
    assert proc.returncode == 0, proc.stderr
