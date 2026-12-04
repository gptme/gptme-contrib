"""gptme conversations in the markdown tool format must count their tool calls.

``extract_signals`` only recognised ``@tool(call_id): {...}`` calls, so a
conversation whose assistant turns ran fenced ``shell`` / ``save`` blocks
reported ``tool_calls: {}`` and its work was not credited (gptme/gptme-contrib#2766).
"""

import json

from gptme_sessions.gptme_tool_calls import has_tool_format_call, markdown_format_calls
from gptme_sessions.signals import extract_from_path, extract_signals

FENCE = "```"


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


def test_prose_fences_in_a_tool_format_conversation_are_not_calls():
    msgs = [
        {
            "role": "assistant",
            "content": "@shell(c1): " + json.dumps({"command": "ls"}),
            "timestamp": "2026-12-03T10:00:00",
        },
        {"role": "system", "call_id": "c1", "content": "a.txt", "timestamp": "2026-12-03T10:00:01"},
        {
            "role": "assistant",
            "content": f"Done. To rerun:\n{FENCE}shell\nls\n{FENCE}\n",
            "timestamp": "2026-12-03T10:00:02",
        },
    ]
    assert extract_signals(msgs)["tool_calls"] == {"shell": 1}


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
    assert markdown_format_calls(content, "m") == [
        ("save", "m-0", json.dumps({"path": "README.md"}))
    ]
    assert not has_tool_format_call(
        f'{FENCE}text\n{doc.replace("make test", "@shell(c1): {}")}{FENCE}\n'
    )


def test_call_right_after_a_closed_save_block_is_a_call():
    # A bare fence followed by content is still a closer when no nested
    # closer follows it.
    content = f'{FENCE}save notes.md\nhello\n{FENCE}\n@shell(c1): {{"command": "ls"}}'
    assert has_tool_format_call(content)
    msgs = [{"role": "assistant", "content": content, "timestamp": "2026-12-03T10:00:00"}]
    assert extract_signals(msgs)["tool_calls"] == {"shell": 1}


def test_call_after_a_save_block_then_a_tagged_block_is_a_call():
    content = (
        f"{FENCE}save notes.md\nhello\n{FENCE}\n"
        f'@shell(c1): {{"command": "ls"}}\n{FENCE}text\nout\n{FENCE}\nmore\n'
    )
    assert has_tool_format_call(content)


def test_bare_fence_always_closes_a_shell_block():
    # Shell has no fence syntax: content after the closer is not nested.
    content = f"{FENCE}shell\nls\n{FENCE}\nNow the output:\n{FENCE}\nfoo\n{FENCE}\nok\n"
    assert markdown_format_calls(content, "m") == [("shell", "m-0", json.dumps({"command": "ls"}))]


def test_shorter_bare_fence_does_not_close_the_block():
    # No lookahead-confirmed nesting: only the length check keeps the short
    # fence inside the save and the following tool-format call outside it.
    content = f"````save README.md\n{FENCE}\n````\n@shell(c1): {{}}\n"
    assert markdown_format_calls(content, "m") == [
        ("save", "m-0", json.dumps({"path": "README.md"}))
    ]
    assert has_tool_format_call(content)


def test_longer_bare_fence_closes_the_block():
    content = f"{FENCE}save a.md\nx\n````\n{FENCE}shell\nls\n{FENCE}"
    assert markdown_format_calls(content, "m") == [
        ("save", "m-0", json.dumps({"path": "a.md"})),
        ("shell", "m-1", json.dumps({"command": "ls"})),
    ]
    assert has_tool_format_call(f"{FENCE}save a.md\nx\n````\n@shell(c1): {{}}\n")
