"""context-journal.sh must treat the UTC date as "today" (gptme/gptme-contrib#3661).

Runners reserve the session journal under journal/$(date -u +%Y-%m-%d)/, so a
local-time "today" tells agents west of UTC that their reserved journal is stale.
"""

import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "context" / "context-journal.sh"
)


def _run(agent_dir: Path, tz: str) -> str:
    result = subprocess.run(
        ["bash", str(SCRIPT), str(agent_dir)],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "TZ": tz, "HOME": str(agent_dir)},
    )
    return result.stdout


def test_utc_journal_is_today_in_any_timezone(tmp_path: Path) -> None:
    utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    day = tmp_path / "journal" / utc_today
    day.mkdir(parents=True)
    (day / "autonomous-session-x.md").write_text("did stuff\n")

    # POSIX TZ strings need no zoneinfo (an unknown IANA name silently falls
    # back to UTC in libc). XXX+12 is UTC-12 (a day behind UTC for half the
    # day); XXX-14 is UTC+14 (a day ahead for 14h). The reserved UTC journal is
    # "today" in all.
    for tz in ("XXX+12", "XXX-14", "UTC"):
        out = _run(tmp_path, tz)
        assert "Today's Journal Entry" in out, (tz, out)
        assert "IMPORTANT" not in out, (tz, out)
