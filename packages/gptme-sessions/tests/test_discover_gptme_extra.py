"""Discovery of gptme conversations in extra (per-run) logs dirs."""

import json
import os
import shutil
from datetime import date, datetime
from pathlib import Path

import pytest

from gptme_sessions import session_index
from gptme_sessions.discovery import discover_gptme_extra_sessions


def _conversation(logs_dir: Path, name: str, day: date) -> Path:
    conv_dir = logs_dir / name
    conv_dir.mkdir(parents=True)
    jsonl = conv_dir / "conversation.jsonl"
    jsonl.write_text(
        json.dumps({"role": "user", "content": "hi", "timestamp": f"{day.isoformat()}T12:00:00"})
        + "\n"
    )
    ts = datetime(day.year, day.month, day.day, 12, 0).timestamp()
    os.utime(jsonl, (ts, ts))
    return conv_dir


def test_no_env_discovers_nothing(monkeypatch):
    monkeypatch.delenv("GPTME_EXTRA_LOGS_DIRS", raising=False)
    assert discover_gptme_extra_sessions(date.min, date.max) == []


def test_glob_covers_per_run_logs_dirs_and_dates_undated_names_by_mtime(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    old = _conversation(runs / "gptme-logs-a", "run-autonomous-20261201-a", date(2026, 12, 1))
    new = _conversation(runs / "gptme-logs-b", "run-autonomous-20261210-b", date(2026, 12, 10))
    dated = _conversation(runs / "gptme-logs-c", "2026-12-08-named-chat", date(2026, 12, 20))
    _conversation(runs / "gptme-logs-c", "2026-12-08-gptme-evals-x", date(2026, 12, 8))
    (runs / "gptme-logs-b" / ".conversation-locks").mkdir()
    (runs / "gptme-logs-b" / "no-conversation").mkdir()
    (runs / "unrelated").mkdir()
    _conversation(runs / "unrelated", "run-other", date(2026, 12, 10))
    monkeypatch.setenv("GPTME_EXTRA_LOGS_DIRS", str(runs / "gptme-logs-*"))

    found = discover_gptme_extra_sessions(date(2026, 11, 1), date(2026, 12, 31))
    assert found == [old, dated, new]
    # The name date wins over mtime for dated conversations.
    assert discover_gptme_extra_sessions(date(2026, 12, 5), date(2026, 12, 9)) == [dated]
    assert discover_gptme_extra_sessions(date(2026, 12, 9), date(2026, 12, 31)) == [new]


def test_eval_filter_matches_prefix_not_substring(tmp_path, monkeypatch):
    # Mirror discover_gptme_sessions semantics: only names whose remainder
    # after the 11-char date prefix *starts with* gptme-evals- are excluded;
    # a name merely containing the substring must still be discovered.
    kept = _conversation(
        tmp_path / "gptme-logs-a", "2026-12-08-compare-gptme-evals-results", date(2026, 12, 8)
    )
    _conversation(tmp_path / "gptme-logs-a", "2026-12-08-gptme-evals-x", date(2026, 12, 8))
    monkeypatch.setenv("GPTME_EXTRA_LOGS_DIRS", str(tmp_path / "gptme-logs-*"))
    assert discover_gptme_extra_sessions(date(2026, 12, 1), date(2026, 12, 31)) == [kept]


def test_eval_filter_undated_names_stripped_before_prefix_match(tmp_path, monkeypatch):
    # The optional date prefix must be stripped only when it is actually a
    # date: an undated eval conversation is excluded, an undated normal
    # conversation stays discoverable.
    kept = _conversation(tmp_path / "gptme-logs-a", "run-review", date(2026, 12, 8))
    _conversation(tmp_path / "gptme-logs-a", "gptme-evals-claude-hello", date(2026, 12, 8))
    monkeypatch.setenv("GPTME_EXTRA_LOGS_DIRS", str(tmp_path / "gptme-logs-*"))
    assert discover_gptme_extra_sessions(date(2026, 12, 1), date(2026, 12, 31)) == [kept]


def test_plain_dirs_and_missing_entries(tmp_path, monkeypatch):
    one = _conversation(tmp_path / "one", "run-x", date(2026, 12, 1))
    two = _conversation(tmp_path / "two", "run-y", date(2026, 12, 2))
    value = os.pathsep.join(
        [str(tmp_path / "one"), "", str(tmp_path / "missing"), str(tmp_path / "two")]
    )
    monkeypatch.setenv("GPTME_EXTRA_LOGS_DIRS", value)
    assert discover_gptme_extra_sessions(date.min, date.max) == [one, two]
    assert discover_gptme_extra_sessions(date.min, date.max, logs_dirs=[tmp_path / "two"]) == [two]


def test_index_discovery_includes_extra_gptme_logs(tmp_path, monkeypatch):
    conv = _conversation(tmp_path / "gptme-logs-r", "run-r", date.today())
    monkeypatch.setenv("GPTME_EXTRA_LOGS_DIRS", str(tmp_path / "gptme-logs-*"))
    for name in list(session_index._DISCOVERERS):
        if name != "gptme-extra":
            monkeypatch.setitem(session_index._DISCOVERERS, name, lambda start, end: [])
    assert session_index.discover_paths(days=1) == [(conv / "conversation.jsonl").resolve()]


@pytest.mark.parametrize("failure", ["removed", "not-directory", "io", "permission", "entry"])
def test_index_discovery_survives_run_directory_errors(tmp_path, monkeypatch, failure):
    runs = tmp_path / "runs"
    bad = _conversation(runs / "gptme-logs-a", "run-bad", date.today())
    same_root = _conversation(bad.parent, "run-good", date.today())
    other_root = _conversation(runs / "gptme-logs-b", "run-other", date.today())
    monkeypatch.setenv("GPTME_EXTRA_LOGS_DIRS", str(runs / "gptme-logs-*"))
    # Keep another harness in the real index caller to check it still gets scanned.
    other_harness = tmp_path / "other.jsonl"
    other_harness.write_text("{}\n")
    monkeypatch.setattr(
        session_index,
        "_DISCOVERERS",
        {
            "gptme-extra": discover_gptme_extra_sessions,
            "other": lambda start, end: [other_harness],
        },
    )
    original_iterdir = Path.iterdir
    original_is_dir = Path.is_dir

    def iterdir(path):
        if path == bad.parent:
            # This runs after the glob expansion and root is_dir() check.
            if failure == "removed":
                shutil.rmtree(path)
            elif failure == "not-directory":
                shutil.rmtree(path)
                path.write_text("replaced")
            elif failure == "io":
                raise OSError(5, "Input/output error", str(path))
            elif failure == "permission":
                raise PermissionError(13, "Permission denied", str(path))
            elif failure == "entry":
                return iter([bad, same_root])
        return original_iterdir(path)

    def is_dir(path):
        if failure == "entry" and path == bad:
            raise OSError(5, "Input/output error", str(path))
        return original_is_dir(path)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    expected = [other_harness.resolve(), (other_root / "conversation.jsonl").resolve()]
    if failure == "entry":
        expected.append((same_root / "conversation.jsonl").resolve())
    assert session_index.discover_paths(days=1) == sorted(expected)
