"""Tool output that is not plain text must not break or flood the transcript."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gptme_sessions.transcript import read_transcript

SID = "11111111-2222-4333-8444-555555555555"
TS = "2026-12-29T10:00:00.000Z"


def cc_log(home: Path, command: str, result: object) -> Path:
    log = home / ".claude/projects/-work-app" / f"{SID}.jsonl"
    log.parent.mkdir(parents=True)
    use = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}
    done = {"type": "tool_result", "tool_use_id": "t1", "content": result}
    rows = [
        ("user", "please run it " + "x" * 6000),  # discovery skips tiny logs
        ("assistant", [use]),
        ("user", [done]),
    ]
    with log.open("w") as f:
        for i, (role, content) in enumerate(rows):
            message = {"role": role, "content": content, "id": f"m{i}", "model": "claude-opus-5-5"}
            row = {"type": role, "uuid": str(i), "sessionId": SID, "cwd": "/work/app"}
            f.write(json.dumps({**row, "timestamp": TS, "message": message}) + "\n")
    return log


def result_text(log: Path) -> str:
    return next(m.content for m in read_transcript(log).messages if m.role == "tool_result")


@pytest.mark.parametrize("command", ["transcript", "json", "replay", "search"])
def test_half_an_emoji_does_not_crash(tmp_path: Path, command: str) -> None:
    log = cc_log(tmp_path, "echo \udc4d", "zebra cut \ud83d")
    args = {
        "transcript": ["transcript", str(log)],
        "json": ["transcript", str(log), "--json"],
        "replay": ["replay", str(log), "--tool-input"],
        "search": ["search", "zebra", "--scan"],
    }[command]
    # Nothing else from the environment: it could point --scan at real logs.
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "SYSTEMROOT") if k in os.environ}
    out = subprocess.run(
        [sys.executable, "-m", "gptme_sessions", *args],
        env={**env, "HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        encoding="utf-8",
    )
    assert out.returncode == 0, out.stderr[-400:]
    assert "zebra cut ?" in out.stdout


def test_half_an_emoji_in_the_title_is_replaced(tmp_path: Path) -> None:
    log = cc_log(tmp_path, "x", "out")
    with log.open("a") as f:
        f.write(json.dumps({"type": "ai-title", "aiTitle": "Ship \ud83d", "sessionId": SID}) + "\n")
    assert read_transcript(log).title == "Ship ?"


def test_whole_emoji_and_other_text_stay(tmp_path: Path) -> None:
    assert result_text(cc_log(tmp_path, "x", "café 👍 \x1b[1m")) == "café 👍 \x1b[1m"


@pytest.mark.parametrize(
    "block, shown",
    [
        (
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": "iVBOR"},
            },
            "[image: image/png]",
        ),
        (
            {"type": "image", "source": {"type": "url", "url": "https://x/a.png"}},
            "[image: https://x/a.png]",
        ),
        (
            {"type": "image", "source": {"type": "url", "url": "data:image/png;base64,iVBOR"}},
            "[image: image/png]",
        ),
        (
            {"type": "document", "source": {"type": "file", "file_id": "file_01"}},
            "[document: file_01]",
        ),
        (
            {"type": "document", "source": {"media_type": "application/pdf", "data": "JVBER"}},
            "[document: application/pdf]",
        ),
        (
            {
                "type": "document",
                "source": {"type": "text", "media_type": "text/plain", "data": "words"},
            },
            "words",
        ),
        (
            {
                "type": "document",
                "source": {"type": "content", "content": [{"type": "text", "text": "words"}]},
            },
            "words",
        ),
        ({"type": "document", "source": {"type": "content", "content": "words"}}, "words"),
    ],
)
def test_only_binary_data_is_replaced_by_its_name(tmp_path: Path, block: dict, shown: str) -> None:
    log = cc_log(tmp_path, "x", [{"type": "text", "text": "seen"}, block])
    assert result_text(log) == f"seen {shown}"


def test_other_blocks_stay_as_they_are(tmp_path: Path) -> None:
    block = {"type": "tool_reference", "tool_name": "WebFetch"}
    assert result_text(cc_log(tmp_path, "x", [block])) == str(block)
