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


def test_record_appended_to_the_same_torn_line_is_kept(tmp_path: Path) -> None:
    # A killed writer leaves a torn fragment with no trailing newline; the next
    # process appends its record to that same physical line. Decoding the line
    # fails, but the appended record is intact and must not be discarded.
    path = _write(tmp_path / "s.jsonl", _row(GPTME), TORN + _row(GPTME))
    assert parse_trajectory(path) == [GPTME, GPTME]


def test_record_appended_to_a_torn_first_line_is_kept(tmp_path: Path) -> None:
    path = _write(tmp_path / "s.jsonl", TORN + _row(GPTME), _row(GPTME))
    assert parse_trajectory(path) == [GPTME, GPTME]


def test_salvage_ignores_braces_inside_the_appended_record(tmp_path: Path) -> None:
    # The appended record's own nested objects and braces in string values must
    # not be mistaken for earlier record starts: scanning forward from the
    # first ``{`` after the torn bytes finds the real start first.
    record = {"role": "user", "content": "a { brace }", "meta": {"nested": {"x": 1}}}
    path = _write(tmp_path / "s.jsonl", TORN + _row(record))
    assert parse_trajectory(path) == [record]


def test_salvage_handles_many_braces_in_the_appended_record(tmp_path: Path) -> None:
    # Braces inside the appended record are not candidate starts to burn
    # through: the old backwards scan gave up after 64 candidates, so a record
    # with 64+ braces was dropped along with the torn bytes.
    record = {"role": "user", "content": "{" * 64}
    path = _write(tmp_path / "s.jsonl", TORN + _row(record))
    assert parse_trajectory(path) == [record]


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


def test_torn_line_without_a_recoverable_record_still_raises(tmp_path: Path) -> None:
    # Salvage must not turn a non-UTF-8 file into an empty success.
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "s.jsonl", b"\xff\xfe caf\xc3"))


def test_header_torn_before_an_appended_record_stays_strict(tmp_path: Path) -> None:
    # The header is torn mid-write and the next writer appends a record onto the
    # same line. The record is salvageable, but the torn prefix still identifies
    # a lost header, so the file must not be reclassified as another harness.
    codex_torn = b'{"type":"session_meta","payload":{"id":"s","cwd":"/caf\xc3'
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "codex.jsonl", codex_torn + _row(CLAUDE)))

    pi_torn = b'{"type":"session","version":3,"id":"s","cwd":"/caf\xc3'
    pi_entry = {
        "type": "message",
        "id": "e1",
        "message": {"role": "user", "content": "hi"},
    }
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "pi.jsonl", pi_torn + _row(pi_entry)))


def test_torn_line_with_braces_but_no_complete_record_still_raises(
    tmp_path: Path,
) -> None:
    # Exercise the salvage scan itself, not the trivial no-brace case: the
    # suffix has trailing data, so no candidate parses and the line is skipped.
    with pytest.raises(UnicodeDecodeError):
        parse_trajectory(_write(tmp_path / "s.jsonl", TORN + b'{"x":1}}'))


def test_nested_object_in_a_torn_fragment_is_not_salvaged(tmp_path: Path) -> None:
    # A record cut before its final ``}`` with an invalid byte can leave a
    # nested object that parses on its own. It is inside the fragment, not a
    # record appended after it, so emitting it would fabricate a record.
    torn = b'{"role":"assistant","content":"caf\xc3","meta":{"x":1}'
    path = _write(tmp_path / "s.jsonl", _row(GPTME), torn + b"\n")
    assert parse_trajectory(path) == [GPTME]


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


def test_pi_header_after_other_records_rejects_malformed_json(tmp_path: Path) -> None:
    # The strictness flag must not depend on the header being the first record:
    # a corrupt JSON line after a later header must fail loudly, not be skipped.
    path = _write(tmp_path / "s.jsonl", _row(GPTME), _row(PI), b"garbage\n")
    with pytest.raises(PiSessionFormatError):
        parse_trajectory(path)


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


def test_recovered_torn_line_is_reported_separately(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # A record recovered from a torn line is not a skipped line. Reporting it
    # as skipped would misstate the loss and hide the salvage.
    record = {"role": "user", "content": "a { brace }"}
    path = _write(tmp_path / "s.jsonl", _row(GPTME), TORN + _row(record))
    with caplog.at_level(logging.WARNING, logger="gptme_sessions.trajectory"):
        assert parse_trajectory(path) == [GPTME, record]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "recovered 1 record(s) from torn lines" in message
    assert "skipped" not in message


@pytest.mark.parametrize(
    "lines",
    [
        (_row(PI), TORN),
        (TORN + b"\n", _row(PI)),
        (_row(PI), TORN + b"\n", _row(GPTME)),
        # A Pi header behind a readable non-header record must not slip past
        # the strictness guard.
        (_row(GPTME), _row(PI), TORN + b"\n", _row(GPTME)),
    ],
    ids=["torn-tail", "torn-first-line", "mid-file", "header-not-first"],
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
    # second, independent undecodable line.
    with log.open("ab") as fh:
        fh.write(b"\n" + TORN + b"\n")
    assert build_index(db, paths=[log]).failed == 0
    assert search_index("searchable", path=db).results
