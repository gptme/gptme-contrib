"""gptme conversations in the markdown tool format must count their tool calls.

``extract_signals`` only recognised ``@tool(call_id): {...}`` calls, so a
conversation whose assistant turns ran fenced ``shell`` / ``save`` blocks
reported ``tool_calls: {}`` and its work was not credited (gptme/gptme-contrib#2766).
"""

import json

from gptme_sessions.gptme_tool_calls import message_calls
from gptme_sessions.signals import extract_from_path, extract_signals

FENCE = "```"


def _calls(content: str) -> list[tuple[str, dict]]:
    return [
        (c.tool, c.args) for c in message_calls({"role": "assistant", "content": content}, "m")[0]
    ]


def _markdown_convo() -> list[dict]:
    assistant = (
        "Let me check and write the file.\n"
        f"{FENCE}shell\nls -la\n{FENCE}\n"
        f"{FENCE}save /tmp/x.py\nprint('hi')\n{FENCE}\n"
    )
    return [
        {"role": "user", "content": "write x.py", "timestamp": "2026-12-03T10:00:00"},
        {"role": "assistant", "content": assistant, "timestamp": "2026-12-03T10:00:05"},
        {"role": "system", "content": "Saved to /tmp/x.py", "timestamp": "2026-12-03T10:00:06"},
    ]


def test_markdown_tool_blocks_are_counted():
    signals = extract_signals(_markdown_convo())
    assert signals["tool_calls"] == {"shell": 1, "save": 1}
    assert signals["file_writes"] == ["/tmp/x.py"]
    assert signals["steps"] == 1


def test_extract_from_path_detects_and_counts_markdown_calls(tmp_path):
    log = tmp_path / "conversation.jsonl"
    log.write_text("".join(json.dumps(m) + "\n" for m in _markdown_convo()))
    assert extract_from_path(log)["tool_calls"] == {"shell": 1, "save": 1}


def test_markdown_shell_commit_is_recorded():
    msgs = [
        {
            "role": "assistant",
            "content": f"{FENCE}shell\ngit commit -m 'fix: x'\n{FENCE}",
            "timestamp": "2026-12-03T10:00:00",
        },
        {
            "role": "system",
            "content": "[master abc1234] fix: x\n 1 file changed, 1 insertion(+)",
            "timestamp": "2026-12-03T10:00:01",
        },
    ]
    signals = extract_signals(msgs)
    assert signals["tool_calls"] == {"shell": 1}
    assert signals["git_commits"] == ["fix: x (abc1234)"]


def test_non_tool_and_nested_fences_are_not_calls():
    readme = f"# Usage\n\n{FENCE}shell\nmake test\n{FENCE}\n"
    msgs = [
        {
            "role": "assistant",
            "content": (
                f"{FENCE}python\nprint(1)\n{FENCE}\n"
                f"{FENCE}save README.md\n{readme}{FENCE}\n"
                f"{FENCE}shell\necho unclosed\n"
            ),
            "timestamp": "2026-12-03T10:00:00",
        }
    ]
    # The python block is not a tool, the nested shell block is file content,
    # and the unclosed block never ran.
    assert extract_signals(msgs)["tool_calls"] == {"save": 1}


def test_fence_in_a_tool_format_conversation_is_a_call():
    # gptme's tool format still runs fenced blocks. Code samples it does not
    # run (```bash, ```python) are not calls.
    msgs = [
        {
            "role": "assistant",
            "content": "@shell(c1): " + json.dumps({"command": "ls"}),
            "timestamp": "2026-12-03T10:00:00",
        },
        {"role": "system", "call_id": "c1", "content": "a.txt", "timestamp": "2026-12-03T10:00:01"},
        {
            "role": "assistant",
            "content": f"{FENCE}shell\npwd\n{FENCE}\nTo rerun:\n{FENCE}bash\nls\n{FENCE}\n",
            "timestamp": "2026-12-03T10:00:02",
        },
    ]
    assert extract_signals(msgs)["tool_calls"] == {"shell": 2}


def test_tool_call_text_inside_a_saved_file_is_not_a_call():
    # A saved README documenting the tool format must not flip the conversation
    # to tool format, which would drop the real fenced calls and count the example.
    doc = '# Tool format\n\n@shell(c1): {"command": "ls"}\n'
    assistant = f"{FENCE}save README.md\n{doc}{FENCE}\n{FENCE}shell\nmake test\n{FENCE}\n"
    msgs = [{"role": "assistant", "content": assistant, "timestamp": "2026-12-03T10:00:00"}]
    signals = extract_signals(msgs)
    assert signals["tool_calls"] == {"save": 1, "shell": 1}
    assert signals["file_writes"] == ["README.md"]


