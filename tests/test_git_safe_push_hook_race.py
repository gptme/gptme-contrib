"""git-safe-push-master: a pre-push hook rejection caused by a lost race is retried.

When a sibling publishes between our fetch and our push, git hands the pre-push
hook a remote tip that is not in the local object store. A hook that needs that
commit to bound its range has to refuse. The same push passes after a refetch.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_PUSH = REPO_ROOT / "scripts" / "git" / "git-safe-push-master"
REAL_GIT = shutil.which("git") or "git"

# Refuses when the remote tip is unknown locally, like a range-bounding guard.
NEEDS_REMOTE_TIP = (
    'git cat-file -e "$remote_sha" 2>/dev/null || '
    '{ echo "hook: unknown remote tip" >&2; exit 1; }'
)
ALWAYS_REJECT = "exit 1"


def _env() -> dict[str, str]:
    """Ambient environment without GIT_*: inside a hook, git exports GIT_DIR and co."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(*args: str, cwd: Path) -> str:
    res = subprocess.run(
        [REAL_GIT, *args], cwd=cwd, capture_output=True, text=True, env=_env()
    )
    assert res.returncode == 0, f"git {args}: {res.stdout}{res.stderr}"
    return res.stdout.strip()


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name + "\n")
    _git("add", name, cwd=repo)
    _git("commit", "-q", "-m", f"chore: add {name}", cwd=repo)


def _configure(repo: Path, hooks: str) -> None:
    for key, value in {
        "user.email": "test@test.com",
        "user.name": "Test",
        "commit.gpgsign": "false",
        "core.hooksPath": hooks,
    }.items():
        _git("config", key, value, cwd=repo)


def _run(
    tmp_path: Path, hook_body: str, *, race: bool, keep_racing: bool = False
) -> tuple["subprocess.CompletedProcess[str]", Path, Path, int]:
    """Publish one local commit; return (result, clone, bare, hook run count)."""
    bare, seed, clone = (tmp_path / n for n in ("remote.git", "seed", "clone"))
    _git("init", "-q", "--bare", "-b", "master", str(bare), cwd=tmp_path)
    _git("init", "-q", "-b", "master", str(seed), cwd=tmp_path)
    _configure(seed, "/dev/null")
    _commit(seed, "base.txt")
    _git("remote", "add", "origin", str(bare), cwd=seed)
    _git("push", "-q", "-u", "origin", "master", cwd=seed)
    _git("clone", "-q", str(bare), str(clone), cwd=tmp_path)
    _commit(seed, "sibling.txt")

    hooks, hook_log = tmp_path / "hooks", tmp_path / "hook.log"
    hooks.mkdir()
    hook = hooks / "pre-push"
    hook.write_text(
        f'#!/bin/sh\necho run >> "{hook_log}"\n'
        "while read -r _ref _sha _remote_ref remote_sha; do\n"
        f"  {hook_body}\ndone\nexit 0\n"
    )
    hook.chmod(0o755)
    _configure(clone, str(hooks))
    _commit(clone, "local.txt")

    # Publish the sibling commit right before the first push, after the fetch.
    shim_dir, raced = tmp_path / "bin", tmp_path / "raced"
    shim_dir.mkdir()
    if not race:
        raced.touch()
    shim = shim_dir / "git"
    # keep_racing: every push attempt finds one more sibling commit on the remote.
    more = (
        f'  echo "$$" > "{seed}/sibling-$$.txt"\n'
        f'  "{REAL_GIT}" -C "{seed}" add -A && '
        f'"{REAL_GIT}" -C "{seed}" commit -q -m "chore: sibling $$" || exit 97\n'
        if keep_racing
        else ""
    )
    touch = "" if keep_racing else f'  touch "{raced}"\n'
    shim.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = push ] && [ ! -e "{raced}" ]; then\n'
        + touch
        + more
        + f'  "{REAL_GIT}" -C "{seed}" push -q origin master || exit 97\n'
        "fi\n"
        f'exec "{REAL_GIT}" "$@"\n'
    )
    shim.chmod(0o755)
    env = _env() | {
        "PATH": f"{shim_dir}{os.pathsep}{os.environ['PATH']}",
        "GIT_SAFE_PUSH_LOCK_TIMEOUT": "10",
    }
    res = subprocess.run(
        [str(SAFE_PUSH)], cwd=clone, capture_output=True, text=True, env=env
    )
    return res, clone, bare, len(hook_log.read_text().splitlines())


def test_hook_rejection_from_lost_race_is_retried(tmp_path: Path) -> None:
    res, _, bare, hook_runs = _run(tmp_path, NEEDS_REMOTE_TIP, race=True)
    assert res.returncode == 0, res.stdout + res.stderr
    files = _git("ls-tree", "--name-only", "master", cwd=bare).splitlines()
    assert files == ["base.txt", "local.txt", "sibling.txt"]
    assert hook_runs == 2, "the hook must judge the retried push too"
    assert "hook: unknown remote tip" in res.stderr, "the hook's reason stays visible"


@pytest.mark.parametrize(
    ("race", "expected_runs", "expected_files"),
    [
        (False, 1, ["base.txt"]),
        (True, 2, ["base.txt", "sibling.txt"]),
    ],
)
def test_genuine_hook_rejection_still_fails(
    tmp_path: Path, race: bool, expected_runs: int, expected_files: list[str]
) -> None:
    res, clone, bare, hook_runs = _run(tmp_path, ALWAYS_REJECT, race=race)
    assert res.returncode == 2, res.stdout + res.stderr
    assert "local pre-push hook rejected the push; not retrying" in res.stderr
    assert hook_runs == expected_runs
    files = _git("ls-tree", "--name-only", "master", cwd=bare).splitlines()
    assert files == expected_files
    assert _git("log", "-1", "--format=%s", cwd=clone) == "chore: add local.txt"


def test_hook_rejection_on_every_attempt_is_not_called_a_transient_race(
    tmp_path: Path,
) -> None:
    res, _, bare, hook_runs = _run(tmp_path, ALWAYS_REJECT, race=True, keep_racing=True)
    assert res.returncode == 2, res.stdout + res.stderr
    assert hook_runs > 1  # retried, then gave up
    assert "local pre-push hook rejected the push on the last of 3" in res.stderr
    assert "advanced during all" not in res.stderr
    assert "Retry git-safe-push-master" not in res.stderr
    assert "local.txt" not in _git("ls-tree", "--name-only", "master", cwd=bare)
