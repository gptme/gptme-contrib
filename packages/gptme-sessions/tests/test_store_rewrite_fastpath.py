"""Tests for the small-upsert verbatim fast path in SessionStore.rewrite()."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import gptme_session_records.store as store_mod
from gptme_sessions.record import SessionRecord
from gptme_sessions.store import SessionStore


def test_rewrite_single_record_skips_parsing_untouched_rows(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Single-record upsert passes untouched rows through verbatim without _parse_row."""
    store = SessionStore(sessions_dir=tmp_path, sessions_file="session-records.jsonl")
    records = [
        SessionRecord(
            session_id=f"sess-{i:04d}",
            harness="claude-code",
            model="claude-opus-5-6",
            run_type="autonomous",
            category="code",
            outcome="productive",
        )
        for i in range(10)
    ]
    for rec in records:
        store.append(rec)

    parse_calls = 0
    orig_parse_row = store_mod._parse_row

    def _counting_parse_row(line: str, taken_ids: set[str]) -> SessionRecord:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse_row(line, taken_ids)

    monkeypatch.setattr(store_mod, "_parse_row", _counting_parse_row)

    updated = SessionRecord.from_dict(records[-1].to_dict())
    updated.outcome = "noop"
    store.rewrite([updated])

    # Only the single matching row should have been parsed.
    assert parse_calls == 1

    reloaded = store.load_all()
    assert [r.session_id for r in reloaded] == [f"sess-{i:04d}" for i in range(10)]
    assert reloaded[-1].outcome == "noop"
    assert all(r.outcome == "productive" for r in reloaded[:-1])
