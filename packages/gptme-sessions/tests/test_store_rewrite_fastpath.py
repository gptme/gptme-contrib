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


def test_rewrite_fast_path_still_persists_ids_for_idless_rows(tmp_path: Path) -> None:
    """Rows without a top-level non-empty string session_id take the parse path.

    A nested ``session_id`` key or a falsy non-string id (0/false) must still get
    a derived ``noid-`` id persisted, as the slow path does (#2338).
    """
    import json

    store = SessionStore(sessions_dir=tmp_path, sessions_file="session-records.jsonl")
    target = SessionRecord(session_id="target", harness="claude-code", model="m")
    store.append(target)
    rows = [
        {"timestamp": "2026-01-01T00:00:00+00:00", "dispatch_cause": {"session_id": "abc"}},
        {"session_id": 0, "timestamp": "2026-01-02T00:00:00+00:00"},
        {"session_id": False, "timestamp": "2026-01-03T00:00:00+00:00"},
    ]
    with open(store.path, "a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")

    store.rewrite([SessionRecord.from_dict(target.to_dict())])

    persisted = [json.loads(line) for line in store.path.read_text().splitlines()]
    idless = persisted[1:]
    assert len(idless) == 3
    for row in idless:
        assert str(row["session_id"]).startswith("noid-")
        assert row["session_id_derived"] is True


def test_rewrite_fast_path_sees_escaped_duplicate_session_id_key(tmp_path: Path) -> None:
    """A duplicate ``session_id`` key with an escaped target value is still the target.

    ``json.loads`` keeps the last duplicate key, so this row's effective id is
    ``target``; the raw text never contains that literal, so the substring check
    alone would keep the stale row next to the upserted one.
    """
    import json

    store = SessionStore(sessions_dir=tmp_path, sessions_file="session-records.jsonl")
    with open(store.path, "w", encoding="utf-8") as f:
        f.write('{"session_id": "other", "session_id": "tar\\u0067et", "outcome": "stale"}\n')

    updated = SessionRecord(session_id="target", harness="claude-code", model="m")
    updated.outcome = "productive"
    store.rewrite([updated])

    rows = [json.loads(line) for line in store.path.read_text().splitlines()]
    assert [r["session_id"] for r in rows] == ["target"]
    assert rows[0]["outcome"] == "productive"


def test_rewrite_fast_path_persists_id_when_duplicate_session_id_is_falsy(tmp_path: Path) -> None:
    """A later duplicate ``session_id`` of null/"" makes the row id-less: derive and persist."""
    import json

    store = SessionStore(sessions_dir=tmp_path, sessions_file="session-records.jsonl")
    store.append(SessionRecord(session_id="target", harness="claude-code", model="m"))
    with open(store.path, "a", encoding="utf-8") as f:
        f.write(
            '{"session_id": "abc", "session_id": null, "timestamp": "2026-01-01T00:00:00+00:00"}\n'
        )
        f.write(
            '{"session_id": "abd", "session_id": "", "timestamp": "2026-01-02T00:00:00+00:00"}\n'
        )

    store.rewrite([SessionRecord(session_id="target", harness="claude-code", model="m")])

    rows = [json.loads(line) for line in store.path.read_text().splitlines()]
    for row in rows[1:]:
        assert str(row["session_id"]).startswith("noid-")
        assert row["session_id_derived"] is True
