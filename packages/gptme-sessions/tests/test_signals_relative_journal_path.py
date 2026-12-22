"""Journal writes route to journal_paths however the harness spells the path.

gptme/gptme-contrib#3565: a relative ``journal/...`` path was counted as a code
write in the gptme, Claude Code, Copilot and Grok extractors, while the absolute
spelling of the same file was routed to ``journal_paths``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from gptme_sessions.signals import (
    extract_signals,
    extract_signals_cc,
    extract_signals_copilot,
    extract_signals_grok,
)


def _gptme(path: str) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": f'@save(c0): {{"path": "{path}"}}',
            "timestamp": "2026-03-01T10:00:00+00:00",
        }
    ]


def _cc(path: str) -> list[dict]:
    return [
        {
            "type": "assistant",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [{"type": "tool_use", "name": "Write", "input": {"file_path": path}}],
            },
        }
    ]


def _copilot(path: str) -> list[dict]:
    return [
        {
            "type": "assistant.message",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "data": {
                "toolRequests": [
                    {"name": "write", "toolCallId": "tc1", "arguments": {"path": path}}
                ]
            },
        }
    ]


def _grok(path: str) -> list[dict]:
    return [
        {"type": "available_commands", "commands": ["write"]},
        {
            "type": "tool_call",
            "toolName": "write",
            "toolCallId": "tc1",
            "rawInput": {"path": path, "content": "# Session"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "tc1",
            "status": "completed",
            "rawOutput": {"exit_code": 0, "output_for_prompt": "Written."},
        },
    ]


HARNESSES: list[tuple[str, Callable[[str], list[dict]], Callable[[list[dict]], dict]]] = [
    ("gptme", _gptme, extract_signals),
    ("claude-code", _cc, extract_signals_cc),
    ("copilot", _copilot, extract_signals_copilot),
    ("grok", _grok, extract_signals_grok),
]


@pytest.mark.parametrize("path", ["journal/2026-03-01/a.md", "/w/journal/2026-03-01/a.md"])
@pytest.mark.parametrize("name,build,extract", HARNESSES, ids=[h[0] for h in HARNESSES])
def test_journal_write_routes_to_journal_paths(name, build, extract, path):
    sigs = extract(build(path))
    assert path not in sigs["file_writes"]
    assert sigs["journal_paths"] == [path]


def test_extract_signals_cc_bash_heredoc_relative_journal_resolved_against_session_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A relative heredoc journal path resolves against the session's cwd.

    The analyzer runs post-session from an unrelated directory, so a relative
    ``journal/...`` path must not be resolved against the analyzer process cwd.
    """
    journal_file = tmp_path / "journal" / "2026-03-18" / "session.md"
    journal_file.parent.mkdir(parents=True)
    journal_file.write_text("entry")
    # Analyzer cwd is elsewhere: nothing here should be used for resolution.
    analyzer_cwd = tmp_path / "analyzer"
    analyzer_cwd.mkdir()
    monkeypatch.chdir(analyzer_cwd)

    msgs = [
        {
            "type": "user",
            "timestamp": "2026-03-18T09:59:00.000Z",
            "cwd": str(tmp_path),
            "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        },
        {
            "type": "assistant",
            "timestamp": "2026-03-18T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {
                            "command": "cat >> journal/2026-03-18/session.md << 'EOF'\n## Entry\nEOF"
                        },
                    }
                ],
            },
        },
    ]
    sigs = extract_signals_cc(msgs)
    assert sigs["journal_paths"] == [str(journal_file)]
    assert sigs["file_writes"] == []
