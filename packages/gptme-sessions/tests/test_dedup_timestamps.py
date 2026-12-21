"""Dedup interval parsing across naive and timezone-aware timestamps (#3564).

``sync`` writes ``session_dt.isoformat()`` without a timezone while
``append``/``post_session`` write ``+00:00``. Comparing the two raised
TypeError and aborted the whole dedup ledger.
"""

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions.cli import _find_duplicate_groups, _record_interval, cli
from gptme_sessions.discovery import session_datetime_from_path
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore


@pytest.fixture(autouse=True)
def utc_host(monkeypatch: pytest.MonkeyPatch):
    """Keep the original same-wall-clock examples independent of the test host."""
    monkeypatch.setenv("TZ", "UTC0")
    time.tzset()
    try:
        yield
    finally:
        monkeypatch.undo()
        time.tzset()


def _record(session_id: str, start: str, end: str) -> SessionRecord:
    return SessionRecord(session_id=session_id, harness="gptme", start_time=start, end_time=end)


def test_naive_interval_is_normalised_to_utc() -> None:
    interval = _record_interval(_record("naive", "2026-05-31T10:00:00", "2026-05-31T10:10:00"))
    assert interval is not None
    start, end = interval
    assert start.tzinfo == timezone.utc
    assert end.tzinfo == timezone.utc


def test_mixed_naive_and_aware_records_are_grouped() -> None:
    records = [
        _record("naive", "2026-05-31T10:00:00", "2026-05-31T10:10:00"),
        _record("aware", "2026-05-31T10:02:00+00:00", "2026-05-31T10:12:00+00:00"),
    ]

    groups = _find_duplicate_groups(records, min_overlap=0.5)

    assert len(groups) == 1
    assert {r.session_id for r in groups[0]} == {"naive", "aware"}


@pytest.mark.parametrize("tz,local_hour", [("UTC0", 10), ("UTC-2", 12), ("UTC+5", 5)])
@pytest.mark.parametrize("explicit_interval", [False, True])
def test_dedup_local_sync_timestamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tz: str,
    local_hour: int,
    explicit_interval: bool,
) -> None:
    """Exercise discovery's sync input and the real CLI on a non-UTC host."""
    monkeypatch.setenv("TZ", tz)
    time.tzset()
    conversation = tmp_path / "conversation.jsonl"
    conversation.write_text(
        json.dumps(
            {
                "role": "user",
                "content": "hello",
                "timestamp": datetime(2026, 5, 31, local_hour).isoformat(),
            }
        )
        + "\n"
    )
    session_dt = session_datetime_from_path("gptme", conversation)
    assert session_dt is not None
    store_dir = tmp_path / "store"
    store = SessionStore(sessions_dir=store_dir)
    naive = SessionRecord(
        session_id="sync",
        harness="gptme",
        timestamp=session_dt.isoformat(),
        duration_seconds=600,
    )
    if explicit_interval:
        naive.start_time = session_dt.isoformat()
        naive.end_time = datetime(2026, 5, 31, local_hour, 10).isoformat()
    for record in (
        naive,
        _record("same-session", "2026-05-31T10:00:00+00:00", "2026-05-31T10:10:00Z"),
        _record("different-session", "2026-05-31T12:00:00Z", "2026-05-31T12:10:00Z"),
    ):
        store.append(record)
    result = CliRunner().invoke(cli, ["--sessions-dir", str(store_dir), "dedup", "--json"])
    assert result.exit_code == 0, result.output
    rows = store.load_all()
    merged = [r for r in rows if r._legacy_fields.get("duplicate_of")]
    assert len(merged) == 1
    assert {merged[0].session_id, merged[0]._legacy_fields["duplicate_of"]} == {
        "sync",
        "same-session",
    }
    assert not next(r for r in rows if r.session_id == "different-session")._legacy_fields.get(
        "duplicate_of"
    )
