"""The speed-ups in strict JSON decoding and Pi transcript reads change no output."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.discovery import extract_project
from gptme_sessions.pi import loads_strict_json, parse_finite_json_float, reject_nonfinite_json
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


CASES = {
    "header-only": [],
    "named": [_message("m1", "user"), _info("i1", "first"), _info("i2", "second")],
    "empty-name-last": [_info("i1", "kept"), _message("m1", "user"), _info("i2", "")],
    "non-string-name": [_info("i1", "kept"), _info("i2", 7), _message("m1", "assistant")],
    "unnamed": [_message("m1", "user"), _message("m2", "assistant")],
}


# Literals, not derived from the code under test: these are the names master returned.
EXPECTED_NAMES = {
    "header-only": "pi-id",
    "named": "second",
    "empty-name-last": "",
    "non-string-name": "kept",
    "unnamed": "pi-id",
}


@pytest.mark.parametrize("case", sorted(CASES))
@pytest.mark.parametrize("cwd", ["/work/space", ""])
def test_pi_read_transcript_name_and_project_unchanged(tmp_path: Path, case: str, cwd: str) -> None:
    path = _pi_file(tmp_path, f"{case}.jsonl", cwd, CASES[case])
    transcript = read_transcript(path)

    assert transcript.session_name == EXPECTED_NAMES[case]
    assert transcript.project == (cwd or None)
    # discovery's own answer for the same file agrees on the project
    assert extract_project("pi", path) == (cwd or None)
