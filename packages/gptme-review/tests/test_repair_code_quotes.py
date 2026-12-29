"""A review that quotes code without escaping it is still a finished review."""

from __future__ import annotations

import json

import pytest
from gptme_review.core import parse_review, repair_json_text


def _payload(body: str) -> str:
    return (
        '```json\n{\n  "summary": "S",\n  "files": [{"path": "a.py", "description": "d"}],\n'
        '  "findings": [\n    {"path": "a.py", "line": 3, "severity": "P2", "title": "t",\n'
        f'     "body": "{body}",\n     "confidence": 0.9}}\n  ]\n}}\n```'
    )


@pytest.mark.parametrize(
    "body",
    [
        'So `date_of("codex", ...)` raises.',
        'For example `{(PARENT, None), ("agent-a1", ...)}` differs.',
        'Calls `open("a", mode)` and `get("b", 5)`.',
        'Calls `run("a", "b")` here.',
        'Calls `run("a", "b", "c")` here.',
        'Calls `f(["a", "b"])` and `g(["k"])` here.',
        'Runs `search "foo"` twice.',
    ],
)
def test_unescaped_code_quotes_keep_the_review(body: str) -> None:
    parsed = parse_review(_payload(body))
    assert parsed is not None
    findings, _ = parsed
    assert [f["body"] for f in findings] == [body]


@pytest.mark.parametrize(
    "valid",
    [
        {"a": "x", "b": ["y", "z"], "c": [{"d": "e"}, "f", {"g": 1}], "h": "i"},
        {"a": 'f("x", ...)', "b": "tail\\", "c": ["(", ","]},
        {"a": ["x", 1, "y", -2.5, "z", None, "t", True, "f", False]},
        {"a": ["x", "b\nc", 'say "hi", ok'], "b": "x", 'k"\n': "y"},
    ],
)
@pytest.mark.parametrize("indent", [None, 2])
def test_repair_leaves_valid_json_alone(valid: dict, indent: int | None) -> None:
    raw = json.dumps(valid, indent=indent)
    assert repair_json_text(raw) == raw


def test_a_list_with_numbers_survives_the_repair_of_another_fault() -> None:
    raw = '{"findings": [{"body": "use \\s*$", "tags": ["a", 1, "b", null, "c\\nd"]}]}'
    assert json.loads(repair_json_text(raw)) == {
        "findings": [{"body": "use \\s*$", "tags": ["a", 1, "b", None, "c\nd"]}]
    }
