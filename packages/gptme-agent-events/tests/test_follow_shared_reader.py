"""The follower owns append framing and shares JSONL decoding with sessions."""

from __future__ import annotations

import builtins
import json
from pathlib import Path

import pytest
from gptme_agent_events import follow
from gptme_agent_events.extractors import CodexExtractor
from gptme_agent_events.follow import Follower, _File
from gptme_sessions.trajectory import parse_trajectory


def row(call_id: str, *, command: str = "echo hello") -> bytes:
    record = {
        "type": "assistant",
        "timestamp": "2026-12-26T12:00:00Z",
        "sessionId": "session",
        "message": {
            "content": [
                {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": command}}
            ]
        },
    }
    return json.dumps(record, ensure_ascii=False).encode() + b"\n"


def tracked(path: Path) -> _File:
    state = path.stat()
    return _File("claude-code", path, offset=0, inode=state.st_ino, mtime=state.st_mtime)


def test_corrupt_utf8_header_does_not_drop_neighboring_events(tmp_path: Path):
    path = tmp_path / "session.jsonl"
    corrupt = b'{"type":"session_meta","payload":{"cwd":"/caf\xe9"}}\n'
    path.write_bytes(row("first") + corrupt + row("last"))
    events = Follower([])._read(tracked(path))
    assert [event.kind for event in events] == ["tool", "tool"]


def test_multibyte_character_waits_for_the_rest_of_the_line(tmp_path: Path):
    path = tmp_path / "session.jsonl"
    record = json.loads(row("unicode"))
    record["message"]["content"][0].update(name="Write", input={"file_path": "/tmp/café"})
    data = json.dumps(record, ensure_ascii=False).encode() + b"\n"
    split = data.index("é".encode()) + 1
    path.write_bytes(data[:split])
    follower = Follower([])
    state = tracked(path)
    assert follower._read(state) == []
    assert state.buf == data[:split]
    with path.open("ab") as handle:
        handle.write(data[split:])
    events = follower._read(state)
    assert [event.detail.get("path") for event in events] == ["/tmp/café"]
    assert state.buf == b""
    assert state.offset == len(data)
    assert follower._read(state) == []


def test_nonfinite_record_is_skipped_without_losing_later_events(tmp_path: Path):
    path = tmp_path / "session.jsonl"
    nonfinite = row("invalid").rstrip(b"\n")[:-1] + b', "extra": NaN}\n'
    path.write_bytes(nonfinite + row("valid"))
    events = Follower([])._read(tracked(path))
    assert [event.kind for event in events] == ["tool"]


def test_codex_identity_seed_survives_a_corrupt_selected_header(tmp_path: Path):
    path = tmp_path / "rollout.jsonl"
    header = {"type": "session_meta", "payload": {"id": "real-session"}}
    context = {"type": "turn_context", "payload": {"cwd": "/workspace"}}
    path.write_bytes(
        json.dumps(header).encode()
        + b'\n{"type":"turn_context","payload":{"cwd":"/caf\xe9"}}\n'
        + json.dumps(context).encode()
        + b"\n"
    )
    extractor = CodexExtractor("fallback")
    Follower._seed_codex_identity(extractor, path, path.stat().st_size)
    assert extractor.session == "real-session"
    assert extractor.cwd == "/workspace"


def test_append_decoder_receives_only_complete_bytes_without_rereading_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "session.jsonl"
    complete = row("complete")
    path.write_bytes(complete + b'{"partial":')
    calls: list[tuple[Path, bytes | None]] = []
    opened: list[Path] = []
    original_open = builtins.open

    def spy(path: Path, data: bytes | None = None):
        calls.append((path, data))
        assert data is not None
        return parse_trajectory(path, data=data)

    def count_open(file, *args, **kwargs):
        opened.append(Path(file))
        return original_open(file, *args, **kwargs)

    monkeypatch.setattr(follow, "parse_trajectory", spy, raising=False)
    monkeypatch.setattr(builtins, "open", count_open)
    state = tracked(path)
    assert [event.kind for event in Follower([])._read(state)] == ["tool"]
    assert calls == [(path, complete.rstrip(b"\n"))]
    assert opened == [path]
    assert state.buf == b'{"partial":'


def test_identity_seed_delegates_only_selected_header_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "rollout.jsonl"
    header = b'{"type":"session_meta","payload":{"id":"real-session"}}\n'
    context = b'{"type":"turn_context","payload":{"cwd":"/workspace"}}\n'
    path.write_bytes(header + row("ignored") + context)
    calls: list[tuple[Path, bytes | None]] = []

    def spy(path: Path, data: bytes | None = None):
        calls.append((path, data))
        assert data is not None
        return parse_trajectory(path, data=data)

    monkeypatch.setattr(follow, "parse_trajectory", spy, raising=False)
    extractor = CodexExtractor("fallback")
    Follower._seed_codex_identity(extractor, path, path.stat().st_size)
    assert calls == [(path, header), (path, context)]
    assert (extractor.session, extractor.cwd) == ("real-session", "/workspace")
