"""context-journal.sh must keep journal files whose names contain spaces (gptme/gptme-contrib#3665)."""

import os
import subprocess
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "context" / "context-journal.sh"
)


def _run(agent_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), str(agent_dir)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "HOME": str(agent_dir), "TZ": "UTC"},
    )


def test_journal_name_with_space_is_kept_in_full_and_older_lists(
    tmp_path: Path,
) -> None:
    day = tmp_path / "journal" / "2026-12-22"
    day.mkdir(parents=True)
    # 12 files: the 10 newest are printed in full, the 2 oldest are only listed.
    for i in range(12):
        f = day / f"session {i:02d}.md"
        f.write_text(f"body of session {i:02d}\n")
        os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))

    result = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "Traceback" not in result.stdout + result.stderr
    # Newest entries are printed in full (content proves the path survived).
    assert "body of session 11" in result.stdout
    assert "body of session 02" in result.stdout
    # Oldest entries are listed by their complete path, spaces included.
    assert "`journal/2026-12-22/session 00.md`" in result.stdout
    assert "`journal/2026-12-22/session 01.md`" in result.stdout
