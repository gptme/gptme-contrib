"""Tests for the turn_meta side table and in-place v20 -> v21 migration."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from gptme_sessions import index_upgrade, session_index


def _write_gptme_session(directory: Path, name: str, messages: list[dict[str, str]]) -> Path:
    session_dir = directory / name
    session_dir.mkdir(parents=True, exist_ok=True)
    log_path = session_dir / "conversation.jsonl"
    with log_path.open("w", encoding="utf-8") as handle:
        for msg in messages:
            handle.write(json.dumps(msg) + "\n")
    return log_path


def test_turn_meta_synced_by_triggers_and_used_by_ranked_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_path = tmp_path / "index.db"
    monkeypatch.setenv(session_index.INDEX_ENV, str(index_path))

    s1 = _write_gptme_session(
        tmp_path / "logs",
        "2026-12-30-alpha",
        [
            {"role": "user", "content": "Investigate perf bottleneck in session_index.py"},
            {
                "role": "assistant",
                "content": "Found claim denied and perf issue in session_index.py",
            },
        ],
    )
    s2 = _write_gptme_session(
        tmp_path / "logs",
        "2026-12-31-beta",
        [
            {"role": "user", "content": "Check perf regression"},
            {"role": "assistant", "content": "Fixed perf with turn_meta side table"},
        ],
    )

    session_index.build_index(index_path, paths=[s1, s2])

    conn = sqlite3.connect(index_path)
    try:
        rows = conn.execute(
            "SELECT id, session_key, seq, role FROM turn_rows ORDER BY id"
        ).fetchall()
        meta = conn.execute(
            "SELECT id, session_key, seq, role FROM turn_meta ORDER BY id"
        ).fetchall()
        assert meta == rows
        assert len(meta) == 4

        # UPDATE trigger keeps turn_meta in sync
        first_id = rows[0][0]
        conn.execute("UPDATE turn_rows SET role = 'system' WHERE id = ?", (first_id,))
        assert conn.execute("SELECT role FROM turn_meta WHERE id = ?", (first_id,)).fetchone() == (
            "system",
        )
        conn.execute("UPDATE turn_rows SET role = ? WHERE id = ?", (rows[0][3], first_id))

        # DELETE trigger keeps turn_meta in sync
        last_id = rows[-1][0]
        conn.execute("DELETE FROM turn_rows WHERE id = ?", (last_id,))
        assert conn.execute("SELECT 1 FROM turn_meta WHERE id = ?", (last_id,)).fetchone() is None
        conn.rollback()

        # Verify _ranked_turns reads turn_meta and does not touch turn_rows
        accessed: set[str] = set()

        def _authorizer(
            action: int,
            arg1: str | None,
            arg2: str | None,
            db_name: str | None,
            trigger_name: str | None,
        ) -> int:
            if action == sqlite3.SQLITE_READ and arg1:
                accessed.add(arg1)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(_authorizer)
        try:
            ranked = session_index._ranked_turns(
                conn,
                "perf",
                harness=None,
                days=None,
                role=None,
                file_path=None,
                max_results=10,
            )
        finally:
            conn.set_authorizer(None)
        assert ranked
        assert "turn_meta" in accessed
        assert "turn_rows" not in accessed
    finally:
        conn.close()


def test_search_matches_with_and_without_turn_meta_and_upgrades_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_path = tmp_path / "index.db"
    monkeypatch.setenv(session_index.INDEX_ENV, str(index_path))

    s1 = _write_gptme_session(
        tmp_path / "logs",
        "2026-12-30-alpha",
        [
            {"role": "user", "content": "Investigate perf bottleneck in session_index.py"},
            {
                "role": "assistant",
                "content": "Found claim denied and perf issue in session_index.py",
            },
        ],
    )
    s2 = _write_gptme_session(
        tmp_path / "logs",
        "2026-12-31-beta",
        [
            {"role": "user", "content": "Check perf regression"},
            {"role": "assistant", "content": "Fixed perf with turn_meta side table"},
        ],
    )

    session_index.build_index(index_path, paths=[s1, s2])
    # Model an index built earlier, so the upgrade cannot share its timestamp.
    with sqlite3.connect(index_path) as conn:
        conn.execute("UPDATE meta SET value = '2026-12-30T00:00:00+00:00' WHERE key = 'updated_at'")
    conn.close()

    queries = [
        {"query": "perf"},
        {"query": '"claim denied"'},
        {"query": "perf", "role": "assistant"},
        {"query": "perf", "harness": "gptme"},
        {"query": "perf", "file_path": "session_index.py"},
    ]
    with_meta = [session_index.search_index(path=index_path, **q) for q in queries]

    # Simulate a v20 index (no turn_meta table or triggers)
    conn = sqlite3.connect(index_path)
    try:
        conn.execute("DROP TRIGGER turn_meta_ai")
        conn.execute("DROP TRIGGER turn_meta_ad")
        conn.execute("DROP TRIGGER turn_meta_au")
        conn.execute("DROP TABLE turn_meta")
        conn.execute("UPDATE meta SET value = '20' WHERE key = 'version'")
        conn.commit()
    finally:
        conn.close()

    # Fallback path on v20 index returns identical results
    without_meta = [
        session_index.search_index(path=index_path, allow_older=True, **q) for q in queries
    ]
    assert without_meta == with_meta

    # In-place upgrade from v20 -> v21 needs no rebuild and backfills turn_meta
    assert not index_upgrade.needs_rebuild(index_path)
    assert index_upgrade.due_share(index_path) == 0.0
    stats = session_index.build_index(index_path, paths=[s1, s2])
    assert stats.indexed == 0

    conn = sqlite3.connect(index_path)
    try:
        assert session_index._stored_version(conn) == session_index.INDEX_VERSION
        rows = conn.execute(
            "SELECT id, session_key, seq, role FROM turn_rows ORDER BY id"
        ).fetchall()
        meta = conn.execute(
            "SELECT id, session_key, seq, role FROM turn_meta ORDER BY id"
        ).fetchall()
        assert meta == rows
    finally:
        conn.close()

    after_upgrade = [session_index.search_index(path=index_path, **q) for q in queries]
    assert after_upgrade[0].updated_at != with_meta[0].updated_at
    assert [replace(result, updated_at=None) for result in after_upgrade] == [
        replace(result, updated_at=None) for result in with_meta
    ]


@pytest.mark.parametrize("failure", ["trigger", "backfill", "interrupt"])
@pytest.mark.parametrize("already_in_transaction", [False, True])
def test_failed_upgrade_keeps_old_search_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    already_in_transaction: bool,
) -> None:
    index_path = tmp_path / "index.db"
    source = _write_gptme_session(
        tmp_path / "logs",
        "2026-12-30-alpha",
        [
            {"role": "user", "content": "Investigate perf bottleneck"},
            {"role": "assistant", "content": "Found perf issue"},
        ],
    )
    session_index.build_index(index_path, paths=[source])
    before = session_index.search_index("perf", path=index_path)
    assert before.results
    with sqlite3.connect(index_path) as conn:
        for name in ("turn_meta_ai", "turn_meta_ad", "turn_meta_au"):
            conn.execute(f"DROP TRIGGER {name}")
        conn.execute("DROP TABLE turn_meta")
        conn.execute("UPDATE meta SET value = '20' WHERE key = 'version'")
    conn.close()

    connect = session_index._connect_writer
    opened: list[sqlite3.Connection] = []

    def failing_writer(
        path: Path, fresh: bool, carry: Path, *, stage: bool = False
    ) -> tuple[sqlite3.Connection, int]:
        writer, carried = connect(path, fresh, carry, stage=stage)
        opened.append(writer)
        if already_in_transaction:
            writer.execute("INSERT INTO meta VALUES ('test_pending', '1')")
        assert writer.in_transaction == already_in_transaction

        def authorize(
            action: int,
            arg1: str | None,
            arg2: str | None,
            db: str | None,
            trigger: str | None,
        ) -> int:
            denied = (
                failure == "trigger"
                and action == sqlite3.SQLITE_CREATE_TRIGGER
                and arg1 == "turn_meta_ad"
            ) or (
                failure == "backfill"
                and action == sqlite3.SQLITE_INSERT
                and arg1 == "turn_meta"
                and trigger is None
            )
            return sqlite3.SQLITE_DENY if denied else sqlite3.SQLITE_OK

        def trace(sql: str) -> None:
            if failure == "interrupt" and sql.startswith("INSERT OR IGNORE INTO turn_meta"):
                writer.set_progress_handler(lambda: 1, 1)

        writer.set_authorizer(authorize)
        writer.set_trace_callback(trace)
        return writer, carried

    try:
        with monkeypatch.context() as failing:
            failing.setattr(session_index, "_connect_writer", failing_writer)
            with pytest.raises(sqlite3.DatabaseError):
                session_index.build_index(index_path, paths=[source])
            assert not opened[-1].in_transaction
    finally:
        for writer in opened:
            writer.close()

    with sqlite3.connect(index_path) as conn:
        assert session_index._stored_version(conn) == 20
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'turn_meta%'").fetchall()
            == []
        )
        assert (
            conn.execute(
                "SELECT value FROM meta WHERE key IN ('upgrading_to', 'test_pending')"
            ).fetchall()
            == []
        )
    conn.close()
    assert session_index.search_index("perf", path=index_path, allow_older=True) == before

    stats = session_index.build_index(index_path, paths=[source])
    assert stats.indexed == 0  # retry backfills metadata without rereading transcripts
    with sqlite3.connect(index_path) as conn:
        assert session_index._stored_version(conn) == session_index.INDEX_VERSION
        assert (
            conn.execute("SELECT id, session_key, seq, role FROM turn_meta ORDER BY id").fetchall()
            == conn.execute(
                "SELECT id, session_key, seq, role FROM turn_rows ORDER BY id"
            ).fetchall()
        )
    conn.close()
    assert session_index.search_index("perf", path=index_path).results == before.results
