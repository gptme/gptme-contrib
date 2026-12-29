"""Per-tool comparison keeps wrapper calls separate from static nested sites."""

import pytest

from gptme_session_records.tool_breakdown import extract_tool_breakdown


def codex_call(name, source=None, call_id="call-1"):
    payload = {"type": "function_call", "name": name, "call_id": call_id}
    if source is not None:
        payload.update(type="custom_tool_call", input=source)
    return {"type": "response_item", "payload": payload}


def test_codex_code_mode_calls_are_separate_from_wrappers():
    records = [
        codex_call(
            "functions.exec",
            'await tools.exec_command({cmd: "ls"});'
            "await Promise.all([tools.write_stdin({session_id: 1}),"
            'tools.view_image({path: "plot.png"})]);',
        ),
        codex_call("collaboration.spawn_agent", call_id="call-2"),
        codex_call("functions.view_image", call_id="call-3"),
        {"type": "response_item", "payload": {"type": "function_call_output"}},
    ]
    report = extract_tool_breakdown(records, "codex")
    assert report["tool_calls"] == {"exec": 1, "spawn_agent": 1, "view_image": 1}
    assert report["nested_tool_calls"] == {"exec_command": 1, "write_stdin": 1, "view_image": 1}
    assert report["subagent_spawns"] == 1
    assert report["image_views"] == 2


def test_nested_calls_are_static_sites_not_loop_iterations():
    report = extract_tool_breakdown(
        [codex_call("exec", "for (let i=0; i<10; i++) await tools.exec_command({cmd:'ls'});")],
        "codex",
    )
    assert report["nested_tool_calls"] == {"exec_command": 1}


def test_quoted_and_commented_examples_are_not_nested_calls():
    source = r"""
        // tools.fake_a()
        /* tools.fake_b() */
        const a = "tools.fake_c()";
        const b = 'tools.fake_d()';
        const c = `tools.fake_e()`;
        const d = /tools.fake_f\(\)/;
        const e = /[/*]tools.fake_g()[/]/g;
        const f = value => /tools.fake_i()/.test(value);
        await tools /* a comment */ . exec_command /* b */ ({cmd: "ls"});
        const fn = tools.write_stdin;
        await object.tools.fake_h();
    """
    report = extract_tool_breakdown([codex_call("exec", source)], "codex")
    assert report["nested_tool_calls"] == {"exec_command": 1}


def test_regex_literal_after_an_arrow_or_comparison_is_not_code():
    source = r"""
        const ok = items.filter(v => /tools.fake_a()/.test(v));
        const gt = a > /tools.fake_b()/.test(b);
        await tools.exec_command({cmd: "ls"});
    """
    report = extract_tool_breakdown([codex_call("exec", source)], "codex")
    assert report["nested_tool_calls"] == {"exec_command": 1}


def test_template_interpolations_count_their_code_only():
    source = '`tools.fake_a() ${await tools.exec_command({cmd: "ls"})}`;'
    report = extract_tool_breakdown([codex_call("exec", source)], "codex")
    assert report["nested_tool_calls"] == {"exec_command": 1}


def test_codex_duplicate_call_ids_are_counted_once():
    call = codex_call("exec", "tools.spawn_agent({}); tools.view_image({});")
    report = extract_tool_breakdown([call, call], "codex")
    assert report["tool_calls"] == {"exec": 1}
    assert report["nested_tool_calls"] == {"spawn_agent": 1, "view_image": 1}
    assert report["subagent_spawns"] == report["image_views"] == 1


@pytest.mark.parametrize("source", [None, 42, {}, "await tools.exec_command({cmd: 'unfinished"])
def test_malformed_or_partial_input_does_not_crash(source):
    call = codex_call("exec", "")
    call["payload"]["input"] = source
    report = extract_tool_breakdown([call, {"type": "response_item", "payload": None}], "codex")
    assert report["tool_calls"] == {"exec": 1}


def test_compactions_use_only_explicit_event_markers():
    records = [
        {"type": "compacted", "replacement_history": [codex_call("exec", "tools.fake()")]},
        {"type": "event_msg", "payload": {"type": "context_compacted"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "compacted"}},
    ]
    report = extract_tool_breakdown(records, "codex")
    assert report["compactions"] == 1  # both records describe the same compaction
    assert not report["tool_calls"]
    assert extract_tool_breakdown(records[1:], "codex")["compactions"] == 1


def test_cc_native_calls_deduplicate_repeated_stream_records():
    call = {"type": "tool_use", "name": "Agent", "id": "a", "input": {}}
    records = [
        {"type": "assistant", "message": {"content": [call]}},
        {"type": "assistant", "message": {"content": [call]}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "id": "b",
                        "input": {"file_path": "chart.PNG"},
                    },
                    {
                        "type": "tool_use",
                        "name": "Read",
                        "id": "c",
                        "input": {"file_path": "notes.md"},
                    },
                ]
            },
        },
        {"type": "system", "subtype": "compact_boundary"},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a"}]}},
    ]
    report = extract_tool_breakdown(records, "claude-code")
    assert report["tool_calls"] == {"Agent": 1, "Read": 2}
    assert report["subagent_spawns"] == report["image_views"] == report["compactions"] == 1


def test_gptme_uses_the_existing_fence_and_call_parsers():
    records = [
        {"role": "assistant", "content": '@shell(c1): {"command": "ls"}'},
        {"role": "system", "content": "@shell(c1): example"},
        # The tool format runs fenced blocks too.
        {"role": "assistant", "content": "```shell\npwd\n```"},
    ]
    assert extract_tool_breakdown(records, "gptme")["tool_calls"] == {"shell": 2}
    assert extract_tool_breakdown(
        [{"role": "assistant", "content": "```shell\nls\n```\n```save a.py\nx=1\n```"}],
        "gptme",
    )["tool_calls"] == {"shell": 1, "save": 1}


def test_gptme_fenced_image_reads_are_counted():
    content = "```read shot.png\n```\n```read notes.md\n```"
    report = extract_tool_breakdown([{"role": "assistant", "content": content}], "gptme")
    assert report["tool_calls"] == {"read": 2}
    assert report["image_views"] == 1


def test_unknown_harness_and_bad_shapes_have_no_observed_calls():
    report = extract_tool_breakdown([{}, {"type": "assistant", "message": None}], "unknown")
    assert report == {
        "tool_calls": {},
        "nested_tool_calls": {},
        "subagent_spawns": 0,
        "compactions": 0,
        "image_views": 0,
    }