def test_fenced_example_in_a_tool_format_turn_is_not_a_call():
    example = f'{FENCE}text\n@save(c9): {{"path": "/etc/x"}}\n{FENCE}\n'
    content = f'Format example:\n{example}@shell(c1): {{"command": "ls"}}'
    msgs = [{"role": "assistant", "content": content, "timestamp": "2026-12-03T10:00:00"}]
    signals = extract_signals(msgs)
    assert signals["tool_calls"] == {"shell": 1}


PR_URL = "https://github.com/example/project/pull/42"
PR_RESULT = f"Ran command: `gh pr create ...`\n\n{FENCE}stdout\n{PR_URL}\n{FENCE}\n"


def _pr_turn(assistant: str, results: list[tuple[int | None, str]]) -> list[dict]:
    msgs = [{"role": "assistant", "content": assistant, "timestamp": "2026-12-03T10:00:00"}]
    for index, content in results:
        msg: dict = {"role": "system", "content": content, "timestamp": "2026-12-03T10:00:01"}
        if index is not None:
            msg["metadata"] = {"tool_call": index}
        msgs.append(msg)
    return msgs


def test_markdown_pr_create_result_is_paired_by_tool_call_stamp():
    assistant = (
        f"{FENCE}shell\ngit push\n{FENCE}\n"
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    )
    # A hook message (unstamped) sits between the two results.
    msgs = _pr_turn(assistant, [(0, "Ran command: `git push`"), (None, "hook"), (1, PR_RESULT)])
    signals = extract_signals(msgs)
    assert signals["prs_submitted"] == ["PR #42"]
    assert PR_URL in signals["deliverables"]


def test_markdown_pr_url_from_another_call_is_not_credited():
    assistant = (
        f"{FENCE}shell\ngh pr view 42\n{FENCE}\n"
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    )
    # The URL comes from the `gh pr view` result; the create failed.
    msgs = _pr_turn(assistant, [(0, PR_RESULT), (1, "Error: create failed")])
    assert extract_signals(msgs)["prs_submitted"] == []


def test_markdown_turn_with_unparsed_tool_block_is_not_paired():
    # gptme runs the ```python block as ipython (tool_call 0), so its indices
    # are shifted against the parsed calls; pairing would credit the wrong result.
    assistant = (
        f"{FENCE}python\nprint('{PR_URL}')\n{FENCE}\n"
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    )
    msgs = _pr_turn(assistant, [(0, PR_RESULT), (1, "Error: create failed")])
    assert extract_signals(msgs)["prs_submitted"] == []


def test_unstamped_markdown_result_is_not_paired():
    assistant = (
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    )
    assert extract_signals(_pr_turn(assistant, [(None, PR_RESULT)]))["prs_submitted"] == []


def test_incomplete_markdown_turn_with_unparsed_block_is_not_paired():
    # Execution stops after python. The only observed stamp (0) fits the
    # filtered call list, but belongs to python, not the unexecuted create.
    assistant = (
        f"{FENCE}python\nprint('{PR_URL}')\n{FENCE}\n"
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    )
    signals = extract_signals(_pr_turn(assistant, [(0, PR_RESULT)]))
    assert signals["prs_submitted"] == []
    assert PR_URL not in signals["deliverables"]


def test_partial_markdown_commit_output_from_unparsed_block_is_not_credited():
    assistant = (
        f"{FENCE}python\nprint('[master abc1234] fix: example')\n{FENCE}\n"
        f"{FENCE}shell\ngit commit -m 'fix: actual'\n{FENCE}\n"
    )
    signals = extract_signals(
        _pr_turn(assistant, [(0, "x" * 600 + "\n[master abc1234] fix: actual")])
    )
    assert signals["git_commits"] == []


def test_unknown_block_after_create_also_prevents_assumed_alignment():
    assistant = (
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
        f"{FENCE}custom_plugin\nexecute\n{FENCE}\n"
    )
    signals = extract_signals(_pr_turn(assistant, [(0, PR_RESULT)]))
    assert signals["tool_calls"] == {"shell": 1}
    assert signals["prs_submitted"] == []


def test_unknown_block_before_an_xml_call_prevents_assumed_alignment():
    create = "gh pr create --repo example/project --title fix --body fix"
    xml = f"<tool-use>\n<shell>\n{create}\n</shell>\n</tool-use>"
    signals = extract_signals(_pr_turn(xml, [(0, PR_RESULT)]))
    assert signals["prs_submitted"] == ["PR #42"]
    signals = extract_signals(
        _pr_turn(f"{FENCE}custom_plugin\nexecute\n{FENCE}\n{xml}", [(0, PR_RESULT)])
    )
    assert signals["tool_calls"] == {"shell": 1}
    assert signals["prs_submitted"] == []


def test_known_partial_turn_still_pairs_create_result():
    assistant = (
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
        f"{FENCE}shell\necho not run yet\n{FENCE}\n"
    )
    assert extract_signals(_pr_turn(assistant, [(0, PR_RESULT)]))["prs_submitted"] == ["PR #42"]


