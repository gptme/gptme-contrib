"""A torn UTF-8 line must not discard the complete records before it."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from gptme_sessions.pi import PiSessionFormatError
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


def test_record_sharing_a_torn_line_is_dropped_not_fabricated(tmp_path: Path) -> None:
    # A record appended onto a torn fragment shares its physical line. It is
    # lost with the fragment: no byte-level check can tell it from a nested
    # object inside the fragment, and a fabricated record is worse than a
    # missing one. The records on intact lines survive.
    path = _write(tmp_path / "s.jsonl", _row(GPTME), TORN + _row(GPTME), _row(CLAUDE))
    assert parse_trajectory(path) == [GPTME, CLAUDE]


def test_nested_object_in_a_torn_fragment_is_not_emitted(tmp_path: Path) -> None:
    torn = b'{"role":"assistant","content":"caf\xc3","meta":{"x":1}'
    path = _write(tmp_path / "s.jsonl", _row(GPTME), torn + b"\n")
    assert parse_trajectory(path) == [GPTME]


def test_undecodable_format_header_stays_strict(tmp_path: Path) -> None:
    # A header torn mid-multibyte is itself undecodable. Dropping it would let
    # the file fall through to another harness's parser (a lost Pi header reads
    # as gptme, a lost Codex session_meta reads as Claude Code), so the header
    # is recognized leniently and the file stays strict.
    pi_header = (
        b'{"type":"session","version":3,"id":"s","cwd":"/caf\xe9",'
        b'"timestamp":"2026-12-18T00:00:00Z"}'
    )
    pi_entry = {"type": "message", "id": "e1", "message": {"role": "user", "content": "hi"}}
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "pi.jsonl", pi_header + b"\n", _row(pi_entry)))

    codex_header = (
        b'{"type":"session_meta","payload":{"id":"s","cwd":"/caf\xe9",'
        b'"originator":"codex_exec"}}'
    )
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "codex.jsonl", codex_header + b"\n", _row(CLAUDE)))


def test_header_torn_before_an_appended_record_stays_strict(tmp_path: Path) -> None:
    # The header is torn mid-write and the next writer appends a record onto the
    # same line. The line is dropped, but the torn prefix still identifies a
    # lost header, so the file must not be reclassified as another harness.
    # A readable record precedes the torn line so the raise can only come from
    # header recognition, not from an empty result. Codex rollout lines put
    # "timestamp" before "type".
    codex_torn = b'{"timestamp":"t","type":"session_meta","payload":{"id":"s","cwd":"/caf\xc3'
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "codex.jsonl", _row(GPTME), codex_torn + _row(CLAUDE)))

    pi_torn = b'{"type":"session","version":3,"id":"s","cwd":"/caf\xc3'
    pi_entry = {"type": "message", "id": "e1", "message": {"role": "user", "content": "hi"}}
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "pi.jsonl", _row(GPTME), pi_torn + _row(pi_entry)))


def test_file_without_a_readable_record_still_raises(tmp_path: Path) -> None:
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "s.jsonl", TORN))


def test_raising_reports_the_last_undecodable_line(tmp_path: Path) -> None:
    # A file that is entirely non-UTF-8 raises; the error must point at the
    # last bad line (the torn tail), not an arbitrary earlier offset.
    path = _write(tmp_path / "s.jsonl", b'{"role":"user","content":"\xff' + b"\n", b"\xfe")
    with pytest.raises(UnicodeDecodeError) as excinfo:
        parse_trajectory(path)
    assert excinfo.value.object == b"\xfe"


def test_pi_header_after_other_records_does_not_turn_on_pi_strictness(tmp_path: Path) -> None:
    # _detect_format classifies Pi on the first record only. A header further
    # down belongs to a gptme file, which skips malformed lines as before.
    path = _write(tmp_path / "s.jsonl", _row(GPTME), _row(PI), b"garbage\n", _row(GPTME))
    assert parse_trajectory(path) == [GPTME, PI, GPTME]


def test_header_error_is_raised_instead_of_a_later_tail_error(tmp_path: Path) -> None:
    # The undecodable header is why the file is rejected; the error must point
    # at it, not at the torn tail further down.
    pi_header = (
        b'{"type":"session","version":3,"id":"s","cwd":"/caf\xe9",'
        b'"timestamp":"2026-12-18T00:00:00Z"}'
    )
    path = _write(tmp_path / "s.jsonl", pi_header + b"\n", _row(GPTME), TORN)
    with pytest.raises(UnicodeDecodeError) as excinfo:
        parse_trajectory(path)
    assert excinfo.value.object == pi_header + b"\n"


def test_pi_header_after_a_malformed_line_stays_strict(tmp_path: Path) -> None:
    # The malformed line is skipped while the format is unknown; once a Pi
    # header appears, the file is Pi and the skip must surface rather than
    # returning partial records.
    path = _write(tmp_path / "s.jsonl", b"garbage\n", _row(PI))
    with pytest.raises(PiSessionFormatError):
        parse_trajectory(path)


def test_skipped_mid_file_line_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # Skipping is a trade-off: a file that is not UTF-8 at all loses real
    # records this way, so the skip must be visible, never silent.
    path = _write(tmp_path / "s.jsonl", _row(GPTME), TORN + b"\n", _row(GPTME))
    with caplog.at_level(logging.WARNING, logger="gptme_sessions.trajectory"):
        assert parse_trajectory(path) == [GPTME, GPTME]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "skipped 1 undecodable line(s)" in warnings[0].getMessage()
    assert "line 2" in warnings[0].getMessage()


@pytest.mark.parametrize(
    "lines",
    [
        (_row(PI), TORN),
        (TORN + b"\n", _row(PI)),
        (_row(PI), TORN + b"\n", _row(GPTME)),
    ],
    ids=["torn-tail", "torn-first-line", "mid-file"],
)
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
    # A second torn append must not stop the index from re-reading the file.
    # The first TORN had no trailing newline, so terminate it before adding a
    # second, independent undecodable line, then a record with a new term. That
    # term exists nowhere before this append, so finding it proves the index
    # re-parsed the file past both torn lines.
    later = {**GPTME, "content": "afterwards zebrafish"}
    with log.open("ab") as fh:
        fh.write(b"\n" + TORN + b"\n" + _row(later))
    assert build_index(db, paths=[log]).failed == 0
    assert search_index("zebrafish", path=db).results
