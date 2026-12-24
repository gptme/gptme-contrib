"""Newest-first Claude Code discovery opens only the transcripts it reports."""

from __future__ import annotations

import json
import os
import random
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme_sessions import discovery
from gptme_sessions.discovery import discover_cc_sessions, list_cc_transcripts
from gptme_sessions.reader_cli import cli

NOW = datetime.now(timezone.utc).replace(microsecond=0)
START, END = NOW.date() - timedelta(days=10), NOW.date()


def _session(root: Path, project: str, name: str, *, started: float, written: float) -> Path:
    """Write a transcript that started and was last written that many days ago."""
    path = root / project / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = (NOW - timedelta(days=started)).isoformat()
    path.write_text(json.dumps({"type": "user", "timestamp": ts, "pad": "x" * 5000}) + "\n")
    mtime = (NOW - timedelta(days=written)).timestamp()
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the transcripts opened to read a start date."""
    names: list[str] = []
    read = discovery._quick_datetime_from_jsonl

    def spy(path: Path, *args: str) -> datetime | None:
        names.append(path.stem)
        return read(path, *args)

    monkeypatch.setattr(discovery, "_quick_datetime_from_jsonl", spy)
    return names


def test_opens_only_as_many_as_requested(tmp_path: Path, opened: list[str]) -> None:
    for i in range(50):
        _session(tmp_path, f"p{i % 4}", f"s{i:02d}", started=i / 10 + 0.05, written=i / 10)
    dates: dict[Path, date] = {}
    found = discover_cc_sessions(
        START, END, cc_dir=tmp_path, extra_dirs=(), newest=5, start_dates=dates
    )
    assert {p.stem for p in found} == {"s00", "s01", "s02", "s03", "s04"}
    assert opened == ["s00", "s01", "s02", "s03", "s04"]
    assert dates == {p: discovery.session_date_from_path("claude-code", p) for p in found}


def test_newest_matches_the_full_scan(tmp_path: Path) -> None:
    """Same sessions in the same order as cutting the full scan down by file time."""
    rng = random.Random(6)
    roots = [tmp_path / "live", tmp_path / "archive"]
    for i in range(120):
        written = rng.uniform(0, 14)
        started = written + rng.choice([0, 0.1, 3, 8])
        _session(rng.choice(roots), f"p{i % 7}", f"s{i}", started=started, written=written)
        if i % 5 == 0:  # a copy in the other root, with its own file time and start
            _session(
                rng.choice(roots), "copy", f"s{i}", started=rng.uniform(5, 16), written=written / 2
            )
    every = discover_cc_sessions(START, END, cc_dir=roots[0], extra_dirs=roots[1:])
    assert 40 < len(every) < 120
    for n in (1, 7, 40, len(every), 500):
        by_time = sorted(every, key=lambda p: p.stat().st_mtime, reverse=True)[:n]
        got = discover_cc_sessions(START, END, cc_dir=roots[0], extra_dirs=roots[1:], newest=n)
        assert got == [p for p in every if p in set(by_time)]


def test_list_cc_transcripts_opens_nothing(tmp_path: Path, opened: list[str]) -> None:
    _session(tmp_path, "p", "old-start", started=20, written=1)
    _session(tmp_path, "p", "recent", started=0.5, written=0.2)
    _session(tmp_path, "p", "stale", started=30, written=20)
    found = list_cc_transcripts(START, cc_dir=tmp_path, extra_dirs=())
    assert [p.stem for p in found] == ["recent", "old-start"]
    assert opened == []


def _discover(root: Path, *args: str) -> list[dict]:
    result = CliRunner().invoke(
        cli,
        ["--sessions-dir", str(root.parent / "store")]  # keep `synced` off the real store
        + ["discover", "--harness", "claude-code", "--since", "10d", "--json"]
        + ["--root", f"claude-code={root}", *args],
    )
    assert result.exit_code == 0, result.output
    sessions: list[dict] = json.loads(result.output)["sessions"]
    return sessions


def test_cli_reads_each_transcript_once(tmp_path: Path, opened: list[str]) -> None:
    root = tmp_path / "projects"
    paths = [_session(root, "p", f"s{i}", started=i + 1, written=i) for i in range(6)]
    rows = _discover(root)
    assert sorted(opened) == [f"s{i}" for i in range(6)]
    assert {r["path"]: r["session_date"] for r in rows} == {
        str(p): str((NOW - timedelta(days=i + 1)).date()) for i, p in enumerate(paths)
    }


def test_cli_newest_and_undated(tmp_path: Path, opened: list[str]) -> None:
    root = tmp_path / "projects"
    for i in range(6):
        _session(root, "p", f"s{i}", started=i + 1, written=i)
    full = _discover(root)
    opened.clear()
    assert _discover(root, "--cc-newest", "2") == full[-2:]
    assert opened == ["s0", "s1"]
    opened.clear()
    undated = _discover(root, "--cc-undated")
    assert {r["path"] for r in undated} == {r["path"] for r in full}
    assert {r["session_date"] for r in undated} == {None}
    assert opened == []


def test_cli_rejects_newest_with_undated() -> None:
    result = CliRunner().invoke(cli, ["discover", "--cc-newest", "2", "--cc-undated"])
    assert result.exit_code == 2
    assert "cannot be combined" in result.output
