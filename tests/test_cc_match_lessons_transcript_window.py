"""The PreToolUse output window tracks the newest tool result (gptme-contrib#3063).

A tool_result whose content is a list (Agent report, image Read, ToolSearch)
or is empty must still replace the window; skipping it left an older, stale
output matching lessons on the next call.
"""

import json

import pytest

from tests.test_cc_match_lessons import HOOK_PATH, load_hook


@pytest.fixture(autouse=True)
def _private_tmpdir(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))


@pytest.fixture
def hook():
    return load_hook(HOOK_PATH)


def _tool_result_rows(*contents):
    return [
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "content": content}],
            },
        }
        for content in contents
    ]


def _write_rows(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(path)


def test_recent_transcript_text_is_not_stale_after_list_tool_result(hook, tmp_path):
    """A list-content result (Agent report, image Read, ToolSearch) is the most
    recent output and must replace the window (gptme-contrib#3063)."""
    path = _write_rows(
        tmp_path / "t.jsonl",
        _tool_result_rows(
            "CONFLICT (content): merge conflict in app.py",
            [{"type": "text", "text": "Subagent report: all tests pass."}],
        ),
    )
    assert hook.extract_recent_transcript_text(path) == (
        "Subagent report: all tests pass."
    )


def test_recent_transcript_text_joins_text_blocks_and_skips_images(hook, tmp_path):
    path = _write_rows(
        tmp_path / "t.jsonl",
        _tool_result_rows(
            [
                {"type": "text", "text": "first block"},
                {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
                {"type": "text", "text": "second block"},
            ]
        ),
    )
    assert hook.extract_recent_transcript_text(path) == "first block\nsecond block"


@pytest.mark.parametrize(
    "latest",
    ["", "   ", [], [{"type": "image", "source": {"type": "base64", "data": "AAAA"}}]],
)
def test_recent_transcript_text_empty_result_replaces_window(hook, tmp_path, latest):
    path = _write_rows(
        tmp_path / "t.jsonl",
        _tool_result_rows("CONFLICT (content): merge conflict in app.py", latest),
    )
    assert "merge conflict" not in hook.extract_recent_transcript_text(path)
