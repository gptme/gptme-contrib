"""match-lessons keeps rarely-used stdlib imports lazy so early-exit calls stay cheap.

Every hook call is a fresh interpreter, so module-level ``import inspect`` /
``subprocess`` / ``selectors`` is paid by calls that exit before they are used.
"""

import json
import subprocess
import sys
from pathlib import Path

HOOK_PATH = (
    Path(__file__).parent.parent / "scripts" / "claude-code-hooks" / "match-lessons.py"
)

_PROBE = """
import json, runpy, sys
sys.argv = [sys.argv[1]]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit:
    pass
print(json.dumps(sorted(m for m in ("inspect", "subprocess", "selectors") if m in sys.modules)), file=sys.stderr)
"""


def _loaded_after(payload: dict, tmp_path: Path) -> list[str]:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, str(HOOK_PATH)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PATH": "",
            # Without this, a workspace with gptme.toml and .venv makes the hook
            # execv into the venv, replacing the probe before it can report.
            "MATCH_LESSONS_VENV_REEXEC": "1",
        },
        cwd=tmp_path,
        timeout=30,
    )
    loaded: list[str] = json.loads(result.stderr.strip().splitlines()[-1])
    return loaded


def test_trivial_probe_does_not_import_rare_stdlib(tmp_path: Path) -> None:
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s",
        "prompt": "hello",
    }
    assert _loaded_after(payload, tmp_path) == []


def test_unknown_event_does_not_import_rare_stdlib(tmp_path: Path) -> None:
    assert _loaded_after({"hook_event_name": "Stop", "session_id": "s"}, tmp_path) == []
