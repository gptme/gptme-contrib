"""Dedup interval parsing across naive and timezone-aware timestamps (#3564).

``sync`` writes ``session_dt.isoformat()`` without a timezone while
``append``/``post_session`` write ``+00:00``. Comparing the two raised
TypeError and aborted the whole dedup ledger.
"""

from datetime import timezone

from gptme_sessions.cli import _find_duplicate_groups, _record_interval
from gptme_sessions.record import SessionRecord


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
