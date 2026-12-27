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

import pytest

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
    # Repo-local override so a global commit.gpgsign=true cannot fail fixture
    # commits before the publication behavior is exercised.
    _git("config", "commit.gpgsign", "false", cwd=path)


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


def _merge_tree_spy(tmp_path: Path) -> tuple[Path, Path]:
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
        '  n="${GIT_CONFIG_COUNT:-0}"\n'
        f'  echo "COUNT=$n" >> "{log}"\n'
        f'  echo "PARAMETERS=${{GIT_CONFIG_PARAMETERS-}}" >> "{log}"\n'
        "  i=0\n"
        '  while [ "$i" -lt "$n" ]; do\n'
        '    k_var="GIT_CONFIG_KEY_$i"\n'
        '    v_var="GIT_CONFIG_VALUE_$i"\n'
        f'    echo "${{!k_var-}}=${{!v_var-}}" >> "{log}"\n'
        "    i=$((i + 1))\n"
        "  done\n"
        "fi\n"
        f'exec "{real_git}" "$@"\n'
    )
    spy.chmod(0o755)
    return bin_dir, log


def _spy_blocks(log: Path) -> list[list[str]]:
    """Each merge-tree call is a COUNT= line followed by that many key=value lines."""
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if line.startswith("COUNT="):
            if current:
                blocks.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        blocks.append(current)
    return blocks


def test_every_merge_tree_disables_commit_graph(tmp_path: Path) -> None:
    clone, bare, _, local_pin = _setup(tmp_path, divergent=False)
    bin_dir, log = _merge_tree_spy(tmp_path)
    res = _run(clone, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
    assert res.returncode == 0, res.stdout + res.stderr
    assert _gitlink(bare) == local_pin
    blocks = _spy_blocks(log)
    assert blocks, "merge-tree was never invoked"
    for block in blocks:
        assert "core.commitGraph=false" in block, block
        params = next(line for line in block if line.startswith("PARAMETERS="))
        assert params.endswith("'core.commitGraph=false'"), block


def test_merge_tree_appends_existing_git_config(tmp_path: Path) -> None:
    """Caller KEY_0 survives, including a leading-zero GIT_CONFIG_COUNT (P2 on #3177)."""
    clone, bare, _, local_pin = _setup(tmp_path, divergent=False)
    bin_dir, log = _merge_tree_spy(tmp_path)
    res = _run(
        clone,
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_COUNT": "01",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
        },
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert _gitlink(bare) == local_pin
    blocks = _spy_blocks(log)
    assert blocks, "merge-tree was never invoked"
    for block in blocks:
        assert block[0] == "COUNT=2", block
        assert "safe.directory=*" in block, block
        assert "core.commitGraph=false" in block, block


def test_merge_tree_overrides_git_config_parameters(tmp_path: Path) -> None:
    """GIT_CONFIG_PARAMETERS outranks COUNT; last-appended false still wins."""
    clone, bare, _, local_pin = _setup(tmp_path, divergent=False)
    bin_dir, log = _merge_tree_spy(tmp_path)
    res = _run(
        clone,
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_PARAMETERS": "'core.commitGraph=true'",
        },
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert _gitlink(bare) == local_pin
    blocks = _spy_blocks(log)
    assert blocks, "merge-tree was never invoked"
    for block in blocks:
        params = next(line for line in block if line.startswith("PARAMETERS="))
        assert "'core.commitGraph=true'" in params, block
        assert params.endswith("'core.commitGraph=false'"), block


@pytest.mark.parametrize("count", ["+0", "-0", "-00", " 0"])
def test_merge_tree_accepts_git_zero_counts(tmp_path: Path, count: str) -> None:
    """Git accepts COUNT=+0, -0, -00, and a leading-space 0; bash 10# does not."""
    clone, bare, _, local_pin = _setup(tmp_path, divergent=False)
    bin_dir, log = _merge_tree_spy(tmp_path)
    res = _run(
        clone,
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_COUNT": count,
        },
    )
    assert res.returncode == 0, (count, res.stdout + res.stderr)
    assert _gitlink(bare) == local_pin
    blocks = _spy_blocks(log)
    assert blocks, count
    for block in blocks:
        assert block[0] == "COUNT=1", (count, block)
        assert "core.commitGraph=false" in block, (count, block)
