import json
from pathlib import Path

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.prompt_cli import prompt_report
from gptme_sessions.reasoning_cli import analyze


def write(path: Path, *rows: dict) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_provenance_beats_appearance_and_paste(tmp_path: Path):
    def user(text, **extra):
        return {"type": "user", "message": {"content": text}, **extra}

    f = write(
        tmp_path / "cc.jsonl",
        user("Please check the tests?", turnOrigin="scheduled"),
        user("hello", isMeta=True),
        user("yes", promptSource="sdk"),
        user("<task-notification>report", turnOrigin="human"),
        user(
            "please verify <pasted_content id='1'>hidden example</pasted_content> now",
            origin={"kind": "human"},
        ),
        user("typed", promptSource="typed"),
        user("Unmarked?"),
        user([{"type": "tool_result", "content": "not a prompt"}]),
    )
    out = prompt_report((f, f))
    assert out["files"] == 1 and out["excluded"] == {
        "duplicate_files": 1,
        "injected": 3,
        "automation": 1,
        "tool_result": 1,
    }
    human, likely, unknown = out["groups"]
    assert human["source"] == "human" and human["words"] == 3 and human["pasted_words"] == 2
    assert human["style_cues"] == {"checks": 1}
    assert likely["source"] == "likely" and unknown["source"] == "unknown"
    assert "hidden" not in json.dumps(out)


def test_codex_forks_and_delegation(tmp_path: Path):
    meta = {"type": "session_meta", "payload": {"originator": "codex-tui", "source": "cli"}}

    def user(provenance):
        return {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": "human text",
                "internal_chat_message_metadata_passthrough": {
                    "content_item_metadata": [{"provenance": {"type": provenance}}]
                },
            },
        }

    def call(message):
        return {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "spawn_agent",
                "arguments": json.dumps({"message": message}),
            },
        }

    root = write(
        tmp_path / "root.jsonl",
        meta,
        user("harness"),
        user("user"),
        {"type": "turn_context", "payload": {"model": "parent"}},
        call("Only check tests and report"),
        call("A" * 128),
    )
    child = write(
        tmp_path / "child.jsonl",
        {"type": "session_meta", "payload": {"parent_thread_id": "root"}},
        meta,
        user("user"),
        call("copied"),
    )
    out = prompt_report((child, root))
    assert out["excluded"] == {"child_files": 1, "injected": 1}
    delegated, opaque, human = out["groups"]
    assert delegated["parent_model"] == "parent" and delegated["words"] == 5
    assert delegated["style_cues"] == {"checks": 1, "constraints": 1, "return_format": 1}
    assert opaque["source"] == "delegated_opaque" and opaque["words"] is None
    assert human["count"] == 1 and human["source"] == "human"
    assert analyze([child])["child_files"] == 1
    assert analyze([child], harness="codex")["child_files"] == 1
    assert analyze([child], harness="gptme")["harness_filtered"] == 1


def test_cli_answer_focus_and_uncertain_input(tmp_path: Path):
    def ts(s):
        return f"2026-03-01T10:01:{s:02d}Z"

    path = write(
        tmp_path / "session.jsonl",
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Run tests?"}]}},
        {"type": "user", "timestamp": ts(0), "turnOrigin": "human", "message": {"content": "yes"}},
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "a",
                        "name": "AskUserQuestion",
                        "input": {"questions": [{"question": "Which git branch?"}]},
                    }
                ]
            },
        },
        {
            "type": "user",
            "timestamp": ts(10),
            "turnOrigin": "human",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "a", "content": "answer"}]
            },
        },
        {"type": "user", "timestamp": ts(20), "message": {"content": "maybe"}},
    )
    aw = tmp_path / "export.json"
    aw.write_text(
        json.dumps(
            {
                "buckets": {
                    k: {
                        "type": k,
                        "hostname": "host",
                        "events": [
                            {
                                "timestamp": "2026-03-01T10:00:00Z",
                                "duration": 120,
                                "data": {"status": "not-afk", "app": "kitty"},
                            }
                        ],
                    }
                    for k in ("currentwindow", "afkstatus")
                }
            }
        )
    )
    res = CliRunner().invoke(cli, ["prompts", str(path), "--aw", str(aw), "--json"])
    assert res.exit_code == 0 and "maybe" not in res.output
    output = json.loads(res.output)
    assert output["activity"]["terminal_seconds_in_preceding_minute_union"] == 70
    assert output["reply_activity"]["at_submission"] == {"active-terminal": 2}
    human, reply, unknown = output["groups"]
    assert human["preceding_question_topic_words"] == {"tests": 2}
    assert reply["source"] == "reply" and reply["words"] is None
    assert unknown["source"] == "unknown" and unknown["at_submission"] == {"active-terminal": 1}