def test_nested_example_does_not_prevent_alignment():
    assistant = (
        f"{FENCE}save README.md\n# Example\n{FENCE}python\nprint(1)\n{FENCE}\n{FENCE}\n"
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    )
    signals = extract_signals(_pr_turn(assistant, [(0, "Saved README.md"), (1, PR_RESULT)]))
    assert signals["prs_submitted"] == ["PR #42"]


def test_bare_nested_example_inside_a_saved_file_is_not_a_call():
    # A bare-fenced example inside a save block opens a nested level rather
    # than closing the save, so the example is file content (#2766).
    doc = f'Example:\n{FENCE}\n@shell(c1): {{"command": "ls"}}\n{FENCE}\n'
    assistant = f"{FENCE}save README.md\n{doc}{FENCE}\n{FENCE}shell\nmake test\n{FENCE}\n"
    msgs = [{"role": "assistant", "content": assistant, "timestamp": "2026-12-03T10:00:00"}]
    signals = extract_signals(msgs)
    assert signals["tool_calls"] == {"save": 1, "shell": 1}
    assert signals["file_writes"] == ["README.md"]


def test_bare_nested_block_keeps_the_saved_body():
    doc = f"Run:\n{FENCE}\nmake test\n{FENCE}\nDone.\n"
    content = f"{FENCE}save README.md\n{doc}{FENCE}\n"
    assert _calls(content) == [("save", {"path": "README.md", "content": doc.rstrip("\n")})]
    assert _calls(f'{FENCE}text\n{doc.replace("make test", "@shell(c1): {}")}{FENCE}\n') == []


def test_call_right_after_a_closed_save_block_is_a_call():
    # A bare fence followed by content is still a closer when no nested
    # closer follows it.
    content = f'{FENCE}save notes.md\nhello\n{FENCE}\n@shell(c1): {{"command": "ls"}}'
    msgs = [{"role": "assistant", "content": content, "timestamp": "2026-12-03T10:00:00"}]
    assert extract_signals(msgs)["tool_calls"] == {"save": 1, "shell": 1}


def test_call_after_a_save_block_then_a_tagged_block_is_a_call():
    content = (
        f"{FENCE}save notes.md\nhello\n{FENCE}\n"
        f'@shell(c1): {{"command": "ls"}}\n{FENCE}text\nout\n{FENCE}\nmore\n'
    )
    assert [tool for tool, _ in _calls(content)] == ["save", "shell"]


def test_bare_fence_always_closes_a_shell_block():
    # Shell has no fence syntax: content after the closer is not nested.
    content = f"{FENCE}shell\nls\n{FENCE}\nNow the output:\n{FENCE}\nfoo\n{FENCE}\nok\n"
    assert _calls(content) == [("shell", {"command": "ls"})]


def test_shorter_bare_fence_does_not_close_the_block():
    # No lookahead-confirmed nesting: only the length check keeps the short
    # fence inside the save and the following tool-format call outside it.
    content = f"````save README.md\n{FENCE}\n````\n@shell(c1): {{}}\n"
    assert _calls(content) == [
        ("save", {"path": "README.md", "content": FENCE}),
        ("shell", {}),
    ]


def test_longer_bare_fence_closes_the_block():
    content = f"{FENCE}save a.md\nx\n````\n{FENCE}shell\nls\n{FENCE}"
    assert _calls(content) == [
        ("save", {"path": "a.md", "content": "x"}),
        ("shell", {"command": "ls"}),
    ]


def test_native_call_with_pretty_printed_json_and_fence_text_in_a_string():
    content = '@save(c1): {\n  "path": "a.md",\n  "content": "```shell\\nls\\n```"\n}\n'
    assert _calls(content) == [("save", {"path": "a.md", "content": "```shell\nls\n```"})]


def test_xml_calls_count_and_pair():
    content = (
        "<tool-use><shell>git push</shell></tool-use>\n"
        "<tool-use><shell>gh pr create --repo example/project --title fix --body fix</shell>"
        "</tool-use>"
    )
    signals = extract_signals(_pr_turn(content, [(0, "pushed"), (1, PR_RESULT)]))
    assert signals["tool_calls"] == {"shell": 2}
    assert signals["prs_submitted"] == ["PR #42"]


def test_fenced_results_are_stamped_before_native_ones():
    # gptme runs the fence first (tool_call 0) although it is written second.
    content = (
        '@shell(c1): {"command": "gh pr view 7"}\n'
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    )
    assert extract_signals(_pr_turn(content, [(0, PR_RESULT)]))["prs_submitted"] == ["PR #42"]
    assert extract_signals(_pr_turn(content, [(1, PR_RESULT)]))["prs_submitted"] == []


