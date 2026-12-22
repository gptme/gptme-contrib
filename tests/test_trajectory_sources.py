"""Source table built by scripts/trajectory-preservation/trajectory-sources.sh."""

import os
import subprocess
from pathlib import Path

SOURCES = (
    Path(__file__).resolve().parents[1]
    / "scripts/trajectory-preservation/trajectory-sources.sh"
)


def _build_table(home: Path, path: str = os.environ["PATH"]) -> list[str]:
    result = subprocess.run(
        [
            "bash",
            "-c",
            'set -euo pipefail; source "$1"; '
            'printf "%s\\n" "$CC_PROJECT_DIR" "${TRAJECTORY_SOURCES[@]}"',
            "_",
            str(SOURCES),
        ],
        env={"HOME": str(home), "PATH": path},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return result.stdout.splitlines()


def _project(home: Path, name: str, transcripts: int) -> Path:
    project = home / ".claude/projects" / name
    project.mkdir(parents=True)
    for i in range(transcripts):
        (project / f"{i}.jsonl").write_text("{}\n")
    return project


def test_project_with_most_transcripts_is_primary(tmp_path: Path) -> None:
    small = _project(tmp_path, "-a", 1)
    big = _project(tmp_path, "-with space", 11)
    empty = _project(tmp_path, "-empty", 0)
    # Subagent transcripts one level down do not count.
    nested = small / "session/subagents"
    nested.mkdir(parents=True)
    for i in range(20):
        (nested / f"{i}.jsonl").write_text("{}\n")

    primary, *table = _build_table(tmp_path)

    root = tmp_path / "data/trajectories"
    assert primary == str(big)
    assert f"claude-code|{big}|{root}/-with space|file:*.jsonl" in table
    assert f"claude-code:-a|{small}|{root}/-a|file:*.jsonl" in table
    assert f"claude-code:-empty|{empty}|{root}/-empty|file:*.jsonl" in table


def test_process_count_does_not_grow_with_projects(tmp_path: Path) -> None:
    """Thousands of scratch projects must not mean thousands of processes."""
    shims = tmp_path / "shims"
    shims.mkdir()
    calls = tmp_path / "calls"
    for tool in ("find", "basename"):
        shim = shims / tool
        shim.write_text(
            f'#!/bin/sh\necho {tool} >> "{calls}"\nPATH="${{PATH#*:}}" exec {tool} "$@"\n'
        )
        shim.chmod(0o755)
    home = tmp_path / "home"
    for i in range(20):
        _project(home, f"-p{i}", 1)

    _build_table(home, path=f"{shims}:{os.environ['PATH']}")

    assert len(calls.read_text().splitlines()) <= 3


def test_failing_find_does_not_abort_the_caller(tmp_path: Path) -> None:
    """A scratch project deleted mid-walk makes find exit 1 after good output."""
    shims = tmp_path / "shims"
    shims.mkdir()
    shim = shims / "find"
    shim.write_text('#!/bin/sh\nPATH="${PATH#*:}" find "$@"\nexit 1\n')
    shim.chmod(0o755)
    home = tmp_path / "home"
    project = _project(home, "-a", 1)

    primary, *_ = _build_table(home, path=f"{shims}:{os.environ['PATH']}")

    assert primary == str(project)
