"""Old ``gptme_sessions.<name>`` paths of the modules moved to gptme-session-records."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import gptme_sessions
from gptme_sessions import _moved


def _records_dir() -> Path:
    # Installed, or the sibling source directory of an editable checkout.
    assert _moved.records_available()
    import gptme_session_records

    return Path(gptme_session_records.__file__).parent


def test_moved_set_matches_the_records_package() -> None:
    on_disk = {p.stem for p in _records_dir().glob("*.py")} - {"__init__"}
    assert on_disk == set(_moved.MOVED)
    left_behind = {p.stem for p in Path(gptme_sessions.__file__).parent.glob("*.py")}
    assert not left_behind & _moved.MOVED


def test_old_path_is_the_same_module_object() -> None:
    _records_dir()
    import gptme_session_records.store
    import gptme_sessions.store

    assert gptme_sessions.store is gptme_session_records.store
    assert gptme_sessions.SessionStore is gptme_session_records.store.SessionStore


def test_python_dash_m_runs_a_moved_module() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "gptme_sessions.journal_path", "--help"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "--journal-dir" in result.stdout


def test_old_path_fails_as_missing_when_records_are_absent() -> None:
    code = (
        "import gptme_sessions._moved as m\n"
        "m.records_available = lambda: False\n"
        "try:\n"
        "    import gptme_sessions.store\n"
        "except ModuleNotFoundError as exc:\n"
        "    print(exc.name)\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "gptme_sessions.store"
