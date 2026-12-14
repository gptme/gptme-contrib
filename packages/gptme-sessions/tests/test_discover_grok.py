"""Discovery of captured Grok Build stream-json trajectories."""

import os
from datetime import date, datetime
from pathlib import Path

from gptme_sessions import session_index
from gptme_sessions.discovery import discover_grok_sessions


def _write(path: Path, day: date) -> Path:
    path.write_text('{"type":"text","text":"hi"}\n')
    ts = datetime(day.year, day.month, day.day, 12, 0).timestamp()
    os.utime(path, (ts, ts))
    return path


def test_no_env_and_no_dir_discovers_nothing(monkeypatch):
    monkeypatch.delenv("GROK_TRAJECTORY_DIR", raising=False)
    assert discover_grok_sessions(date.min, date.max) == []


def test_env_dir_filters_by_modification_date(tmp_path, monkeypatch):
    old = _write(tmp_path / "a.jsonl", date(2026, 12, 1))
    new = _write(tmp_path / "b.jsonl", date(2026, 12, 10))
    (tmp_path / "notes.txt").write_text("not a trajectory")
    (tmp_path / "sub").mkdir()
    _write(tmp_path / "sub" / "nested.jsonl", date(2026, 12, 10))
    monkeypatch.setenv("GROK_TRAJECTORY_DIR", str(tmp_path))

    assert discover_grok_sessions(date(2026, 11, 1), date(2026, 12, 31)) == [old, new]
    assert discover_grok_sessions(date(2026, 12, 5), date(2026, 12, 31)) == [new]


def test_explicit_dir_overrides_env(tmp_path, monkeypatch):
    path = _write(tmp_path / "a.jsonl", date(2026, 12, 1))
    monkeypatch.setenv("GROK_TRAJECTORY_DIR", str(tmp_path / "missing"))
    assert discover_grok_sessions(date.min, date.max) == []
    assert discover_grok_sessions(date.min, date.max, grok_dir=tmp_path) == [path]


def test_index_discovery_includes_grok(tmp_path, monkeypatch):
    path = _write(tmp_path / "s.jsonl", date.today())
    monkeypatch.setenv("GROK_TRAJECTORY_DIR", str(tmp_path))
    for name in list(session_index._DISCOVERERS):
        if name != "grok":
            monkeypatch.setitem(session_index._DISCOVERERS, name, lambda start, end: [])
    assert session_index.discover_paths(days=1) == [path.resolve()]
