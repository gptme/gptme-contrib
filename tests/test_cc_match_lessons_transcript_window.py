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


@pytest.mark.parametrize("empty_first", [False, True])
def test_parallel_empty_result_preserves_sibling_output(hook, tmp_path, empty_first):
    conflict = "CONFLICT (content): merge conflict in app.py"
    results = [
        {"type": "tool_result", "content": conflict},
        {"type": "tool_result", "content": [{"type": "image"}]},
    ]
    if empty_first:
        results.reverse()
    rows = _tool_result_rows("stale output")
    rows.append({"type": "user", "message": {"role": "user", "content": results}})
    path = _write_rows(tmp_path / "t.jsonl", rows)
    assert hook.extract_recent_transcript_text(path) == conflict


def test_parallel_results_share_one_message_window(hook, tmp_path):
    rows = _tool_result_rows("oldest output", "previous output")
    rows.append(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "content": "first sibling"},
                    {"type": "tool_result", "content": "second sibling"},
                ],
            },
        }
    )
    path = _write_rows(tmp_path / "t.jsonl", rows)
    assert hook.extract_recent_transcript_text(path) == "first sibling\nsecond sibling"
    assert hook.extract_recent_transcript_text(path, max_messages=2) == (
        "previous output\nfirst sibling\nsecond sibling"
    )


def test_all_empty_parallel_results_clear_previous_message(hook, tmp_path):
    rows = _tool_result_rows("stale output")
    rows.append(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "content": ""},
                    {"type": "tool_result", "content": [{"type": "image"}]},
                ],
            },
        }
    )
    assert (
        hook.extract_recent_transcript_text(_write_rows(tmp_path / "t.jsonl", rows))
        == ""
    )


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


@pytest.mark.parametrize(
    "reminder", ["", "<system-reminder>" + "hidden " * 200 + "</system-reminder>"]
)
def test_long_parallel_result_does_not_hide_later_sibling(hook, tmp_path, reminder):
    conflict = "CONFLICT (content): merge conflict in app.py"
    rows = _tool_result_rows("stale output")
    rows.append(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "content": reminder + "x" * 3000},
                    {"type": "tool_result", "content": conflict},
                ],
            },
        }
    )
    path = _write_rows(tmp_path / "t.jsonl", rows)
    expected = "x" * 800 + "\n" + conflict
    assert hook.extract_recent_transcript_text(path) == expected
    assert (
        hook.extract_recent_transcript_text(path, max_total_chars=820)
        == "x" * (820 - len(conflict) - 1) + "\n" + conflict
    )


@pytest.mark.parametrize("earlier_count", [2, 5])
@pytest.mark.parametrize("max_total_chars", [30, 820, 1500])
def test_total_cap_prioritizes_latest_parallel_result(
    hook, tmp_path, earlier_count, max_total_chars
):
    conflict = "CONFLICT (content): merge conflict in app.py"
    contents = ["a" * 3000] * earlier_count + [conflict]
    rows = [
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "content": content} for content in contents
                ],
            },
        }
    ]
    path = _write_rows(tmp_path / "t.jsonl", rows)
    text = hook.extract_recent_transcript_text(path, max_total_chars=max_total_chars)
    assert len(text) <= max_total_chars
    assert text.endswith(conflict[:max_total_chars])
    assert "stale" not in text


def test_total_cap_prioritizes_latest_message_prefix(hook, tmp_path):
    path = _write_rows(
        tmp_path / "t.jsonl", _tool_result_rows("old " * 1000, "CONFLICT " + "x" * 3000)
    )
    assert (
        hook.extract_recent_transcript_text(path, max_messages=2, max_total_chars=20)
        == "CONFLICT " + "x" * 11
    )
