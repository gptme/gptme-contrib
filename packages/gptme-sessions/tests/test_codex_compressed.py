"""Codex rollouts compressed as ``.jsonl.zst``.

Codex CLI compresses older rollouts, so discovery, the transcript reader and
session identity must treat them like the plain file.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import pytest

from gptme_sessions.discovery import (
    discover_codex_sessions,
    extract_project,
    extract_session_name,
)
from gptme_sessions.transcript import read_transcript

# --- compressed Codex rollouts (.jsonl.zst) ---


def _write_zst(path: Path, text: str) -> None:
    import zstandard

    path.write_bytes(zstandard.ZstdCompressor().compress(text.encode()))


def _codex_rollout_text(session_id: str = "01a078c0-2ff3-7080-a370-221c9c968dae") -> str:
    rows = [
        {
            "timestamp": "2026-03-05T10:00:00Z",
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": "/tmp/project", "originator": "codex_cli"},
        },
        {
            "timestamp": "2026-03-05T10:00:01Z",
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "hello compressed"},
        },
    ]
    return "".join(json.dumps(r) + "\n" for r in rows)


def test_discover_codex_sessions_finds_compressed_rollouts(tmp_path: Path) -> None:
    """Codex compresses older rollouts as .jsonl.zst; discovery must see them."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    plain = day / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl"
    plain.write_text(_codex_rollout_text())
    compressed = day / "rollout-2026-03-04T10-00-00-0bb178c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert plain in result
    assert compressed in result


def test_discover_codex_sessions_reports_skipped_without_decompressor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With no decompressor, say how many compressed sessions were skipped."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    compressed = day / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    monkeypatch.setattr("gptme_sessions.discovery.decompressor_available", lambda: False)
    with caplog.at_level("WARNING", logger="gptme_sessions.discovery"):
        result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert result == []
    assert any("Skipped 1 compressed Codex rollout" in r.getMessage() for r in caplog.records)


def test_compressed_rollout_keeps_session_name_and_transcript(tmp_path: Path) -> None:
    """A rollout compressed from .jsonl stays one session with the same content."""
    stem = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    plain = tmp_path / f"{stem}.jsonl"
    plain.write_text(_codex_rollout_text())
    compressed = tmp_path / f"{stem}.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    assert extract_session_name("codex", plain) == extract_session_name("codex", compressed)
    assert extract_session_name("codex", compressed) == "01a078c0"

    plain_t = read_transcript(plain)
    compressed_t = read_transcript(compressed)
    assert compressed_t.session_id == plain_t.session_id
    assert compressed_t.harness == plain_t.harness
    assert [m.content for m in compressed_t.messages] == [m.content for m in plain_t.messages]
    assert any("hello compressed" in m.content for m in compressed_t.messages)


def test_first_event_cwd_reads_compressed_rollout(tmp_path: Path) -> None:
    """Project attribution works for a compressed rollout."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    compressed = day / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())

    assert extract_project("codex", compressed) == "/tmp/project"


def test_one_copy_per_session_when_both_forms_exist(tmp_path: Path) -> None:
    """Codex can leave X.jsonl and X.jsonl.zst side by side; report one session."""
    day = tmp_path / "2026" / "03" / "05"
    day.mkdir(parents=True)
    stem = "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae"
    plain = day / f"{stem}.jsonl"
    plain.write_text(_codex_rollout_text())
    compressed = day / f"{stem}.jsonl.zst"
    _write_zst(compressed, _codex_rollout_text())
    os.utime(plain, (1_700_000_000, 1_700_000_000))
    os.utime(compressed, (1_700_000_100, 1_700_000_100))

    result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert result == [compressed]

    # On a tie the plain rollout wins: it is the form Codex appends to.
    os.utime(compressed, (1_700_000_000, 1_700_000_000))
    result = discover_codex_sessions(date(2026, 3, 5), date(2026, 3, 5), codex_dir=tmp_path)
    assert result == [plain]


def test_session_start_comes_from_compressed_rollout(tmp_path: Path) -> None:
    """A compressed rollout keeps its recorded start time, not a placeholder."""
    from gptme_sessions.discovery import _quick_datetime_from_jsonl

    compressed = (
        tmp_path / "rollout-2026-03-05T10-00-00-01a078c0-2ff3-7080-a370-221c9c968dae.jsonl.zst"
    )
    _write_zst(compressed, _codex_rollout_text())

    started = _quick_datetime_from_jsonl(compressed)
    assert started is not None
    assert started.isoformat() == "2026-03-05T10:00:00+00:00"
