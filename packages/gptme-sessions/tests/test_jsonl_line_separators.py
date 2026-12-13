"""U+2028, U+2029 and U+0085 are legal raw inside JSON strings, not JSONL breaks."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from gptme_sessions.discovery import discover_pi_sessions
from gptme_sessions.dispatch_cause import _pm_items
from gptme_sessions.lesson_events import lesson_events_path, load_lesson_events
from gptme_sessions.spans import (
    extract_spans_from_cc_jsonl,
    extract_spans_from_codex_jsonl,
    extract_spans_from_gptme_jsonl,
)

SEPARATORS = [" ", " ", "\x85"]
TS = "2026-03-05T10:00:00Z"


def _write(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("sep", SEPARATORS)
def test_cc_spans(tmp_path: Path, sep: str) -> None:
    call = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": f"a{sep}b"}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": f"c{sep}d"}
    path = _write(
        tmp_path / "s.jsonl",
        [
            {"type": "assistant", "timestamp": TS, "message": {"content": [call]}},
            {"type": "user", "timestamp": TS, "message": {"content": [result]}},
        ],
    )

    assert [s.tool_name for s in extract_spans_from_cc_jsonl(path)] == ["Bash"]


@pytest.mark.parametrize("sep", SEPARATORS)
def test_gptme_spans(tmp_path: Path, sep: str) -> None:
    call = {"type": "tooluse", "tool": "shell", "call_id": "c1", "args": {"command": f"a{sep}b"}}
    path = _write(
        tmp_path / "conversation.jsonl",
        [
            {
                "role": "assistant",
                "content": f"@shell(c1): {json.dumps(call['args'], ensure_ascii=False)}",
                "timestamp": TS,
            },
            {"role": "system", "content": f"Ran command{sep}ok", "call_id": "c1", "timestamp": TS},
        ],
    )

    assert [s.tool_name for s in extract_spans_from_gptme_jsonl(path)] == ["shell"]


@pytest.mark.parametrize("sep", SEPARATORS)
def test_codex_spans(tmp_path: Path, sep: str) -> None:
    call = {
        "type": "function_call",
        "name": "exec_command",
        "call_id": "c1",
        "arguments": json.dumps({"cmd": f"a{sep}b"}, ensure_ascii=False),
    }
    output = {"type": "function_call_output", "call_id": "c1", "output": f"c{sep}d"}
    path = _write(
        tmp_path / "rollout.jsonl",
        [
            {"type": "response_item", "timestamp": TS, "payload": call},
            {"type": "response_item", "timestamp": TS, "payload": output},
        ],
    )

    assert [s.tool_name for s in extract_spans_from_codex_jsonl(path)] == ["exec_command"]


@pytest.mark.parametrize("sep", SEPARATORS)
def test_pi_discovery(tmp_path: Path, sep: str) -> None:
    path = _write(
        tmp_path / "s.jsonl",
        [
            {"type": "session", "version": 3, "id": "pi", "timestamp": TS, "cwd": "/w"},
            {
                "type": "message",
                "id": "m1",
                "parentId": None,
                "timestamp": TS,
                "message": {"role": "user", "content": f"a{sep}b"},
            },
        ],
    )

    day = date(2026, 3, 5)
    assert discover_pi_sessions(day, day, pi_dir=tmp_path) == [path.resolve()]


@pytest.mark.parametrize("sep", SEPARATORS)
def test_lesson_events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sep: str) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    event = {"lesson": f"a{sep}b"}
    _write(lesson_events_path("sid"), [event])

    assert load_lesson_events("sid") == [event]


@pytest.mark.parametrize("sep", SEPARATORS)
def test_pm_work_items(tmp_path: Path, sep: str, monkeypatch: pytest.MonkeyPatch) -> None:
    item = {"title": f"a{sep}b"}
    path = _write(tmp_path / "work.jsonl", [item])
    read_text = Path.read_text

    def latin1_locale(self: Path, encoding: str | None = None) -> str:
        return read_text(self, encoding=encoding or "latin-1")

    monkeypatch.setattr(Path, "read_text", latin1_locale)

    assert _pm_items(str(path)) == [item]
