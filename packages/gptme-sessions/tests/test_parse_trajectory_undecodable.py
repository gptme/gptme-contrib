"""A torn UTF-8 line must not discard the complete records before it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.session_index import build_index, search_index
from gptme_sessions.trajectory import parse_trajectory

TORN = b'{"role":"assistant","content":"caf\xc3'
GPTME = {"role": "user", "content": "keep searchable", "timestamp": "2026-12-18T00:00:00+00:00"}
CLAUDE = {
    "type": "user",
    "timestamp": "2026-12-18T00:00:00Z",
    "message": {"role": "user", "content": "keep searchable"},
}
CODEX = {"type": "session_meta", "payload": {"id": "s", "originator": "codex_exec"}}
PI = {"type": "session", "version": 3, "id": "s", "timestamp": "2026-12-18T00:00:00Z", "cwd": "/"}


def _write(path: Path, *lines: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(lines))
    return path


def _row(record: dict) -> bytes:
    return json.dumps(record).encode() + b"\n"


@pytest.mark.parametrize("record", [GPTME, CLAUDE, CODEX], ids=["gptme", "claude", "codex"])
def test_torn_tail_keeps_the_prefix(tmp_path: Path, record: dict) -> None:
    assert parse_trajectory(_write(tmp_path / "s.jsonl", _row(record), TORN)) == [record]


def test_records_appended_after_a_torn_line_are_kept(tmp_path: Path) -> None:
    path = _write(tmp_path / "s.jsonl", _row(GPTME), TORN + b"\n", _row(GPTME))
    assert parse_trajectory(path) == [GPTME, GPTME]


def test_torn_first_line_does_not_hide_later_records(tmp_path: Path) -> None:
    assert parse_trajectory(_write(tmp_path / "s.jsonl", TORN + b"\n", _row(GPTME))) == [GPTME]


def test_file_without_a_readable_record_still_raises(tmp_path: Path) -> None:
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "s.jsonl", TORN))


@pytest.mark.parametrize("lines", [(_row(PI), TORN), (TORN + b"\n", _row(PI))])
def test_pi_session_stays_strict(tmp_path: Path, lines: tuple[bytes, ...]) -> None:
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "s.jsonl", *lines))


def test_indexed_session_stays_searchable_after_a_torn_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    db = tmp_path / "index.db"
    log = _write(tmp_path / "2026-12-18-torn" / "conversation.jsonl", _row(GPTME))
    assert build_index(db, paths=[log]).failed == 0
    with log.open("ab") as fh:
        fh.write(TORN)
    assert build_index(db, paths=[log]).failed == 0
    assert search_index("searchable", path=db).results