def test_monthly_design_cues_use_input_time_and_separate_authors(tmp_path: Path):
    def row(stamp, text, **extra):
        return dict(type="user", timestamp=stamp, message={"content": text}, **extra)

    f = write(
        tmp_path / "cc.jsonl",
        row(
            "2026-03-01T00:30:00+01:00", "Reuse the existing helper. Reuse it!", turnOrigin="human"
        ),
        row(
            "2026-03-01T00:00:00Z",
            "Does it belong in core? Remove the old version.",
            turnOrigin="human",
        ),
        row("2026-03-02T00:00:00Z", "Search previous work before a rewrite.", turnOrigin="human"),
        row(None, "Refactor this.", turnOrigin="human"),
        row("2026-02-01T10:00:00Z", "Consolidate.", promptSource="typed"),
        row("2026-02-02T10:00:00Z", "Rewrite!", promptSource="sdk"),
    )
    out = prompt_report((f, f), monthly=True)
    human, likely = out["groups"]
    assert human["design_cues"] == {
        "prior_work": 2,
        "reuse": 1,
        "placement": 1,
        "retirement": 1,
        "redesign": 2,
    }
    feb, mar, missing = human["monthly"]
    assert feb["month"] == "2026-02" and feb["count"] == 1
    assert feb["files"] == mar["files"] == 1
    assert mar["month"] == "2026-03" and mar["count"] == 2
    assert missing["month"] == "undated" and missing["count"] == 1
    assert sum(m["words"] for m in human["monthly"]) == human["words"]
    assert likely["monthly"][0]["design_cues"] == {"reuse": 1}
    assert "monthly" not in prompt_report((f,))["groups"][0]
    result = CliRunner().invoke(cli, ["prompts", "--monthly", str(f)])
    assert result.exit_code == 0 and "2026-03 · 2 inputs" in result.output


def test_followup_cues_and_intervening_tools(tmp_path: Path):
    def ask(content):
        return {"type": "assistant", "message": {"content": content}}

    def user(text):
        return {"type": "user", "turnOrigin": "human", "message": {"content": text}}

    f = write(
        tmp_path / "cc.jsonl",
        ask("Tests passed. Should I commit and push?"),
        user("Yes!"),
        ask("Should I commit or clean up the old path?"),
        user("Reuse the existing helper."),
        ask("Should I proceed?"),
        ask([{"type": "tool_use", "name": "Read", "input": {}}]),
        user("go ahead"),
        ask("Should I proceed?"),
        user("yes <pasted_content>more</pasted_content>"),
        ask("<think>Which branch?"),
        user("yes"),
    )
    group = prompt_report((f,))["groups"][0]
    assert group["following_questions"] == 3
    assert group["question_followups"] == {
        "delivery": {
            "count": 2,
            "words": 5,
            "bare_assent": 1,
            "design_cues": {"prior_work": 1, "reuse": 1},
        },
        "migration": {
            "count": 1,
            "words": 4,
            "bare_assent": 0,
            "design_cues": {"prior_work": 1, "reuse": 1},
        },
        "continue": {"count": 1, "words": 1, "bare_assent": 0, "design_cues": {}},
    }
    result = CliRunner().invoke(cli, ["prompts", str(f)])
    assert result.exit_code == 0 and "delivery · 2 follow-ups" in result.output


def test_async_question_does_not_capture_ordinary_prompt(tmp_path: Path):
    def item(**payload):
        return {"type": "response_item", "payload": payload}

    f = write(
        tmp_path / "codex.jsonl",
        {"type": "session_meta", "payload": {"source": "cli", "originator": "codex-tui"}},
        item(
            type="function_call",
            name="request_user_input_async",
            arguments=json.dumps({"questions": [{"title": "Should I commit?"}]}),
        ),
        item(type="message", role="user", content="one more thing"),
        item(type="message", role="assistant", content="Would you prefer a different color?"),
        item(
            type="message",
            role="user",
            content=(
                '<send_user_message_question_reply>\n[{"question":"Should I commit?","answer":"remove it"}]'
                "\n</send_user_message_question_reply>"
            ),
        ),
    )
    likely, reply = prompt_report((f,))["groups"]
    assert likely["question_followups"] == {}
    assert reply["question_followups"] == {
        "delivery": {"count": 1, "words": None, "bare_assent": 0, "design_cues": {}}
    }


