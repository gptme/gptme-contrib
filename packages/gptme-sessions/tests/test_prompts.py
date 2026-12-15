import json
from pathlib import Path

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.prompt_cli import prompt_report
from gptme_sessions.reasoning_cli import analyze


def write(path: Path, *rows: dict) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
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
