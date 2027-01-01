"""Old ``gptme_sessions.<name>`` paths of the modules moved to gptme-session-records."""

from __future__ import annotations

import importlib.util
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
    # New records-only modules never had a gptme_sessions import path.
    assert on_disk == set(_moved.MOVED) | {
        "behavior_counters",
        "behavior_history",
        "codex_prs",
        "ephemeral_launches",
        "github_writes",
    }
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


def test_sibling_fallback_requires_the_checkout_layout(tmp_path: Path, monkeypatch) -> None:
    """A non-checkout install must not append an arbitrary ancestor to sys.path.

    ``pip install --target /tmp/deps/vendor`` puts ``_moved.py`` at
    ``/tmp/deps/vendor/gptme_sessions/_moved.py``. The old fallback took
    ``parents[3]`` unconditionally, so it pointed at ``/tmp`` and would import
    ``/tmp/gptme-session-records/src`` if that tree existed.
    """
    module = tmp_path / "deps" / "vendor" / "gptme_sessions" / "_moved.py"
    module.parent.mkdir(parents=True)
    module.write_text(Path(_moved.__file__).read_text(encoding="utf-8"), encoding="utf-8")

    # The trap: parents[3] is tmp_path, and it holds a plausible records tree.
    trap = tmp_path / "gptme-session-records" / "src" / "gptme_session_records"
    trap.mkdir(parents=True)
    (trap / "__init__.py").write_text("")

    # The copied module installs its own finder; restore meta_path at teardown.
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    spec = importlib.util.spec_from_file_location("_moved_noncheckout", module)
    assert spec is not None and spec.loader is not None
    vendored = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vendored)

    assert vendored._sibling_src() is None