def test_harness_filter_precedes_child_and_exclusion_counts(tmp_path: Path):
    meta = {"type": "session_meta", "payload": {"originator": "codex-tui", "source": "cli"}}
    codex = write(
        tmp_path / "codex.jsonl",
        meta,
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": "question"},
        },
        {"type": "response_item", "payload": {"type": "reasoning", "summary": []}},
    )
    child = write(
        tmp_path / "child.jsonl",
        {"type": "session_meta", "payload": {**meta["payload"], "parent_thread_id": "root"}},
    )
    cc = write(
        tmp_path / "cc.jsonl",
        {"type": "user", "isMeta": True, "message": {"content": "injected"}},
        {"type": "assistant", "message": {"model": "A", "content": "output"}},
    )
    paths = (cc, child, codex, cc)
    only_codex = prompt_report(paths, harness="codex")
    assert only_codex["files"] == 1
    assert only_codex["excluded"] == {"child_files": 1, "harness_filtered": 1, "duplicate_files": 1}
    only_cc = prompt_report(paths, harness="claude-code")
    assert only_cc["files"] == 1 and not only_cc["groups"]
    assert only_cc["excluded"] == {"injected": 1, "harness_filtered": 2, "duplicate_files": 1}
    result = analyze(paths, harness="claude-code")
    assert result["files"] == 1 and result["harness_filtered"] == 2
    assert result["child_files"] == result["skipped"] == 0
    assert analyze(paths, harness="codex")["child_files"] == 1
    assert analyze(paths, model="missing")["model_filtered"] == 2


def test_interleaved_claude_child_rows_do_not_change_parent_state(tmp_path: Path):
    def parent(key, block):
        return {
            "type": "assistant",
            "message": {
                "model": "parent",
                "id": key,
                "usage": {"output_tokens_details": {"thinking_tokens": 12}},
                "content": [block],
            },
        }

    child = {
        "type": "assistant",
        "agentId": "child",
        "message": {
            "model": "other",
            "content": [
                {"type": "thinking", "thinking": "unrelated"},
                {"type": "tool_use", "name": "Task", "input": {"prompt": "nested work"}},
            ],
        },
    }
    failure = {
        "type": "user",
        "isSidechain": True,
        "message": {"content": [{"type": "tool_result", "is_error": True}]},
    }
    f = write(
        tmp_path / "cc.jsonl",
        failure,
        parent("r", {"type": "thinking", "thinking": "Plan"}),
        child,
        failure,
        parent("r", {"type": "text", "text": "Proceed?"}),
        child,
        {"type": "user", "turnOrigin": "human", "message": {"content": "yes"}},
    )
    (group,) = analyze([f])["groups"]
    assert group["model"] == "parent" and group["units"] == 1
    assert group["reported_tokens"] == 12 and group["visible"]["words"] == 1
    assert not group["after_tool"]
    (inputs,) = prompt_report((f,))["groups"]
    assert inputs["source"] == "human" and inputs["following_questions"] == 1
    child_file = write(tmp_path / "child.jsonl", {"type": "summary"}, child, failure)
    assert analyze([child_file])["child_files"] == 1


