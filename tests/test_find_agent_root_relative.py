"""find-agent-root.sh must terminate for a relative START_DIR (gptme/gptme-contrib#3664)."""

import subprocess
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "context" / "find-agent-root.sh"
)


def _run(cwd: Path, start: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), start],
        cwd=cwd,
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
