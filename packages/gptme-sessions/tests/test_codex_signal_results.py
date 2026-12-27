"""Codex signals follow command results across exec cells without mixing their outputs."""

import json

import pytest

from gptme_sessions.signals import extract_signals_codex

HEADER = "Script completed\nWall time 0.1 seconds\nOutput:\n"
PR_URL = "https://github.com/example/project/pull/42"
OTHER_URL = "https://github.com/example/project/pull/99"


def result(output="", code=0, *, session=None):
    value = {"chunk_id": "a1", "output": output, "exit_code": code}
    if session is not None:
        value["session_id"] = session
    return value


def cell(call_id, source, *results):
    return [
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": call_id,
                "input": source,
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": call_id,
                "output": HEADER + "\n".join(json.dumps(value) for value in results),
            },
        },
    ]


def create(*, partial=""):
    return cell(
        "create",
        'text(await tools.exec_command({cmd: "gh pr create --repo example/project"}));',
        result(partial, code=None, session=123),
    )


def poll(chars=""):
    return f"text(await tools.write_stdin({{session_id:123,chars:{json.dumps(chars)}}}));"


@pytest.mark.parametrize("partial", ["", PR_URL])
def test_pr_create_finishes_in_an_exec_poll(partial):
    messages = create(partial=partial) + cell("poll", poll(), result("" if partial else PR_URL))
    signals = extract_signals_codex(messages)
    assert signals["prs_submitted"] == ["PR #42"]
    assert PR_URL in signals["deliverables"]


@pytest.mark.parametrize("reverse", [False, True])
def test_exec_poll_credits_its_own_result_beside_another_pr_url(reverse):
    invocations = [
        (poll(), result(PR_URL)),
        ('text(await tools.exec_command({cmd: "gh pr view 99 --json url"}));', result(OTHER_URL)),
    ]
    if reverse:
        invocations.reverse()
    source = "\n".join(source for source, _ in invocations)
    messages = create() + cell("poll", source, *(output for _, output in invocations))
    signals = extract_signals_codex(messages)
    assert signals["prs_submitted"] == ["PR #42"]
    assert PR_URL in signals["deliverables"]
    assert OTHER_URL not in signals["deliverables"]


def test_reordered_variable_results_do_not_guess_poll_attribution():
    messages = create() + cell(
        "poll",
        'const p = await tools.write_stdin({session_id:123,chars:""});'
        'const r = await tools.exec_command({cmd:"gh pr view 99 --json url"});'
        "text(r); text(p);",
        result(OTHER_URL),
        result(PR_URL),
    )
    assert extract_signals_codex(messages)["prs_submitted"] == []


def test_nonempty_stdin_retires_pr_creation_ownership():
    messages = (
        create()
        + cell("input", poll("gh pr view 99\n"), result("", code=None, session=123))
        + cell("poll", poll(), result(PR_URL))
    )
    assert extract_signals_codex(messages)["prs_submitted"] == []


def test_still_running_rebase_does_not_credit_a_rewritten_commit():
    messages = cell(
        "rebase",
        'text(await tools.exec_command({cmd:"git rebase upstream/master"}));',
        result(
            "Preparing rebase\nRebasing (2/10)\r\n"
            "[detached HEAD abcdef1234] feat: existing commit\n",
            code=None,
            session=456,
        ),
    )
    assert extract_signals_codex(messages)["git_commits"] == []


@pytest.mark.parametrize(
    "output",
    [
        "abcdef1234 docs: an existing commit\n",
        "[in-session-review] checkout /tmp/worktree @ abcdef123456 (fix/example): current\n",
        "[in-session-review] checkout /tmp/worktree @ 1234567abcde (fix/another): current\n",
    ],
)
def test_log_and_review_checkout_lines_are_not_new_commits(output):
    messages = cell(
        "inspect", 'text(await tools.exec_command({cmd:"git log -1 --oneline"}));', result(output)
    )
    assert extract_signals_codex(messages)["git_commits"] == []


def test_real_commit_beside_a_review_checkout_line_is_still_credited():
    messages = cell(
        "commit",
        'text(await tools.exec_command({cmd:"git commit -m fix"}));',
        result(
            "[in-session-review] checkout /tmp/worktree @ abcdef123456 (fix/example): current\n"
            "[fix/example abcdef1234] fix: actual new commit\n 2 files changed, 3 insertions(+)\n"
        ),
    )
    assert extract_signals_codex(messages)["git_commits"] == ["fix: actual new commit (abcdef1234)"]


