"""Tests for the sessions_by_coverage covering index and in-place v22 -> v23 migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from gptme_sessions import index_upgrade, lineage, session_index


def _insert_session(
    conn: sqlite3.Connection,
    *,
    key: int,
    harness: str,
    recency_at: str,
    kind: str,
    parent_reason: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO sessions ("
        "key, session_id, harness, recency_at, path, turn_count, parent_reason, kind"
        ") VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
        (key, f"sess-{key}", harness, recency_at, f"/tmp/sess-{key}.jsonl", parent_reason, kind),
    )


def _coverage_plan(conn: sqlite3.Connection, **filters: str | None) -> list[str]:
    """Query plan of the statement that ``lineage.coverage()`` itself sends."""
    sent: list[str] = []
    conn.set_trace_callback(sent.append)
    try:
        lineage.coverage(conn, None, False, **filters)
    finally:
        conn.set_trace_callback(None)
    (statement,) = sent
    return [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}")]


def test_coverage_uses_covering_index_and_matches_unindexed_counts() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(session_index._SCHEMA)

    rows = [
        (1, "claude-code", "2026-12-30T10:00:00Z", "work", None),
        (2, "claude-code", "2026-12-31T10:00:00Z", "work", "subagent"),
        (3, "claude-code", "2027-01-01T10:00:00Z", "eval", None),
        (4, "gptme", "2027-01-01T12:00:00Z", "work", None),
        (5, "gptme", "2027-01-01T14:00:00Z", "test", None),
        (6, "codex", "2027-01-02T00:00:00Z", "unknown", None),
        (7, "codex", "2027-01-02T00:05:00Z", "work", "subagent"),
    ]
    for key, harness, recency_at, kind, parent_reason in rows:
        _insert_session(
            conn,
            key=key,
            harness=harness,
            recency_at=recency_at,
            kind=kind,
            parent_reason=parent_reason,
        )

    cases = [
        (None, False, None, None),
        (None, True, None, None),
        (None, False, "claude-code", None),
        (None, True, None, "2027-01-01"),
        (None, False, "gptme", "2027-01-01"),
        (("work", "eval"), True, None, "2026-12-31"),
    ]

    plan_all = _coverage_plan(conn)
    assert any("COVERING INDEX sessions_by_coverage" in step for step in plan_all), plan_all

    # With a start date, the index is searched from that date on, not read in full.
    for harness in (None, "gptme"):
        plan_since = _coverage_plan(conn, harness=harness, since="2027-01-01")
        assert any(
            "COVERING INDEX sessions_by_coverage" in step and "recency_at>?" in step
            for step in plan_since
        ), plan_since

    indexed = [
        lineage.coverage(conn, kinds, subagents, harness=harness, since=since)
        for kinds, subagents, harness, since in cases
    ]

    conn.execute("DROP INDEX sessions_by_coverage")
    unindexed = [
        lineage.coverage(conn, kinds, subagents, harness=harness, since=since)
        for kinds, subagents, harness, since in cases
    ]

    assert indexed == unindexed
    conn.close()


def test_inplace_upgrade_v22_to_v23_creates_coverage_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_path = tmp_path / "index.db"
    monkeypatch.setenv(session_index.INDEX_ENV, str(index_path))

    session_dir = tmp_path / "logs" / "2027-01-01-alpha"
    session_dir.mkdir(parents=True)
    log_path = session_dir / "conversation.jsonl"
    log_path.write_text(json.dumps({"role": "user", "content": "hello"}) + "\n", encoding="utf-8")

    session_index.build_index(index_path, paths=[log_path])

    # Simulate a v22 index without sessions_by_coverage.
    conn = sqlite3.connect(index_path)
    try:
        conn.execute("DROP INDEX sessions_by_coverage")
        conn.execute("UPDATE meta SET value = '22' WHERE key = 'version'")
        conn.commit()
    finally:
        conn.close()

    assert not index_upgrade.needs_rebuild(index_path)
    assert index_upgrade.due_share(index_path) == 0.0

    session_index.build_index(index_path, paths=[log_path])

    conn = sqlite3.connect(index_path)
    try:
        assert session_index._stored_version(conn) == session_index.INDEX_VERSION
        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'sessions_by_coverage'"
        ).fetchone()
        assert has_idx is not None
    finally:
        conn.close()
