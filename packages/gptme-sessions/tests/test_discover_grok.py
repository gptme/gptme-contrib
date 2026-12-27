"""Discovery of captured Grok Build stream-json trajectories."""

import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from gptme_sessions import session_index
from gptme_sessions.discovery import discover_grok_sessions
from gptme_sessions.transcript import read_transcript


def _write(path: Path, day: date) -> Path:
    path.write_text('{"type":"text","text":"hi"}\n', encoding="utf-8")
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
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path / "no-gptme-logs"))
    for name in list(session_index._DISCOVERERS):
        if name != "grok":
            monkeypatch.setitem(session_index._DISCOVERERS, name, lambda start, end: [])
    assert session_index.discover_paths(days=1) == [path.resolve()]


def test_discovered_grok_is_searchable_with_recency_filters(tmp_path, monkeypatch):
    """Timestamp-free stream-json must survive both index recency filters."""
    path = tmp_path / "captured.jsonl"
    path.write_text(
        '{"type":"available_commands","commands":[]}\n'
        + json.dumps({"type": "text", "content": "Inspect gptme/gptme-contrib#3216 discovery"})
        + "\n"
        + json.dumps(
            {
                "type": "tool_call",
                "toolName": "run_terminal_command",
                "toolCallId": "ref-1",
                "rawInput": {"command": "gh pr view 3216 --repo gptme/gptme-contrib"},
            }
        )
        + "\n"
    )
    modified = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0)
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    monkeypatch.setenv("GROK_TRAJECTORY_DIR", str(tmp_path))
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path / "no-gptme-logs"))
    for name in list(session_index._DISCOVERERS):
        if name != "grok":
            monkeypatch.setitem(session_index._DISCOVERERS, name, lambda start, end: [])

    stats = session_index.build_index(days=2)
    assert (stats.discovered, stats.indexed, stats.failed) == (1, 1, 0)
    transcript = read_transcript(path)
    # No message carries a time: first/last-message times are unknown, and the
    # file mtime is exposed only as a separately named recency proxy.
    assert transcript.started_at is None
    assert transcript.last_activity is None
    assert transcript.file_modified_at == modified.isoformat()
    assert transcript.to_dict()["file_modified_at"] == modified.isoformat()
    assert all(message.timestamp is None for message in transcript.messages)
    assert session_index.search_index("discovery").results
    assert session_index.refs_for("gptme/gptme-contrib#3216").sessions
    hits = session_index.search_index("discovery", days=2).results
    assert len(hits) == 1
    assert hits[0].started_at is None
    since = (modified - timedelta(hours=1)).isoformat()
    assert session_index.refs_for("gptme/gptme-contrib#3216", since=since).sessions
    # The fallback is a real date, not a bypass of the recency constraint.
    future = (modified + timedelta(hours=1)).isoformat()
    assert not session_index.refs_for("gptme/gptme-contrib#3216", since=future).sessions


@pytest.mark.parametrize("old_version", [7, 8])
def test_old_grok_cache_is_refreshed_without_capture_changes(tmp_path, monkeypatch, old_version):
    """An unchanged v7/v8 cache must be rebuilt into the recency_at contract.

    v7 stored no date for timestamp-free captures; v8 stored the file mtime as
    started_at/last_activity. A version mismatch alone forces the rebuild.
    """
    path = tmp_path / "captured.jsonl"
    path.write_text(
        '{"type":"available_commands","commands":[]}\n'
        '{"type":"text","content":"Inspect discovery"}\n'
        '{"type":"tool_call","toolName":"run_terminal_command","toolCallId":"ref-1",'
        '"rawInput":{"command":"gh pr view 3216 --repo gptme/gptme-contrib"}}\n'
    )
    modified = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(microsecond=0)
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    assert session_index.build_index(paths=[path]).indexed == 1
    # Model the persisted old state with the same source identity, size and
    # mtime. A normal incremental run would skip this file.
    old_start = None if old_version == 7 else modified.isoformat()
    with closing(sqlite3.connect(session_index.default_index_path())) as conn:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'version'", (str(old_version),))
        conn.execute(
            "UPDATE sessions SET started_at = ?, last_activity = ?", (old_start, old_start)
        )
        conn.commit()
    fingerprint = path.stat()
    monkeypatch.setenv("GROK_TRAJECTORY_DIR", str(tmp_path))
    monkeypatch.setenv("GPTME_LOGS_DIR", str(tmp_path / "no-gptme-logs"))
    for name in list(session_index._DISCOVERERS):
        if name != "grok":
            monkeypatch.setitem(session_index._DISCOVERERS, name, lambda start, end: [])

    stats = session_index.build_index(days=2)
    assert (stats.discovered, stats.indexed, stats.unchanged, stats.failed) == (1, 1, 0, 0)
    assert path.stat() == fingerprint
    with closing(sqlite3.connect(session_index.default_index_path())) as conn:
        row = conn.execute("SELECT started_at, last_activity, recency_at FROM sessions").fetchone()
    assert row == (None, None, modified.isoformat())
    hits = session_index.search_index("discovery", days=2).results
    assert len(hits) == 1
    assert hits[0].started_at is None
    since = (modified - timedelta(hours=1)).isoformat()
    assert session_index.refs_for("gptme/gptme-contrib#3216", since=since).sessions
    assert session_index.build_index(days=2).unchanged == 1


def test_touched_or_copied_capture_is_not_a_new_session_start(tmp_path):
    """Moving the mtime moves only the recency proxy, never a measured start."""
    original = tmp_path / "original.jsonl"
    original.write_text(
        '{"type":"available_commands","commands":[]}\n{"type":"text","content":"hi"}\n'
    )
    old = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    os.utime(original, (old.timestamp(), old.timestamp()))
    copy = tmp_path / "copy.jsonl"
    shutil.copyfile(original, copy)  # copy gets a fresh mtime
    new = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    os.utime(copy, (new.timestamp(), new.timestamp()))

    before, after = read_transcript(original), read_transcript(copy)
    assert before.file_modified_at == old.isoformat()
    assert after.file_modified_at == new.isoformat()
    assert before.harness == after.harness == "grok"
    for transcript in (before, after):
        assert transcript.started_at is None
        assert transcript.last_activity is None


def test_grok_recorded_timestamps_override_mtime(tmp_path):
    path = tmp_path / "timestamped.jsonl"
    path.write_text(
        '{"type":"available_commands","commands":[]}\n'
        '{"type":"text","content":"first","timestamp":"2026-12-01T10:00:00Z"}\n'
        '{"type":"thought","content":"last","timestamp":"2026-12-01T10:01:00Z"}\n'
    )
    later = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc).timestamp()
    os.utime(path, (later, later))  # touching must not move recorded bounds
    transcript = read_transcript(path)
    assert transcript.started_at == "2026-12-01T10:00:00+00:00"
    assert transcript.last_activity == "2026-12-01T10:01:00+00:00"
    assert transcript.file_modified_at is None
