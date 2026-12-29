"""Tests for the normalized session transcript module."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from gptme_sessions.transcript import (
    parse_gptme_toolcalls,
    NormalizedMessage,
    TRANSCRIPT_SCHEMA_VERSION,
    _normalize_cc,
    _normalize_codex,
    _normalize_copilot,
    _normalize_gptme,
    _normalize_grok,
    read_transcript,
)


# ---------------------------------------------------------------------------
# Fixtures: minimal JSONL files per harness
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    """Write a list of dicts as JSONL to path."""
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def gptme_jsonl(tmp_path: Path) -> Path:
    records = [
        {
            "role": "user",
            "content": "Hello, please write a test",
            "timestamp": "2026-03-01T10:00:00+00:00",
        },
        {
            "role": "assistant",
            "content": '@save(c1): {"path": "test.py", "content": "# test"}',
            "timestamp": "2026-03-01T10:01:00+00:00",
        },
        {
            "role": "system",
            "content": "File saved to test.py",
            "timestamp": "2026-03-01T10:01:05+00:00",
        },
    ]
    return _write_jsonl(tmp_path / "conversation.jsonl", records)


@pytest.fixture
def cc_jsonl(tmp_path: Path) -> Path:
    records = [
        {
            "type": "assistant",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "message": {
                "role": "assistant",
                "model": "claude-opus-4-6",
                "content": [
                    {"type": "text", "text": "I'll write a test file for you."},
                    {
                        "type": "tool_use",
                        "id": "tool_001",
                        "name": "Write",
                        "input": {"file_path": "test.py", "content": "# test"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-03-01T10:00:05.000Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool_001",
                        "content": "File written successfully",
                        "is_error": False,
                    }
                ],
            },
        },
    ]
    return _write_jsonl(tmp_path / "abc12345-0000-0000-0000-000000000001.jsonl", records)


@pytest.fixture
def codex_jsonl(tmp_path: Path) -> Path:
    records = [
        {
            "type": "session_meta",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "payload": {"originator": "codex_exec", "model": "gpt-5.3-codex"},
        },
        {
            "type": "response_item",
            "timestamp": "2026-03-01T10:00:01.000Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "Writing test file..."}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-03-01T10:00:02.000Z",
            "payload": {
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call_001",
                "arguments": json.dumps({"cmd": "cat > test.py << 'EOF'\n# test\nEOF"}),
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-03-01T10:00:05.000Z",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_001",
                "output": "Process exited with code 0",
            },
        },
    ]
    return _write_jsonl(tmp_path / "rollout.jsonl", records)


@pytest.fixture
def copilot_jsonl(tmp_path: Path) -> Path:
    records = [
        {
            "type": "session.start",
            "timestamp": "2026-03-01T10:00:00.000Z",
            "data": {"producer": "copilot-agent", "selectedModel": "gpt-5.4"},
        },
        {
            "type": "user.message",
            "timestamp": "2026-03-01T10:00:00.500Z",
            "data": {"content": "Write a test.", "transformedContent": "<now/> Write a test."},
        },
        {
            "type": "assistant.message",
            "timestamp": "2026-03-01T10:00:01.000Z",
            "data": {
                "content": "Writing a test file.",
                "toolRequests": [
                    {
                        "name": "write",
                        "toolCallId": "tc_001",
                        "arguments": {"path": "test.py", "content": "# test"},
                    }
                ],
            },
        },
        {
            "type": "tool.execution_complete",
            "timestamp": "2026-03-01T10:00:03.000Z",
            "data": {
                "toolCallId": "tc_001",
                "success": True,
                "result": {"content": "File written"},
            },
        },
    ]
    return _write_jsonl(tmp_path / "events.jsonl", records)


@pytest.fixture
def grok_jsonl(tmp_path: Path) -> Path:
    records = [
        {"type": "available_commands", "commands": ["run_terminal_command", "write"]},
        {"type": "thought", "content": "I will write a test file."},
        {
            "type": "tool_call",
            "toolName": "write",
            "toolCallId": "tc1",
            "rawInput": {"path": "test.py", "content": "# test"},
        },
        {
            "type": "tool_call_update",
            "toolCallId": "tc1",
            "status": "completed",
            "rawOutput": {"exit_code": 0, "output_for_prompt": "File written."},
        },
        {"type": "text", "content": "Done."},
        {
            "type": "end",
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "modelUsage": {"grok-4.5-build": {"input_tokens": 100, "output_tokens": 50}},
        },
    ]
    return _write_jsonl(tmp_path / "session.jsonl", records)


# ---------------------------------------------------------------------------
# Unit tests for normalizers
# ---------------------------------------------------------------------------


class TestNormalizeGptme:
    def test_basic_roles(self, gptme_jsonl: Path):
        records = [
            json.loads(line)
            for line in gptme_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_gptme(records)
        assert len(norm) == 3
        assert norm[0].role == "user"
        assert norm[1].role == "assistant"
        # system message that follows a tool call becomes tool_result
        assert norm[2].role == "tool_result"

    def test_content_preserved(self, gptme_jsonl: Path):
        records = [
            json.loads(line)
            for line in gptme_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_gptme(records)
        assert "Hello" in norm[0].content
        # native tool call: the path is in tool_input, not content
        assert norm[1].tool_name == "save"
        assert norm[1].tool_input is not None
        assert norm[1].tool_input.get("path") == "test.py"

    def test_timestamp_preserved(self, gptme_jsonl: Path):
        records = [
            json.loads(line)
            for line in gptme_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_gptme(records)
        assert norm[0].timestamp is not None
        assert "2026-03-01" in norm[0].timestamp

    def test_native_format(self):
        """@tool(id): {json} format emits tool_name/tool_input/tool_call_id."""
        records = [
            {
                "role": "assistant",
                "content": '@shell(abc123): {"command": "ls -la"}',
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
            {
                "role": "system",
                "content": "total 0",
                "call_id": "abc123",
                "timestamp": "2026-03-01T10:00:01+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "shell"
        assert tool_msgs[0].tool_input == {"command": "ls -la"}
        assert tool_msgs[0].tool_call_id == "abc123"
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1
        assert results[0].tool_call_id == "abc123"

    def test_native_format_mcp_tool_name(self):
        """MCP tool names (``server/tool name``) parse like any other native call."""
        records = [
            {
                "role": "assistant",
                "content": '@github/search issues(call_abc): {"query": "bug"}',
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "github/search issues"
        assert tool_msgs[0].tool_call_id == "call_abc"
        assert tool_msgs[0].tool_input == {"query": "bug"}

    def test_native_syntax_inside_plain_fence_is_not_a_call(self):
        """Native @tool syntax quoted in a non-tool fence is example text.

        gptme's own parser skips tool-call syntax inside fenced blocks; a
        ```txt example must not be exported as an invocation with a call ID.
        """
        records = [
            {
                "role": "assistant",
                "content": (
                    "For example:\n```txt\n"
                    '@shell(abc123): {"command": "ls -la"}\n'
                    "```\nThat is the syntax."
                ),
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        assert [m for m in norm if m.tool_name] == []
        assert any("For example:" in m.content for m in norm)
        assert any("That is the syntax." in m.content for m in norm)

    def test_markdown_format(self):
        """Fenced code blocks with known lang tags emit tool_name/tool_input."""
        records = [
            {
                "role": "assistant",
                "content": "Here's the output:\n```shell\nls -la\n```",
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
            {
                "role": "system",
                "content": "total 0",
                "timestamp": "2026-03-01T10:00:01+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "shell"
        assert "ls -la" in (tool_msgs[0].tool_input or {}).get("content", "")
        assert tool_msgs[0].tool_call_id is None
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1

    @pytest.mark.parametrize(
        ("block", "tool", "body"),
        [
            ("```complete\n```", "complete", ""),
            ("```gh\npr view 1\n```", "gh", "pr view 1"),
            ("```vent\nstuck\n```", "vent", "stuck"),
        ],
    )
    def test_markdown_other_tools(self, block: str, tool: str, body: str):
        """Tools beyond shell and file edits count too, with or without a body."""
        records = [
            {
                "role": "assistant",
                "content": f"Before.\n{block}\nAfter.",
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        assert [(m.tool_name, m.tool_input) for m in norm if m.tool_name] == [
            (tool, {"content": body})
        ]
        assert [m.content for m in norm if not m.tool_name] == ["Before.", "After."]

    def test_session_end_record_after_complete_is_not_a_tool_result(self):
        records = [
            {"role": "assistant", "content": "```complete\n```"},
            {"role": "system", "content": "Task complete. Autonomous session finished."},
            {"role": "system", "content": "<!-- gptme:session-end {} -->", "ui_only": True},
        ]
        assert [m.role for m in _normalize_gptme(records)] == [
            "assistant",
            "tool_result",
            "system",
        ]

    def test_read_file_holding_the_session_end_comment_stays_a_result(self):
        records = [
            {"role": "assistant", "content": '@read(c1): {"path": "end.txt"}'},
            {"role": "system", "content": "<!-- gptme:session-end {} -->", "call_id": "c1"},
        ]
        assert [m.role for m in _normalize_gptme(records)][-1] == "tool_result"

    def test_empty_fence_does_not_swallow_the_next_call(self):
        """An empty block ends at its own closing fence."""
        records = [
            {
                "role": "assistant",
                "content": "```txt\n```\n```shell\nls\n```",
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        assert [m.tool_name for m in norm if m.tool_name] == ["shell"]

    def test_file_that_starts_with_a_bare_fence_keeps_its_content(self):
        records = [
            {"role": "assistant", "content": "```save README.md\n```\nfoo\n```\n```"},
        ]
        (call,) = [m for m in _normalize_gptme(records) if m.tool_name]
        assert call.tool_input == {"path": "README.md", "content": "```\nfoo\n```"}

    def test_saving_an_empty_file_does_not_swallow_the_next_call(self):
        content = "```save pkg/__init__.py\n```\nDone\n```shell\nls\n```"
        records = [{"role": "assistant", "content": content}]
        calls = [(m.tool_name, m.tool_input) for m in _normalize_gptme(records) if m.tool_name]
        assert calls == [
            ("save", {"path": "pkg/__init__.py", "content": ""}),
            ("shell", {"content": "ls"}),
        ]

    @pytest.mark.parametrize("tag", ["bash", "Bash", "BASH"])
    def test_exec_fence_tag_case_does_not_change_where_the_block_ends(self, tag):
        content = f"```{tag}\nls\n```\nLooks fine\n```\nDone."
        records = [{"role": "assistant", "content": content, "timestamp": "2024-10-01"}]
        calls = [(m.tool_name, m.tool_input) for m in _normalize_gptme(records) if m.tool_name]
        assert calls == [("shell", {"content": "ls"})]

    @pytest.mark.parametrize(
        "tag, tool", [("bash", "shell"), ("sh", "shell"), ("python", "ipython")]
    )
    def test_fences_gptme_stopped_running_are_calls_only_in_old_logs(self, tag, tool):
        def tools(timestamp):
            record = {"role": "assistant", "content": f"```{tag}\nx\n```", "timestamp": timestamp}
            return [m.tool_name for m in _normalize_gptme([record])]

        assert tools("2024-10-01T10:00:00") == [tool]
        assert tools("2026-03-01T10:00:00+00:00") == [None]
        assert tools(None) == [None]

    def test_markdown_py_fence_is_ipython(self):
        records = [{"role": "assistant", "content": "```py\nprint('hi')\n```"}]
        assert [m.tool_name for m in _normalize_gptme(records)] == ["ipython"]

    @pytest.mark.parametrize("tool", ["save", "morph", "hashline_edit"])
    def test_markdown_edit_with_path(self, tool: str):
        """```save path/to/file.py, and the other edit tools, extract path into tool_input."""
        records = [
            {
                "role": "assistant",
                "content": f"```{tool} hello.py\nprint('hello')\n```",
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == tool
        assert tool_msgs[0].tool_input == {"path": "hello.py", "content": "print('hello')"}

    def test_xml_format(self):
        """<tool-use><name>body</name></tool-use> emits tool_name/tool_input."""
        records = [
            {
                "role": "assistant",
                "content": "<tool-use><shell>printf 'hello'</shell></tool-use>",
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
            {
                "role": "system",
                "content": "hello",
                "timestamp": "2026-03-01T10:00:01+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "shell"
        assert "printf" in (tool_msgs[0].tool_input or {}).get("content", "")
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1

    @pytest.mark.parametrize(
        ("call", "expected"),
        [
            (
                '<patch args="src/a b.py">\nold &lt; new\n</patch>',
                ("patch", {"path": "src/a b.py", "content": "old < new"}),
            ),
            (
                "<save path='x &amp; y.md'>text</save>",
                ("save", {"path": "x & y.md", "content": "text"}),
            ),
            (
                '<save args="a.html?x=1&copy=2"><b>hi</b></save>',
                ("save", {"path": "a.html?x=1&copy=2", "content": "<b>hi</b>"}),
            ),
            (
                '<read args="a.py 1-20"></read>',
                ("read", {"args": ["a.py", "1-20"], "content": ""}),
            ),
            (
                "<shell>make &amp;&amp; echo ok</shell>",
                ("shell", {"content": "make && echo ok"}),
            ),
        ],
    )
    def test_xml_call_arguments(self, call, expected):
        """gptme reads attributes as arguments and decodes entities."""
        invoke = re.sub(r"^<(\w+)(.*)</\w+>$", r'<invoke name="\1"\2</invoke>', call, flags=re.S)
        for content in (
            f"<tool-use>\n{call}\n</tool-use>",
            f"<function_calls>\n{invoke}\n</function_calls>",
        ):
            [parsed] = parse_gptme_toolcalls(content)
            assert (parsed["tool_name"], parsed["tool_input"]) == expected
            assert content[parsed["start"] : parsed["end"]] == content

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            # The cases of gptme's own test_xml_call_content_is_kept_as_written.
            (
                "<h1>T</h1>\n<p>&lt;b&gt; &amp; &nbsp;</p>",
                "<h1>T</h1>\n<p>&lt;b&gt; &amp; &nbsp;</p>",
            ),
            ("cat <<EOF > f\n<b>x</b>\nEOF", "cat <<EOF > f\n<b>x</b>\nEOF"),
            ("curl 'x?a=1&copy=2&notify=3'", "curl 'x?a=1&copy=2&notify=3'"),
            ("ls <file> 2>&1 | sort", "ls <file> 2>&1 | sort"),
            ("make &amp;&amp; sort &lt; in", "make && sort < in"),
            ("echo &amp;lt; &#39;x&#39;", "echo &lt; 'x'"),
            ("echo '</shell>' done", "echo '</shell>' done"),
            ("<![CDATA[echo '<b>' &amp;]]>", "echo '<b>' &amp;"),
            (
                "<![CDATA[echo '<tool-use><shell>x</shell></tool-use>']]>",
                "echo '<tool-use><shell>x</shell></tool-use>'",
            ),
        ],
    )
    def test_xml_call_content_is_kept_as_written(self, body, expected):
        """Only escapes are decoded, and none if the content has a closing tag."""
        content = f"Is 1 < 2?\n<tool-use>\n<shell>\n{body}\n</shell>\n</tool-use> after"
        [call] = parse_gptme_toolcalls(content)
        assert (call["tool_name"], call["tool_input"]) == ("shell", {"content": expected})
        assert content[: call["start"]] == "Is 1 < 2?\n"
        assert content[call["end"] :] == " after"

    def test_xml_block_with_several_calls(self):
        """Every call of a block counts, and none in a comment or a fence."""
        content = (
            "<!-- <tool-use><shell>no</shell></tool-use> -->\n"
            "```txt\n<!-- <tool-use>\n```\n"
            '<tool-use><save args="a.html"><i>1</i></save><Shell>2</Shell>'
            "<github.getIssue>{}</github.getIssue><todo/></tool-use>"
            '<function_calls><invoke name="shell"><command>3</command></invoke></function_calls>'
        )
        calls = parse_gptme_toolcalls(content)
        assert [(c["tool_name"], c["tool_input"]) for c in calls] == [
            ("save", {"path": "a.html", "content": "<i>1</i>"}),
            ("shell", {"content": "2"}),
            ("github.getIssue", {"content": "{}"}),
            ("todo", {"content": ""}),
            ("shell", {"command": "3"}),
        ]
        spans = [content[c["start"] : c["end"]] for c in calls]
        assert "".join(spans) == content[content.index("<tool-use><save") :]

    @pytest.mark.parametrize(
        "before", ["A `<tool-use>` block:\n", "<tool-use>\n", "<tool-use>x</tool-use> "]
    )
    def test_mentioned_xml_tag_does_not_hide_the_call(self, before):
        """gptme's lenient parser runs the call that follows such a tag."""
        content = f"{before}<tool-use><shell>ls</shell></tool-use>"
        [call] = parse_gptme_toolcalls(content)
        assert (call["tool_name"], call["tool_input"]) == ("shell", {"content": "ls"})
        assert content[: call["start"]] == before

    def test_mentioned_function_calls_tag_does_not_hide_the_calls(self):
        prose = "Use a `<function_calls>` block.\n"
        tool_use = "<tool-use><shell>ls</shell></tool-use>"
        invoke = '<function_calls>Now: <invoke name="read">a</invoke></function_calls>'
        content = f"{prose}{tool_use}\n{prose}{invoke}"
        calls = parse_gptme_toolcalls(content)
        assert [c["tool_name"] for c in calls] == ["shell", "read"]
        assert [content[c["start"] : c["end"]] for c in calls] == [tool_use, invoke]

    def test_function_calls_multiple_invokes(self):
        """Each invoke keeps its own arguments, without leaking wrapper prose."""
        norm = _normalize_gptme(
            [
                {
                    "role": "assistant",
                    "content": (
                        'Before <function_calls><invoke name="read">A</invoke>'
                        '<invoke name="shell">B</invoke></function_calls> after'
                    ),
                }
            ]
        )
        calls = [m for m in norm if m.tool_name]
        assert [m.tool_name for m in calls] == ["read", "shell"]
        assert [m.tool_input for m in calls] == [{"content": "A"}, {"content": "B"}]
        assert [m.content for m in norm if not m.tool_name] == ["Before", "after"]

    def test_system_without_tool_window_stays_system(self):
        """system messages not following a tool call keep role='system'."""
        records = [
            {
                "role": "user",
                "content": "Hello",
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
            {
                "role": "system",
                "content": "A system prompt",
                "timestamp": "2026-03-01T10:00:01+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        assert len(norm) == 2
        assert norm[1].role == "system"

    def test_text_before_tool_call_preserved(self):
        """Text before a tool call is emitted as a separate assistant message."""
        records = [
            {
                "role": "assistant",
                "content": "Let me check:\n```shell\nls\n```",
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        text_msgs = [m for m in norm if m.role == "assistant" and not m.tool_name and m.content]
        assert len(text_msgs) == 1
        assert "Let me check" in text_msgs[0].content

    def test_text_between_and_after_tool_calls_preserved(self):
        """Splitting tool calls must not discard surrounding assistant prose."""
        norm = _normalize_gptme(
            [
                {
                    "role": "assistant",
                    "content": 'Before\n```shell\nls\n```\nBetween\n@shell(s2): {"command": "pwd"}\nAfter',
                    "metadata": {"usage": {"input_tokens": 10}},
                }
            ]
        )
        assert [m.content if not m.tool_name else m.tool_name for m in norm] == [
            "Before",
            "shell",
            "Between",
            "shell",
            "After",
        ]
        assert sum(m.usage is not None for m in norm) == 1

    def test_tool_syntax_inside_arguments_not_an_extra_call(self):
        content = "@save(s1): " + json.dumps(
            {"path": "example.txt", "content": "<tool-use><shell>ls</shell></tool-use>"}
        )
        norm = _normalize_gptme([{"role": "assistant", "content": content}])
        assert [m.tool_name for m in norm if m.tool_name] == ["save"]
        assert norm[0].tool_input["content"] == "<tool-use><shell>ls</shell></tool-use>"

    def test_unknown_lang_tag_not_a_tool(self):
        """Fenced blocks with unknown lang tags (e.g. json, yaml) are NOT tool calls."""
        records = [
            {
                "role": "assistant",
                "content": '```json\n{"key": "value"}\n```',
                "timestamp": "2026-03-01T10:00:00+00:00",
            },
        ]
        norm = _normalize_gptme(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 0
        assert norm[0].role == "assistant"
        assert "json" in norm[0].content


class TestNormalizeCc:
    def test_tool_use_emitted(self, cc_jsonl: Path):
        records = [
            json.loads(line) for line in cc_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_cc(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "Write"
        assert tool_msgs[0].role == "assistant"

    def test_tool_input_preserved(self, cc_jsonl: Path):
        records = [
            json.loads(line) for line in cc_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_cc(records)
        write_msg = next(m for m in norm if m.tool_name == "Write")
        assert write_msg.tool_input == {"file_path": "test.py", "content": "# test"}

    def test_tool_result_emitted(self, cc_jsonl: Path):
        records = [
            json.loads(line) for line in cc_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_cc(records)
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1
        assert "written" in results[0].content.lower()
        assert results[0].is_error is False

    def test_text_turn_emitted(self, cc_jsonl: Path):
        records = [
            json.loads(line) for line in cc_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_cc(records)
        text_msgs = [m for m in norm if m.role == "assistant" and not m.tool_name and m.content]
        assert len(text_msgs) == 1
        assert "write a test" in text_msgs[0].content.lower()

    def test_text_turn_precedes_tool_calls(self, cc_jsonl: Path):
        records = [
            json.loads(line) for line in cc_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_cc(records)
        assert norm[0].role == "assistant"
        assert norm[0].tool_name is None
        assert "write a test" in norm[0].content.lower()
        assert norm[1].tool_name == "Write"

    def test_error_tool_result(self, tmp_path: Path):
        records = [
            {
                "type": "user",
                "timestamp": "2026-03-01T10:00:05.000Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tool_err",
                            "content": "Permission denied",
                            "is_error": True,
                        }
                    ],
                },
            }
        ]
        norm = _normalize_cc(records)
        assert len(norm) == 1
        assert norm[0].is_error is True


class TestNormalizeCodex:
    def test_message_turn(self, codex_jsonl: Path):
        records = [
            json.loads(line)
            for line in codex_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_codex(records)
        text_msgs = [m for m in norm if m.role == "assistant" and not m.tool_name and m.content]
        assert any("Writing" in m.content for m in text_msgs)

    def test_function_call(self, codex_jsonl: Path):
        records = [
            json.loads(line)
            for line in codex_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_codex(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "exec_command"

    def test_function_call_output(self, codex_jsonl: Path):
        records = [
            json.loads(line)
            for line in codex_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_codex(records)
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1
        assert "exited" in results[0].content.lower()


class TestNormalizeGrok:
    def test_thought_emitted(self, grok_jsonl: Path):
        records = [
            json.loads(line) for line in grok_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_grok(records)
        text_msgs = [m for m in norm if m.role == "assistant" and not m.tool_name and m.content]
        assert any("write a test" in m.content.lower() for m in text_msgs)

    def test_tool_call_emitted(self, grok_jsonl: Path):
        records = [
            json.loads(line) for line in grok_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_grok(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "write"
        assert tool_msgs[0].tool_input == {"path": "test.py", "content": "# test"}

    def test_tool_result_emitted(self, grok_jsonl: Path):
        records = [
            json.loads(line) for line in grok_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_grok(records)
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1
        assert "written" in results[0].content.lower()
        assert results[0].is_error is False

    def test_skips_available_commands_and_end(self, grok_jsonl: Path):
        records = [
            json.loads(line) for line in grok_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_grok(records)
        # available_commands and end records must not produce messages
        assert all(m.role in ("assistant", "tool_result") for m in norm)

    def test_error_tool_result(self):
        records = [
            {"type": "available_commands", "commands": ["run_terminal_command"]},
            {
                "type": "tool_call",
                "toolName": "run_terminal_command",
                "toolCallId": "tc_err",
                "rawInput": {"command": "ls /nonexistent"},
            },
            {
                "type": "tool_call_update",
                "toolCallId": "tc_err",
                "status": "completed",
                "rawOutput": {"exit_code": 1, "output_for_prompt": "ls: cannot access"},
            },
        ]
        norm = _normalize_grok(records)
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1
        assert results[0].is_error is True


class TestNormalizeCopilot:
    def test_assistant_text(self, copilot_jsonl: Path):
        records = [
            json.loads(line)
            for line in copilot_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_copilot(records)
        text_msgs = [m for m in norm if m.role == "assistant" and not m.tool_name and m.content]
        assert len(text_msgs) == 1
        assert "Writing" in text_msgs[0].content

    def test_tool_request(self, copilot_jsonl: Path):
        records = [
            json.loads(line)
            for line in copilot_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_copilot(records)
        tool_msgs = [m for m in norm if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "write"
        assert tool_msgs[0].tool_input == {"path": "test.py", "content": "# test"}

    def test_tool_result(self, copilot_jsonl: Path):
        records = [
            json.loads(line)
            for line in copilot_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_copilot(records)
        results = [m for m in norm if m.role == "tool_result"]
        assert len(results) == 1
        assert results[0].is_error is False

    def test_tool_call_id_links_request_and_result(self, copilot_jsonl: Path):
        records = [
            json.loads(line)
            for line in copilot_jsonl.read_text(encoding="utf-8").strip().splitlines()
        ]
        norm = _normalize_copilot(records)
        request = next(m for m in norm if m.tool_name)
        result = next(m for m in norm if m.role == "tool_result")
        assert request.tool_call_id == "tc_001"
        assert result.tool_call_id == "tc_001"

    def test_failed_result_keeps_error_message(self):
        # Live shape (copilot-cli, 2026-10): failures carry no `result`, only `error`.
        records = [
            {
                "type": "tool.execution_complete",
                "timestamp": "2026-10-09T07:09:47.487Z",
                "data": {
                    "toolCallId": "call_yOch1fsPKzS4tjqeN3LGNlYw",
                    "success": False,
                    "error": {"message": "Path does not exist", "code": "failure"},
                },
            }
        ]
        results = [m for m in _normalize_copilot(records) if m.role == "tool_result"]
        assert len(results) == 1
        assert results[0].is_error is True
        assert results[0].tool_result == "Path does not exist"
        assert results[0].content == "Path does not exist"


# ---------------------------------------------------------------------------
# Integration tests for read_transcript
# ---------------------------------------------------------------------------


class TestReadTranscript:
    def test_gptme_transcript(self, gptme_jsonl: Path):
        t = read_transcript(gptme_jsonl)
        assert t.harness == "gptme"
        assert t.schema_version == TRANSCRIPT_SCHEMA_VERSION
        assert len(t.messages) == 3
        assert "view_transcript" in t.capabilities

    def test_cc_transcript(self, cc_jsonl: Path):
        t = read_transcript(cc_jsonl)
        assert t.harness == "claude-code"
        assert t.model == "claude-opus-4-6"
        assert len(t.messages) > 0
        assert "view_transcript" in t.capabilities

    def test_codex_transcript(self, codex_jsonl: Path):
        t = read_transcript(codex_jsonl)
        assert t.harness == "codex"
        assert t.model == "gpt-5.3-codex"
        assert len(t.messages) > 0

    def test_copilot_transcript(self, copilot_jsonl: Path):
        t = read_transcript(copilot_jsonl)
        assert t.harness == "copilot"
        assert t.model == "gpt-5.4"
        assert [(m.role, m.content) for m in t.messages] == [
            ("user", "Write a test."),
            ("assistant", "Writing a test file."),
            ("assistant", ""),  # the tool call
            ("tool_result", "File written"),
        ]

    def test_copilot_session_id_is_the_directory(self, copilot_jsonl: Path):
        """Every Copilot session file is called events.jsonl."""
        session = copilot_jsonl.parent / "11111111-2222-4333-8444-555555555555"
        session.mkdir()
        t = read_transcript(copilot_jsonl.rename(session / "events.jsonl"))
        assert t.session_id == session.name

    def test_grok_transcript(self, grok_jsonl: Path):
        t = read_transcript(grok_jsonl)
        assert t.harness == "grok"
        assert t.model == "grok-4.5-build"
        assert len(t.messages) > 0
        tool_msgs = [m for m in t.messages if m.tool_name]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_name == "write"

    def test_started_at_and_last_activity(self, gptme_jsonl: Path):
        t = read_transcript(gptme_jsonl)
        assert t.started_at is not None
        assert t.last_activity is not None
        assert t.started_at <= t.last_activity

    def test_trajectory_path_is_absolute(self, gptme_jsonl: Path):
        t = read_transcript(gptme_jsonl)
        assert Path(t.trajectory_path).is_absolute()

    def test_to_json_roundtrip(self, gptme_jsonl: Path):
        t = read_transcript(gptme_jsonl)
        data = json.loads(t.to_json())
        assert data["schema_version"] == TRANSCRIPT_SCHEMA_VERSION
        assert data["harness"] == "gptme"
        assert isinstance(data["messages"], list)
        assert len(data["messages"]) == len(t.messages)

    def test_empty_file(self, tmp_path: Path):
        empty = tmp_path / "empty.jsonl"
        empty.write_text("")
        t = read_transcript(empty)
        assert t.messages == []
        assert "view_transcript" not in t.capabilities

    def test_message_to_dict_omits_none(self, gptme_jsonl: Path):
        t = read_transcript(gptme_jsonl)
        for msg in t.messages:
            d = msg.to_dict()
            # None fields should not appear
            assert "tool_name" not in d or d["tool_name"] is not None
            assert "tool_input" not in d or d["tool_input"] is not None

    def test_gptme_session_directory(self, gptme_jsonl: Path):
        """read_transcript resolves gptme session dirs to conversation.jsonl."""
        # gptme_jsonl is a file; move it into a dir as conversation.jsonl
        session_dir = gptme_jsonl.parent / "2026-04-07-test-session"
        session_dir.mkdir()
        dest = session_dir / "conversation.jsonl"
        dest.write_text(gptme_jsonl.read_text(encoding="utf-8"))
        t = read_transcript(session_dir)
        assert t.harness == "gptme"
        assert len(t.messages) == 3

    def test_directory_without_conversation_jsonl(self, tmp_path: Path):
        """read_transcript raises FileNotFoundError for dirs without conversation.jsonl."""
        empty_dir = tmp_path / "empty-session"
        empty_dir.mkdir()
        with pytest.raises(FileNotFoundError, match="conversation.jsonl"):
            read_transcript(empty_dir)


class TestNormalizedMessageSerialization:
    def test_to_dict_basic(self):
        msg = NormalizedMessage(role="user", content="hello")
        d = msg.to_dict()
        assert d == {"role": "user", "content": "hello"}

    def test_to_dict_with_tool(self):
        msg = NormalizedMessage(
            role="assistant",
            content="",
            tool_name="Bash",
            tool_input={"command": "ls"},
        )
        d = msg.to_dict()
        assert d["tool_name"] == "Bash"
        assert d["tool_input"] == {"command": "ls"}
        # content="" should be omitted? No — content is always present.
        # Check is_error=False is omitted
        assert "is_error" not in d

    def test_to_dict_error_flag_included(self):
        msg = NormalizedMessage(role="tool_result", content="fail", is_error=True)
        d = msg.to_dict()
        assert d["is_error"] is True


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestTranscriptCli:
    def test_transcript_json(self, gptme_jsonl: Path):
        from click.testing import CliRunner
        from gptme_sessions.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["transcript", str(gptme_jsonl), "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["schema_version"] == TRANSCRIPT_SCHEMA_VERSION
        assert data["harness"] == "gptme"
        assert isinstance(data["messages"], list)

    def test_transcript_messages_only(self, gptme_jsonl: Path):
        from click.testing import CliRunner
        from gptme_sessions.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["transcript", str(gptme_jsonl), "--messages-only"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert isinstance(data, list)
        assert all("role" in m for m in data)

    def test_transcript_human_readable(self, gptme_jsonl: Path):
        from click.testing import CliRunner
        from gptme_sessions.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["transcript", str(gptme_jsonl)])
        assert result.exit_code == 0, result.output
        assert "gptme" in result.output
        assert "Messages:" in result.output
        assert "Last activity: " in result.output

    def test_transcript_missing_file(self, tmp_path: Path):
        from click.testing import CliRunner
        from gptme_sessions.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["transcript", str(tmp_path / "nonexistent.jsonl")])
        assert result.exit_code != 0

    def test_transcript_cc_json(self, cc_jsonl: Path):
        from click.testing import CliRunner
        from gptme_sessions.cli import cli

        runner = CliRunner()
        result = runner.invoke(cli, ["transcript", str(cc_jsonl), "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["harness"] == "claude-code"
        assert data["model"] == "claude-opus-4-6"