def test_parallel_results_count_a_failure_before_a_success():
    messages = cell(
        "parallel",
        "const results = await Promise.allSettled(["
        'tools.exec_command({cmd:"false"}),tools.exec_command({cmd:"true"})]); text(results);',
        [
            {"status": "fulfilled", "value": result("failed", code=1)},
            {"status": "fulfilled", "value": result("success")},
        ],
    )
    assert extract_signals_codex(messages)["error_count"] == 1


def test_plain_other_tool_output_keeps_its_position_beside_a_poll():
    messages = create() + cell(
        "poll",
        "text(await tools.clock__curr_time({}));" + poll(),
        {"current_time": "2026-12-26 12:00:00 UTC"},
        result(PR_URL),
    )
    messages[-1]["payload"]["output"] = [
        {"type": "input_text", "text": HEADER},
        {"type": "input_text", "text": json.dumps({"current_time": "2026-12-26 12:00:00 UTC"})},
        {"type": "input_text", "text": json.dumps(result(PR_URL))},
    ]
    assert extract_signals_codex(messages)["prs_submitted"] == ["PR #42"]


def test_shell_text_that_resembles_a_property_is_unchanged():
    source = 'text(await tools.exec_command({cmd:"gh pr create --body \\"{session_id:123}\\""}));'
    assert extract_signals_codex(cell("create", source, result(PR_URL)))["prs_submitted"] == [
        "PR #42"
    ]


def test_cut_output_does_not_pair_a_poll_with_another_commands_result():
    messages = create() + cell(
        "poll",
        poll() + 'text(await tools.exec_command({cmd:"gh pr view 99 --json url"}));',
        result(OTHER_URL),
    )
    assert extract_signals_codex(messages)["prs_submitted"] == []


def test_legacy_single_poll_wrapper_keeps_creation_until_a_direct_poll_finishes():
    messages = (
        create()
        + cell(
            "legacy-poll",
            'const r = await tools.write_stdin({session_id:123,chars:""}); text(r);',
            result("", code=None, session=123),
        )
        + [
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "write_stdin",
                    "call_id": "finish",
                    "arguments": json.dumps({"session_id": 123, "chars": ""}),
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "finish",
                    "output": f"Process exited with code 0\nOutput:\n{PR_URL}",
                },
            },
        ]
    )
    assert extract_signals_codex(messages)["prs_submitted"] == ["PR #42"]


def test_ambiguous_poll_in_another_session_does_not_forget_a_pr_creation():
    messages = (
        create()
        + cell(
            "other-shell",
            'const r = await tools.write_stdin({session_id:456,chars:"echo status\\n"});'
            'text(r); text(await tools.exec_command({cmd:"true"}));',
            result("", code=None, session=456),
            result(""),
        )
        + cell("finish", poll(), result(PR_URL))
    )
    assert extract_signals_codex(messages)["prs_submitted"] == ["PR #42"]


def test_opaque_flat_output_cannot_shift_a_poll_onto_another_pr_url():
    messages = create() + cell(
        "poll",
        "text(await tools.read_log({}));" + poll() + "text(await tools.noop({}));",
    )
    messages[-1]["payload"]["output"] = (
        HEADER + "log\n" + json.dumps(result(OTHER_URL)) + "\n" + json.dumps(result(PR_URL)) + "\n"
    )
    assert extract_signals_codex(messages)["prs_submitted"] == []


def test_opaque_prints_keep_their_own_blocks_even_when_empty_or_result_shaped():
    messages = create() + cell(
        "poll",
        "text(await tools.read_log({}));" + poll() + "text(await tools.noop({}));",
    )
    messages[-1]["payload"]["output"] = [
        {"type": "input_text", "text": HEADER},
        {"type": "input_text", "text": "log\n" + json.dumps(result(OTHER_URL))},
        {"type": "input_text", "text": json.dumps(result(PR_URL))},
        {"type": "input_text", "text": ""},
    ]
    signals = extract_signals_codex(messages)
    assert signals["prs_submitted"] == ["PR #42"]
    assert OTHER_URL not in signals["deliverables"]


def test_javascript_trailing_comma_still_credits_a_created_pr():
    source = 'text(await tools.exec_command({cmd: "gh pr create", yield_time_ms: 1000,}));'
    assert extract_signals_codex(cell("create", source, result(PR_URL)))["prs_submitted"] == [
        "PR #42"
    ]


def test_trailing_comma_inside_a_shell_string_is_left_alone():
    source = 'text(await tools.exec_command({cmd: "gh pr create --body \\"{a: 1,}\\""}));'
    assert extract_signals_codex(cell("create", source, result(PR_URL)))["prs_submitted"] == [
        "PR #42"
    ]