def test_unknown_structured_answers_never_become_prose(tmp_path: Path):
    def row(content, **extra):
        return {
            "type": "response_item",
            "payload": {"type": "message", "role": "user", "content": content, **extra},
        }

    structured = '<send_user_message_question_reply>[{"question":"Should I commit?","answer":"sensitiveword"}]</send_user_message_question_reply>'
    meta = {
        "content_item_metadata": [{"provenance": {"type": kind}} for kind in ("user", "harness")]
    }
    path = write(
        tmp_path / "codex.jsonl",
        {"type": "session_meta", "payload": {"originator": "codex-tui", "source": "cli"}},
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "request_user_input_async",
                "arguments": json.dumps({"questions": [{"title": "Should I remove it?"}]}),
            },
        },
        row(structured, internal_chat_message_metadata_passthrough=meta),
        row("<send_user_message_question_reply>[]</send_user_message_question_reply>"),
    )
    out = prompt_report((path,), examples=5, terms=5)
    reply, unknown = out["groups"]
    assert reply["following_questions"] == 0
    assert unknown["source"] == "unknown" and unknown["evidence"] == {"structured_mixed": 1}
    assert unknown["words"] is None and unknown["following_questions"] == 1
    assert "sensitiveword" not in json.dumps(out)
    path = write(
        tmp_path / "noninteractive.jsonl",
        {"type": "session_meta", "payload": {"originator": "codex_exec", "source": "exec"}},
        row(structured),
    )
    out = prompt_report((path,), examples=5, terms=5)
    assert out["groups"][0]["evidence"] == {"structured_noninteractive": 1}
    assert "sensitiveword" not in json.dumps(out)


def test_unmarked_claude_answer_never_earns_human_attention(tmp_path: Path):
    path = write(
        tmp_path / "cc.jsonl",
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "a",
                        "name": "AskUserQuestion",
                        "input": {"questions": [{"question": "Should I proceed?"}]},
                    }
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-01-01T10:00:04Z",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "a", "content": "sensitiveword"}]
            },
        },
    )
    aw = tmp_path / "aw.json"
    aw.write_text(
        json.dumps(
            {
                "buckets": {
                    kind: {
                        "hostname": "host",
                        "type": kind,
                        "events": [
                            {
                                "timestamp": "2026-01-01T10:00:00Z",
                                "duration": 30,
                                "data": {"status": "not-afk", "app": "kitty"},
                            }
                        ],
                    }
                    for kind in ("afkstatus", "currentwindow")
                }
            }
        )
    )
    out = prompt_report((path,), aw_file=aw, examples=2)
    (group,) = out["groups"]
    assert group["source"] == "unknown" and group["following_questions"] == 1
    assert group["at_submission"] == {"active-terminal": 1}
    assert out["activity"]["at_submission"] == out["reply_activity"]["at_submission"] == {}
    assert "sensitiveword" not in json.dumps(out)


def test_gptme_offset_free_month_and_activity(tmp_path: Path):
    path = write(
        tmp_path / "conversation.jsonl",
        {"role": "user", "content": "check this", "timestamp": "2026-03-01T00:15:00.123"},
    )
    aw = tmp_path / "aw.json"
    aw.write_text(
        json.dumps(
            {
                "buckets": {
                    kind: {
                        "type": kind,
                        "hostname": "device",
                        "events": [
                            {"timestamp": "2026-02-28T23:14:00Z", "duration": 120, "data": data}
                        ],
                    }
                    for kind, data in [
                        ("afkstatus", {"status": "not-afk"}),
                        ("currentwindow", {"app": "kitty"}),
                    ]
                }
            }
        )
    )
    (group,) = prompt_report((path,), monthly=True, aw_file=aw)["groups"]
    assert group["monthly"][0]["month"] == "2026-03"
    assert group["at_submission"] == {"unknown": 1}
    args = ["prompts", str(path), "--monthly", "--aw", str(aw), "--json", "--naive-timezone"]
    res = CliRunner().invoke(cli, [*args, "Europe/Paris"])
    assert res.exit_code == 0, res.output
    report = json.loads(res.output)
    (group,) = report["groups"]
    assert group["monthly"][0]["month"] == "2026-02"
    assert group["at_submission"] == {"active-terminal": 1}
    assert report["activity"]["at_submission"] == {}
    assert CliRunner().invoke(cli, [*args, "No/SuchZone"]).exit_code == 1


def test_input_timezone_keeps_explicit_offsets_and_skips_clock_changes():
    from zoneinfo import ZoneInfo

    from gptme_sessions.prompt_cli import _apply_zone, _time
    from gptme_sessions.prompts import Prompt

    zone = ZoneInfo("Europe/Paris")
    for ts in ("2026-03-29T02:15:00", "2026-10-25T02:15:00", "bad"):
        p = Prompt("gptme", "unknown", "example", ts)
        _apply_zone(p, zone)
        assert _time(p) is None
    p = Prompt("gptme", "unknown", "example", "2026-03-01T04:00:00+05:00")
    _apply_zone(p, zone)
    assert _time(p).isoformat() == "2026-02-28T23:00:00+00:00"
