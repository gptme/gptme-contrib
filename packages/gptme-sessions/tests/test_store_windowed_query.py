"""A windowed query reads only the archives that can reach into the window."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore

NOW = datetime.now(timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    """Sessions 400, 40, 10 and 1 days old; all but the last are archived."""
    store = SessionStore(sessions_dir=tmp_path)
    with store.path.open("w") as f:
        for name, days in (("ancient", 400), ("older", 40), ("recent", 10), ("today", 1)):
            # outcome_class is written by the host, not a SessionRecord field.
            row = {"session_id": name, "timestamp": _iso(days), "outcome_class": "noop"}
            f.write(json.dumps(row) + "\n")
    store.rotate(keep_days=5)
    return store


def _record_reads(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    read: list[str] = []
    original = SessionStore._iter_path

    def spy(self: SessionStore, path: Path):
        read.append(path.name)
        return original(self, path)

    monkeypatch.setattr(SessionStore, "_iter_path", spy)
    return read


def test_window_finds_archived_records_and_skips_older_archives(store, monkeypatch) -> None:
    read = _record_reads(store, monkeypatch)
    assert [r.session_id for r in store.query(since_days=20)] == ["recent", "today"]
    ancient = f"session-records-archive-{NOW - timedelta(days=400):%Y-%m}.jsonl"
    assert (store.sessions_dir / ancient).exists()
    assert ancient not in read
    assert store.path.name in read


@pytest.mark.parametrize("since_days", [None, 10**9])
def test_no_window_reads_everything(store, since_days) -> None:
    ids = [r.session_id for r in store.query(since_days=since_days)]
    assert ids == ["ancient", "older", "recent", "today"]


def test_month_edge_keeps_the_month_before(tmp_path: Path) -> None:
    # Archived under its own offset's month: 2026-06-30 local is 07-01 in UTC.
    store = SessionStore(sessions_dir=tmp_path)
    store.append(SessionRecord(session_id="edge", timestamp="2026-06-30T23:30:00-08:00"))
    store.rotate(keep_days=0, now=datetime(2026, 9, 1, tzinfo=timezone.utc))
    since = datetime(2026, 7, 1, tzinfo=timezone.utc)
    assert [p.name for p in store.archive_paths(since)] == ["session-records-archive-2026-06.jsonl"]
    assert store.archive_paths(since + timedelta(days=2)) == []


def test_archive_with_another_name_is_always_read(tmp_path: Path) -> None:
    store = SessionStore(sessions_dir=tmp_path)
    for name in ("pre-2026-04", "2020-01", "2020-01-part2"):
        (tmp_path / f"session-records-archive-{name}.jsonl").write_text("")
    assert [p.stem for p in store.archive_paths(NOW)] == [
        "session-records-archive-2020-01-part2",
        "session-records-archive-pre-2026-04",
    ]


def test_runs_class_share_covers_archived_rows_in_the_window(store) -> None:
    args = ["--sessions-dir", str(store.sessions_dir), "runs", "--since", "20d", "--json"]
    result = CliRunner().invoke(cli, [*args, "--non-worthwhile-class", "noop"])
    assert result.exit_code == 0, result.output
    share = json.loads(result.output)["class_share"]
    assert (share["total"], share["non_worthwhile"]) == (2, 2)
