"""One set of synthetic turns projected through all three public views."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.prompt_cli import prompt_report
from gptme_sessions.reasoning_cli import analyze
from gptme_sessions.transcript import read_transcript

STAMP = "2026-03-01T10:00:00Z"


def write(path: Path, rows: list[dict]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def fixture(harness: str) -> list[dict]:
    blocks = [
        {"type": "thinking", "thinking": "Check first", "signature": "excluded"},
        {"type": "redacted_thinking", "data": "excluded"},
        {"type": "text", "text": "Ready?"},
    ]
    if harness == "claude-code":
        ask = {"type": "user", "uuid": "u", "message": {"content": "Go"}}
        return [
            {
                "type": "assistant",
                "isSidechain": True,
                "message": {"content": blocks, "model": "excluded"},
            },
            {
                "type": "user",
                "isMeta": True,
                "message": {"content": [{"type": "text", "text": "context"}]},
            },
            ask,
            ask,
            {"type": "assistant", "uuid": "a", "message": {"model": "A", "content": blocks}},
            {"type": "user", "message": {"content": "Yes"}},
        ]
    if harness == "codex":
        return [
            {"type": "session_meta", "payload": {"originator": "codex-tui", "source": "cli"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Go"}},
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": "Go"},
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "reasoning",
                    "encrypted_content": "excluded",
                    "summary": [{"type": "summary_text", "text": "Check first"}],
                },
            },
            {"type": "event_msg", "payload": {"type": "agent_reasoning", "text": "excluded"}},
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "assistant", "content": "Ready?"},
            },
            {
                "type": "response_item",
                "payload": {"type": "message", "role": "user", "content": "Yes"},
            },
        ]
    if harness == "gptme":
        return [
            {"role": "user", "content": "Go"},
            {
                "role": "assistant",
                "content": "<think>@shell(x): {}\nexcluded</think>Ready?",
                "metadata": {"reasoning_content": "Check first"},
            },
            {"role": "user", "content": "Yes"},
        ]
    if harness == "pi":

        def step(i, parent, role, content):
            return {
                "type": "message",
                "id": i,
                "timestamp": STAMP,
                "parentId": parent,
                "message": {"role": role, "content": content},
            }

        return [
            {"type": "session", "version": 3, "id": "p", "cwd": "/work", "timestamp": STAMP},
            step("1", None, "user", "Go"),
            step("2", "1", "assistant", blocks),
            step("3", "2", "user", "excluded"),
            step("4", "1", "assistant", blocks),
            step("5", "4", "user", "Yes"),
        ]
    return [
        {
            "type": "USER_INPUT",
            "source": "USER",
            "step_index": 0,
            "created_at": STAMP,
            "content": "Go",
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "step_index": 1,
            "created_at": STAMP,
            "content": "Ready?",
            "thinking": "Check first",
        },
        {
            "type": "USER_INPUT",
            "source": "USER",
            "step_index": 2,
            "created_at": STAMP,
            "content": "Yes",
        },
    ]


@pytest.mark.parametrize("harness", ["claude-code", "codex", "pi", "agy", "gptme"])
def test_same_turns_in_all_views(tmp_path: Path, harness: str):
    f = write(tmp_path / "conversation.jsonl", fixture(harness))
    target = tmp_path if harness == "gptme" else f
    result = CliRunner().invoke(cli, ["transcript", str(target), "--include-reasoning", "--json"])
    assert result.exit_code == 0, result.output
    transcript = json.loads(result.output)
    assert transcript["harness"] == harness
    messages = transcript["messages"]
    assert "excluded" not in json.dumps(messages)
    assert [m["content"] for m in messages if m["role"] == "user"] == ["Go", "Yes"]
    assert [m["content"] for m in messages if m.get("is_reasoning")] == ["Check first"]
    assert [
        m["content"] for m in messages if m["role"] == "assistant" and not m.get("is_reasoning")
    ] == ["Ready?"]
    if harness != "agy":
        assert "Check first" not in read_transcript(target).to_json()
    (prompts,) = prompt_report((target,))["groups"]
    assert (
        prompts["harness"] == harness
        and prompts["count"] == 2
        and prompts["following_questions"] == 1
    )
    (group,) = analyze([target])["groups"]
    assert group["harness"] == harness and group["units"] == 1
    assert group["visible"]["words"] == 2
    assert group["source"] == ("summary" if harness == "codex" else "thinking")


def test_explicit_child_read_survives_aggregate_exclusion(tmp_path: Path):
    path = write(tmp_path / "child.jsonl", fixture("claude-code")[:1])
    assert read_transcript(path).messages[0].content == "Ready?"
    assert analyze([path])["child_files"] == 1
    assert prompt_report((path,))["excluded"] == {"child_files": 1}


def test_codex_event_only_messages(tmp_path: Path):
    path = write(
        tmp_path / "session.jsonl",
        [
            fixture("codex")[0],
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Go"}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "Ready?"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Go"}},
        ],
    )
    assert [m.content for m in read_transcript(path).messages] == ["Go", "Ready?", "Go"]
    assert prompt_report((path,))["groups"][0]["following_questions"] == 1


def test_wrapper_has_no_invented_reasoning(tmp_path: Path):
    path = write(
        tmp_path / "wrapper.jsonl",
        [
            {"type": "session_meta", "harness": "agy", "session_id": "w"},
            {"type": "user", "content": "Go", "recorded_at": STAMP},
            {"type": "result", "response": "Done", "recorded_at": STAMP},
        ],
    )
    assert [m.content for m in read_transcript(path).messages] == ["Go", "Done"]
    assert prompt_report((path,))["groups"][0]["source"] == "unknown"
    assert not analyze([path])["groups"]


@pytest.mark.parametrize("closing", ["", "</think>"])
def test_reasoning_only_turn_keeps_time_usage_and_visible_partial_text(
    tmp_path: Path, closing: str
):
    path = write(
        tmp_path / "conversation.jsonl",
        [
            {
                "role": "assistant",
                "timestamp": STAMP,
                "content": "<think>Partial\n@shell(a): {}<!-- think-sig: excluded -->" + closing,
                "metadata": {"usage": {"reasoning_tokens": 17}},
            }
        ],
    )
    for enabled in (False, True):
        t = read_transcript(path, include_reasoning=enabled)
        (message,) = t.messages
        assert message.is_reasoning and not message.tool_name
        assert message.usage == {"reasoning_tokens": 17} and message.timestamp == t.started_at
        assert ("Partial" in message.content) == enabled
        assert "excluded" not in message.content
    (group,) = analyze([path])["groups"]
    assert group["visible"]["units"] == int(bool(closing))


def test_codex_completed_items_and_legacy_mirrors(tmp_path: Path):
    def completed(kind, text):
        item = {"type": kind, "content": [{"type": "text", "text": text}]}
        return {
            "type": "event_msg",
            "timestamp": STAMP,
            "payload": {"type": "item_completed", "item": item},
        }

    legacy = {
        "type": "event_msg",
        "timestamp": STAMP,
        "payload": {"type": "user_message", "message": "Go"},
    }
    header = {"type": "session_meta", "payload": {"source": "cli"}}
    context = {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "<environment_context>info"}],
        },
    }
    rows = [
        header,
        context,
        completed("UserMessage", "Go"),
        legacy,
        completed("AgentMessage", "Ready?"),
        completed("UserMessage", "Go"),
    ]
    path = write(tmp_path / "session.jsonl", rows)
    view = read_transcript(path)
    assert view.harness == "codex"
    assert [(m.role, m.content) for m in view.messages] == [
        ("system", "<environment_context>info"),
        ("user", "Go"),
        ("assistant", "Ready?"),
        ("user", "Go"),
    ]
    (group,) = prompt_report((path,))["groups"]
    assert group["count"] == 2 and group["following_questions"] == 1

    # Response items, where present, carry the stronger provenance.
    path = write(path, [*rows, fixture("codex")[2]])
    assert [m.content for m in read_transcript(path).messages if m.role == "user"] == ["Go"]
    assert prompt_report((path,))["groups"][0]["count"] == 1


def test_cc_display_only_is_context(tmp_path: Path):
    path = write(
        tmp_path / "cc.jsonl",
        [
            {
                "type": "user",
                "promptSource": "typed",
                "isVisibleInTranscriptOnly": True,
                "message": {"content": "display copy"},
            },
            {"type": "user", "promptSource": "typed", "message": {"content": "Go"}},
        ],
    )
    assert [m.role for m in read_transcript(path).messages] == ["system", "user"]
    assert prompt_report((path,))["groups"][0]["count"] == 1


def test_codex_event_cannot_restore_injected_prompt(tmp_path: Path):
    header, event, message = fixture("codex")[:3]
    message["payload"]["internal_chat_message_metadata_passthrough"] = {
        "content_item_metadata": [{"provenance": {"type": "harness"}}]
    }
    path = write(tmp_path / "session.jsonl", [header, message, event])
    assert [m.role for m in read_transcript(path).messages] == ["system"]
    assert not prompt_report((path,))["groups"]


@pytest.mark.parametrize(
    "record",
    [
        {"type": "available_commands"},
        {"type": "session.start", "data": {"producer": "copilot-agent"}},
    ],
)
def test_file_accounting_when_report_does_not_support_a_harness(tmp_path: Path, record: dict):
    extra = write(tmp_path / "events.jsonl", [record])
    blank = write(tmp_path / "blank.jsonl", [])
    user = write(tmp_path / "user.jsonl", [{"role": "user", "content": "Go"}])
    paths = (extra, extra, blank, tmp_path / "missing.jsonl", user)
    for report in (prompt_report, analyze):
        scoped = report(paths, harness="codex")
        assert scoped["file_exclusions"] == {
            "harness_filtered": 2,
            "duplicate_files": 1,
            "empty_files": 1,
            "unreadable_files": 1,
        }
        result = report(paths)
        assert result["file_exclusions"]["unsupported_files"] == 1
        assert result["files"] + sum(result["file_exclusions"].values()) == len(paths)
    assert analyze(paths)["skipped"] == 4
    assert analyze(paths)["file_exclusions"]["no_observations"] == 1
