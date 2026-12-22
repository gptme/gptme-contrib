"""find-agent-root.sh must terminate for a relative START_DIR (gptme/gptme-contrib#3664)."""

import os
import subprocess
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "context" / "find-agent-root.sh"
)


def _run(cwd: Path, start: str) -> subprocess.CompletedProcess[str]:
    # Stop git's toplevel fallback from discovering a repo above the temp dir
    # (e.g. TMPDIR or --basetemp inside a work tree).
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(cwd.parent)}
    return subprocess.run(
        ["bash", str(SCRIPT), start],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_relative_start_dir_finds_agent_root(tmp_path: Path) -> None:
    root = tmp_path / "agent"
    (root / "a" / "b").mkdir(parents=True)
    (root / "gptme.toml").write_text("[agent]\nname = 'x'\n")

    result = _run(root, "a/b")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(root)


def test_relative_start_dir_without_root_exits_nonzero(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)

    result = _run(tmp_path, "a/b")

    assert result.returncode == 1
    assert "Could not find agent root" in result.stderr


def test_relative_nonexistent_dir_still_finds_ancestor_root(tmp_path: Path) -> None:
    root = tmp_path / "agent"
    root.mkdir()
    (root / "gptme.toml").write_text("[agent]\nname = 'x'\n")

    result = _run(root, "build/out")

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(root)


def test_absolute_nonexistent_dir_and_file_path_find_ancestor_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "agent"
    (root / "scripts").mkdir(parents=True)
    (root / "gptme.toml").write_text("[agent]\nname = 'x'\n")
    script = root / "scripts" / "x.sh"
    script.write_text("#!/bin/sh\n")

    for start in (root / "build" / "out", script):
        result = _run(tmp_path, str(start))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(root)


def test_relative_start_dir_named_dash_is_not_oldpwd(tmp_path: Path) -> None:
    root = tmp_path / "agent"
    (root / "-").mkdir(parents=True)
    (root / "gptme.toml").write_text("[agent]\nname = 'x'\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    result = subprocess.run(
        ["bash", str(SCRIPT), "-"],
        cwd=root,
        env={
            **os.environ,
            "OLDPWD": str(elsewhere),
            "GIT_CEILING_DIRECTORIES": str(tmp_path.parent),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(root)
