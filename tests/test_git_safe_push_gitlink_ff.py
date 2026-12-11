"""git-safe-push-master: ancestor-related submodule pins merge despite a stale graph.

With git 2.43, merge-ort can fail to read submodule commits through a
commit-graph ("Could not read <sha>"), so two ancestor-related submodule pin
bumps conflict with "commits don't follow merge-base" and every local commit
stays unpublished. The same pair merges with core.commitGraph=false.
These fixtures do not reproduce that parse failure, so the spy test pins that
every merge-tree call disables commit-graphs.
"""

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_PUSH = REPO_ROOT / "scripts" / "git" / "git-safe-push-master"
FILE_OK = ("-c", "protocol.file.allow=always")


def _git(*args: str, cwd: Path) -> str:
    res = subprocess.run(
        ["git", *FILE_OK, *args], cwd=cwd, capture_output=True, text=True
    )
    assert res.returncode == 0, f"git {args}: {res.stdout}{res.stderr}"
    return res.stdout.strip()


def _identity(path: Path) -> None:
    _git("config", "user.email", "test@test.com", cwd=path)
    _git("config", "user.name", "Test", cwd=path)
    _git("config", "core.hooksPath", "/dev/null", cwd=path)


def _sub_commit(sub: Path, name: str) -> str:
    (sub / name).write_text(name + "\n")
    _git("add", name, cwd=sub)
    _git("commit", "-m", name, cwd=sub)
    return _git("rev-parse", "HEAD", cwd=sub)


def _setup(tmp_path: Path, divergent: bool) -> tuple[Path, Path, str, str]:
    """Return (clone, bare, remote_pin, local_pin); both sides bump the pin."""
    sub_seed = tmp_path / "sub"
    sub_seed.mkdir()
    _git("init", "-b", "master", str(sub_seed), cwd=tmp_path)
    _identity(sub_seed)
    base = _sub_commit(sub_seed, "a")
    remote_pin = _sub_commit(sub_seed, "b")

    bare = tmp_path / "remote.git"
    _git("init", "--bare", "-b", "master", str(bare), cwd=tmp_path)
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-b", "master", str(seed), cwd=tmp_path)
    _identity(seed)
    _git("submodule", "add", str(sub_seed), "sub", cwd=seed)
    _git("-C", "sub", "checkout", "-q", base, cwd=seed)
    _git("add", "sub", cwd=seed)
    _git("commit", "-m", "init", cwd=seed)
    _git("remote", "add", "origin", str(bare), cwd=seed)
    _git("push", "-q", "-u", "origin", "master", cwd=seed)

    # Local side: cloned at init, before the remote bump.
    clone = tmp_path / "clone"
    _git("clone", "-q", "--recurse-submodules", str(bare), str(clone), cwd=tmp_path)
    _identity(clone)

    # Remote side: a sibling bumps the pin (plus an unrelated file).
    _git("-C", "sub", "checkout", "-q", remote_pin, cwd=seed)
    (seed / "upstream.txt").write_text("u\n")
    _git("add", "sub", "upstream.txt", cwd=seed)
    _git("commit", "-m", "chore: bump sub (remote)", cwd=seed)
    _git("push", "-q", "origin", "master", cwd=seed)

    # Local bump, ancestor-related to the remote one unless divergent.
    sub = clone / "sub"
    _identity(sub)
    _git("checkout", "-q", base if divergent else remote_pin, cwd=sub)
    local_pin = _sub_commit(sub, "c")
    (clone / "local.txt").write_text("l\n")
    _git("add", "sub", "local.txt", cwd=clone)
    _git("commit", "-m", "chore: bump sub (local)", cwd=clone)
    return clone, bare, remote_pin, local_pin


def _run(
    clone: Path, env_extra: dict[str, str] | None = None
) -> "subprocess.CompletedProcess[str]":
    env = os.environ.copy()
    env["GIT_SAFE_PUSH_LOCK_TIMEOUT"] = "10"
    env.update(env_extra or {})
    return subprocess.run(
        [str(SAFE_PUSH)], cwd=clone, capture_output=True, text=True, env=env
    )


def _gitlink(bare: Path) -> str:
    return _git("rev-parse", "master:sub", cwd=bare)


def test_descendant_pin_is_published(tmp_path: Path) -> None:
    clone, bare, _, local_pin = _setup(tmp_path, divergent=False)
    res = _run(clone)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _gitlink(bare) == local_pin
    files = _git("ls-tree", "--name-only", "master", cwd=bare).split()
    assert {"upstream.txt", "local.txt"} <= set(files)


def test_divergent_pins_still_refuse(tmp_path: Path) -> None:
    clone, bare, remote_pin, _ = _setup(tmp_path, divergent=True)
    res = _run(clone)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "sub" in res.stderr
    assert _gitlink(bare) == remote_pin


def test_every_merge_tree_disables_commit_graph(tmp_path: Path) -> None:
    clone, bare, _, local_pin = _setup(tmp_path, divergent=False)
    real_git = subprocess.run(
        ["sh", "-c", "command -v git"], capture_output=True, text=True, check=True
    ).stdout.strip()
    bin_dir = tmp_path / "spy-bin"
    bin_dir.mkdir()
    log = tmp_path / "spy.log"
    spy = bin_dir / "git"
    spy.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = merge-tree ]; then\n'
        f'  echo "${{GIT_CONFIG_KEY_0:-}}=${{GIT_CONFIG_VALUE_0:-}}" >> "{log}"\n'
        "fi\n"
        f'exec "{real_git}" "$@"\n'
    )
    spy.chmod(0o755)
    res = _run(clone, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
    assert res.returncode == 0, res.stdout + res.stderr
    assert _gitlink(bare) == local_pin
    calls = log.read_text().split()
    assert calls, "merge-tree was never invoked"
    assert set(calls) == {"core.commitGraph=false"}, calls