def test_older_script_header_without_wall_time_still_credits_a_created_pr():
    source = 'text(await tools.exec_command({cmd: "gh pr create"}));'
    messages = cell("create", source, result(PR_URL))
    messages[1]["payload"]["output"] = messages[1]["payload"]["output"].replace(
        "Wall time 0.1 seconds\n", ""
    )
    assert extract_signals_codex(messages)["prs_submitted"] == ["PR #42"]


def test_exec_directive_comment_does_not_disable_poll_pairing():
    directive = '// @exec: {"yield_time_ms": 1000}\n'
    source = directive + poll() + "\n" + 'text(await tools.exec_command({cmd: "gh pr view 99"}));'
    messages = create() + cell("poll", source, result(PR_URL), result(OTHER_URL))
    signals = extract_signals_codex(messages)
    assert signals["prs_submitted"] == ["PR #42"]


@pytest.mark.parametrize("chunk_id", [False, True])
@pytest.mark.parametrize("wrapper_code", [0, 7])
def test_explicit_script_status_preserves_decoded_pr_and_commit_text(chunk_id, wrapper_code):
    source = 'text(await tools.exec_command({cmd: "git commit -m fix && gh pr create"}));'
    messages = cell("create", source)
    output = {
        "exit_code": 0,
        "output": "[fix/example abcdef1234] fix: decoded subject\n" + PR_URL + "\n",
    }
    if chunk_id:
        output["chunk_id"] = "a1"
    messages[-1]["payload"]["output"] = (
        f"Script completed\nWall time 0.1 seconds\nProcess exited with code {wrapper_code}\n"
        "Output:\n" + json.dumps(output)
    )
    signals = extract_signals_codex(messages)
    assert signals["git_commits"] == ["fix: decoded subject (abcdef1234)"]
    assert signals["error_count"] == (wrapper_code != 0)
    assert signals["prs_submitted"] == (["PR #42"] if wrapper_code == 0 else [])


@pytest.mark.parametrize("wrapper_code,nested_code", [(0, 1), (7, 0)])
def test_explicit_script_status_wins_without_leaving_escaped_output(wrapper_code, nested_code):
    from gptme_sessions.trajectory import _codex_output_metadata

    output = (
        f"Script completed\nWall time 0.1 seconds\nProcess exited with code {wrapper_code}\n"
        "Output:\n" + json.dumps({"exit_code": nested_code, "output": "first\nsecond\n"})
    )
    text, code = _codex_output_metadata(output)
    assert code == wrapper_code
    assert "first\nsecond\n" in text
    assert '"output"' not in text


@pytest.mark.parametrize("wrapper_code", [0, 7])
def test_explicit_script_status_with_separate_result_blocks(wrapper_code):
    messages = cell("create", 'text(await tools.exec_command({cmd:"gh pr create"}));')
    messages[-1]["payload"]["output"] = [
        {
            "type": "input_text",
            "text": f"Script completed\nProcess exited with code {wrapper_code}\nOutput:\n",
        },
        {"type": "input_text", "text": json.dumps(result(PR_URL))},
    ]
    signals = extract_signals_codex(messages)
    assert signals["error_count"] == (wrapper_code != 0)
    assert signals["prs_submitted"] == (["PR #42"] if wrapper_code == 0 else [])


def test_later_stdin_in_same_cell_cannot_resurrect_a_creation_session():
    messages = (
        create()
        + cell(
            "input",
            poll() + poll("gh pr view 99\n"),
            result("", code=None, session=123),
            result("", code=None, session=123),
        )
        + cell("finish", poll(), result(OTHER_URL))
    )
    assert extract_signals_codex(messages)["prs_submitted"] == []


def test_create_and_completion_poll_in_same_cell_keep_creation_ownership():
    messages = cell(
        "create-and-poll",
        'text(await tools.exec_command({cmd:"gh pr create"}));' + poll(),
        result("", code=None, session=123),
        result(PR_URL),
    )
    assert extract_signals_codex(messages)["prs_submitted"] == ["PR #42"]


def test_finished_poll_keeps_credit_when_the_same_cell_later_sends_stdin():
    messages = create() + cell(
        "poll-then-input",
        poll() + poll("q\n"),
        result(PR_URL),
        result("", code=None, session=123),
    )
    signals = extract_signals_codex(messages)
    assert signals["prs_submitted"] == ["PR #42"]
    assert PR_URL in signals["deliverables"]
