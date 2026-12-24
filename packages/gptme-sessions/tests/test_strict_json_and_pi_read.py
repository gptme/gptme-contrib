"""The speed-ups in strict JSON decoding and Pi transcript reads change no output."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.discovery import extract_project, extract_session_name, pi_session_name
from gptme_sessions.pi import (
    active_pi_records,
    loads_strict_json,
    parse_finite_json_float,
    reject_nonfinite_json,
    validate_pi_records,
)
from gptme_sessions.transcript import read_transcript

STAMP = "2026-03-05T11:00:00Z"


def _reference_loads(text: str) -> object:
    return json.loads(
        text, parse_constant=reject_nonfinite_json, parse_float=parse_finite_json_float
    )


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1, "b": [1.5, "x", null, true]}',
        "[1e5, -0.0, 12345678901234567890]",
        '"just a string"',
        "NaN",
        "[Infinity]",
        '{"x": -Infinity}',
        "1e999",
        "[1e400]",
        "\ufeff{}",
        '{"a": 1} trailing',
        '{"a": ',
        "",
        "   ",
        "[" * 100000,
    ],
)
def test_loads_strict_json_matches_json_loads(text: str) -> None:
    try:
        expected = _reference_loads(text)
    except Exception as exc:  # noqa: BLE001 - compare whatever the reference raises
        with pytest.raises(type(exc)) as got:
            loads_strict_json(text)
        assert str(got.value) == str(exc)
    else:
        assert loads_strict_json(text) == expected


def _pi_file(tmp_path: Path, name: str, cwd: str, extra: list[dict]) -> Path:
    rows: list[dict] = [{"type": "session", "version": 3, "id": "pi-id", "timestamp": STAMP}]
    rows[0]["cwd"] = cwd
    parent = None
    for entry in extra:
        entry = {"timestamp": STAMP, "parentId": parent, **entry}
        parent = entry["id"]
        rows.append(entry)
    path = tmp_path / name
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _message(entry_id: str, role: str) -> dict:
    return {"type": "message", "id": entry_id, "message": {"role": role, "content": "hi"}}


def _info(entry_id: str, name: object) -> dict:
    return {"type": "session_info", "id": entry_id, "name": name}


def _name_before_this_change(path: Path) -> str | None:
    """The session name read_transcript used to compute: discovery's, then the active-row loop."""
    name = extract_session_name("pi", path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for entry in active_pi_records(rows):
        if entry.get("type") == "session_info" and isinstance(entry.get("name"), str):
            name = entry["name"]
    return name


CASES = {
    "header-only": [],
    "named": [_message("m1", "user"), _info("i1", "first"), _info("i2", "second")],
    "empty-name-last": [_info("i1", "kept"), _message("m1", "user"), _info("i2", "")],
    "non-string-name": [_info("i1", "kept"), _info("i2", 7), _message("m1", "assistant")],
    "unnamed": [_message("m1", "user"), _message("m2", "assistant")],
}


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize("cwd", ["/work/space", ""])
def test_pi_read_transcript_name_and_project_unchanged(tmp_path: Path, case: str, cwd: str) -> None:
    path = _pi_file(tmp_path, f"{case}.jsonl", cwd, CASES[case])
    transcript = read_transcript(path)

    assert transcript.session_name == _name_before_this_change(path)
    assert transcript.project == (cwd or None)
    # discovery's own answer for the same file is unchanged and agrees on the project
    assert extract_project("pi", path) == (cwd or None)


def test_pi_session_name_matches_discovery(tmp_path: Path) -> None:
    for case, extra in CASES.items():
        path = _pi_file(tmp_path, f"{case}.jsonl", "/w", extra)
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert pi_session_name(
            active_pi_records(validate_pi_records(rows))
        ) == extract_session_name("pi", path)