def test_xml_beside_a_fence_is_not_paired():
    # gptme runs only one of the two kinds, so positions are unknown.
    content = (
        f"{FENCE}shell\ngh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
        "<tool-use><shell>gh pr view 42</shell></tool-use>"
    )
    assert extract_signals(_pr_turn(content, [(0, PR_RESULT)]))["prs_submitted"] == []


def test_gh_command_on_the_fence_line_is_read():
    content = f"{FENCE}gh pr create --repo example/project --title fix --body fix\n{FENCE}\n"
    assert extract_signals(_pr_turn(content, [(0, PR_RESULT)]))["prs_submitted"] == ["PR #42"]


def test_shell_tags_gptme_no_longer_runs_count_only_in_old_logs():
    content = f"{FENCE}bash\nls\n{FENCE}\n"
    old = {"role": "assistant", "content": content, "timestamp": "2024-09-01T10:00:00"}
    new = {**old, "timestamp": "2026-12-03T10:00:00"}
    assert extract_signals([old])["tool_calls"] == {"shell": 1}
    assert extract_signals([new])["tool_calls"] == {}


def test_native_call_with_repairable_json_counts_and_a_cut_off_one_does_not():
    # gptme repairs balanced but malformed arguments and runs the call; a call
    # cut off inside its arguments never ran.
    assert _calls('@complete(c1): {"unused": }') == [("complete", {"raw": '{"unused": }'})]
    assert _calls('@shell(c1): {"command": "a\nb"}') == [("shell", {"command": "a\nb"})]
    assert _calls('@shell(c1): {"command": "unfinished') == []
    # A file tool's path is still read from it; other text that looks like one is not.
    assert _calls('@save(c1): {"path": "a.md", "x": }')[0][1]["path"] == "a.md"
    assert "path" not in _calls('@shell(c1): {"command": "jq", "path": "a.md", "x": }')[0][1]


def test_closer_joined_to_the_next_opener_ends_one_call_and_starts_another():
    # gptme splits "``````shell" and runs both blocks.
    content = f"{FENCE}save a.md\nx\n{FENCE}{FENCE}shell\nls\n{FENCE}{FENCE}bash\nsample\n{FENCE}"
    assert _calls(content) == [
        ("save", {"path": "a.md", "content": "x"}),
        ("shell", {"command": "ls"}),
    ]
    pr = f"{FENCE}shell\nls\n{FENCE}{FENCE}shell\ngh pr create --title a --body b\n{FENCE}"
    signals = extract_signals(_pr_turn(pr, [(0, "a.txt"), (1, PR_RESULT)]))
    assert signals["prs_submitted"] == ["PR #42"]


def test_nested_or_wide_tagged_fences_are_not_joined():
    wide = f"{FENCE}{FENCE}save a.md\n{FENCE}shell\nls\n{FENCE}\n{FENCE}{FENCE}\n"
    assert _calls(wide) == [
        ("save", {"path": "a.md", "content": f"{FENCE}shell\nls\n{FENCE}"}),
    ]


def test_xml_shown_inside_a_fence_is_not_a_call():
    tool_use = "<tool-use><shell>gh pr create --title a --body b</shell></tool-use>"
    invoke = '<function_calls><invoke name="shell"><command>ls</command></invoke></function_calls>'
    content = f"{FENCE}text\n{tool_use}\n{invoke}\n{FENCE}\n"
    assert _calls(content) == []
    signals = extract_signals(_pr_turn(content, [(0, PR_RESULT)]))
    assert (signals["tool_calls"], signals["prs_submitted"]) == ({}, [])


def test_call_drafted_in_thinking_is_not_a_call():
    for call in (
        "<tool-use><shell>gh pr create --title a --body b</shell></tool-use>",
        f"{FENCE}shell\ngh pr create --title a --body b\n{FENCE}",
        '@shell(call-1): {"command": "gh pr create --title a --body b"}',
    ):
        messages = [
            {
                "role": "assistant",
                "content": f"<think>\n{call}\n</think>\nDone.",
                "timestamp": "2026-12-28T10:00:00",
            },
            {
                "role": "system",
                "content": "https://github.com/o/r/pull/1",
                "timestamp": "2026-12-28T10:00:01",
                "metadata": {"tool_call": 0},
            },
        ]
        signals = extract_signals(messages)
        assert signals["tool_calls"] == {}, call
        assert signals["deliverables"] == [], call


def test_stamp_skips_a_call_drafted_in_thinking():
    content = (
        f"<think>\n{FENCE}shell\nls a\n{FENCE}\n</think>\n"
        f"{FENCE}shell\ngh pr create --title a --body b\n{FENCE}"
    )
    calls, stamped = message_calls({"role": "assistant", "content": content}, "m")
    assert [c.command for c in calls] == ["gh pr create --title a --body b"]
    assert stamped == [calls[0].call_id]
