"""Regression tests for --version and fail-fast aw-server connection errors."""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest

from aw_watcher_agent import __version__
from aw_watcher_agent.cli import main
from aw_watcher_agent.client import AWClient, AWConnectionError


def _write_cc_transcript(path: Path, session_id: str) -> None:
    rows = [
        {
            "type": "user",
            "sessionId": session_id,
            "timestamp": "2026-12-19T10:00:00Z",
            "message": {"role": "user", "content": "hi"},
        },
        {
            "type": "assistant",
            "sessionId": session_id,
            "timestamp": "2026-12-19T10:01:00Z",
            "message": {"role": "assistant", "model": "claude-opus-4-7", "content": "hello"},
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _write_codex_rollout(path: Path) -> None:
    rows = [
        {
            "timestamp": "2026-12-19T10:00:00Z",
            "type": "session_meta",
            "payload": {"id": "sess-1", "cwd": "/tmp"},
        },
        {
            "timestamp": "2026-12-19T10:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call-1",
                "arguments": '{"cmd": "echo hi"}',
            },
        },
        {
            "timestamp": "2026-12-19T10:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "hi",
            },
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert f"aw-watcher-agent {__version__}" in captured.out


def test_client_wraps_url_error_as_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: object, **_kwargs: object) -> object:
        raise urllib.error.URLError(OSError(101, "Network is unreachable"))

    monkeypatch.setattr("urllib.request.urlopen", boom)
    client = AWClient("http://127.0.0.1:5600")
    with pytest.raises(AWConnectionError, match="is aw-server running"):
        client.info()


def test_tail_claude_code_stops_on_first_connection_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    files = []
    for i in range(5):
        p = tmp_path / f"sess-{i}.jsonl"
        _write_cc_transcript(p, f"sess-{i}")
        files.append(p)

    calls = 0

    def boom(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        raise urllib.error.URLError(OSError(101, "Network is unreachable"))

    monkeypatch.setattr("urllib.request.urlopen", boom)
    monkeypatch.setattr("aw_watcher_agent.cc_tailer.transcripts", lambda: files)

    rc = main(["tail-claude-code", "--server", "http://127.0.0.1:5600"])
    assert rc == 0
    assert calls == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = [line for line in captured.err.splitlines() if line.strip()]
    assert len(err_lines) == 1
    assert "cannot reach aw-server at http://127.0.0.1:5600" in err_lines[0]
    assert "is aw-server running?" in err_lines[0]


def test_tail_claude_code_strict_exits_nonzero_on_connection_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    files = [tmp_path / "sess-0.jsonl", tmp_path / "sess-1.jsonl"]
    for i, p in enumerate(files):
        _write_cc_transcript(p, f"sess-{i}")

    calls = 0

    def boom(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        raise urllib.error.URLError(OSError(111, "Connection refused"))

    monkeypatch.setattr("urllib.request.urlopen", boom)
    monkeypatch.setattr("aw_watcher_agent.cc_tailer.transcripts", lambda: files)

    rc = main(["--strict", "tail-claude-code", "--server", "http://127.0.0.1:5600"])
    assert rc == 1
    assert calls == 1
    captured = capsys.readouterr()
    assert "is aw-server running?" in captured.err


def test_tail_claude_code_continues_after_per_file_oserror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f1 = tmp_path / "bad.jsonl"
    f2 = tmp_path / "good.jsonl"
    _write_cc_transcript(f1, "bad")
    _write_cc_transcript(f2, "good")

    seen: list[Path] = []

    def fake_emit(client: object, host: str, path: Path, **_kwargs: object) -> int:
        seen.append(path)
        if path == f1:
            raise PermissionError("unreadable")
        return 1

    monkeypatch.setattr("aw_watcher_agent.cc_tailer.transcripts", lambda: [f1, f2])
    monkeypatch.setattr("aw_watcher_agent.cc_tailer.emit_file", fake_emit)

    rc = main(["tail-claude-code"])
    assert rc == 0
    assert seen == [f1, f2]


def test_tail_codex_actionable_connection_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rollout = tmp_path / "rollout.jsonl"
    _write_codex_rollout(rollout)

    def boom(*_args: object, **_kwargs: object) -> object:
        raise urllib.error.URLError(OSError(101, "Network is unreachable"))

    monkeypatch.setattr("urllib.request.urlopen", boom)
    rc = main(["tail-codex", "--file", str(rollout), "--server", "http://127.0.0.1:5600"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "cannot reach aw-server at http://127.0.0.1:5600" in captured.err
    assert "is aw-server running?" in captured.err
