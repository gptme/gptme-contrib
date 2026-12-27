"""One call, two legs: tool calls, subagent logs and session briefs per leg.

The combined resumed-leg check for gptme-contrib#3221. Each leg runs the real
bootstrap -> bridge -> call-end path and its archive record must keep its own
``tool_calls`` (placed between the right speech turns), its own subagent log
name and its own ``session`` block, while ``recent/`` and the turn consumers
keep their old shape.
"""

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

from gptme_voice.realtime.server import (
    TranscriptTurn,
    VoiceServer,
    _append_transcript_turn,
)
from gptme_voice.realtime.session_brief import text_sha256
from gptme_voice.realtime.tool_bridge import GptmeToolBridge, ToolResult

CALLER = "+46700000031"


def _ts(value: object) -> datetime:
    return datetime.fromisoformat(str(value))


async def _run_leg(
    server: VoiceServer,
    *,
    question: str,
    answer: str,
    task: str,
) -> tuple[GptmeToolBridge, list[TranscriptTurn], str]:
    """Run one leg: speech, subagent dispatch, status poll, hangup, call end."""
    bootstrap = await server._build_session_bootstrap(caller_id=CALLER)
    config = server._build_session_config(
        bootstrap.instructions,
        bootstrap.initial_response_instructions,
        context_sources=bootstrap.context_sources,
    )
    bridge = GptmeToolBridge(
        workspace=str(server.workspace),
        call_group_id=server._start_bridge_call_group(CALLER),
    )
    server._seed_bridge_from_prior_leg(bridge, CALLER)
    # The real dispatch path, with only the gptme subprocess stubbed. Like the
    # real runner it reports spawn/completion, so the leg archives timings.
    log_names: list[str] = []

    async def execute(task, **kwargs):
        log_names.append(kwargs["log_name"])
        kwargs["on_started"](time.monotonic())
        kwargs["on_completed"](0, time.monotonic())
        return ToolResult(success=True, output="done")

    bridge._execute = execute
    bridge.on_hangup = AsyncMock()

    transcript: list[TranscriptTurn] = []
    _append_transcript_turn(transcript, "user", question, item_id=f"u-{task}")
    receipt = await bridge.handle_function_call(
        "subagent", {"task": task}, call_id=f"call-{task}-1"
    )
    await bridge._pending_tasks[receipt["task_id"]].task
    status = await bridge.handle_function_call(
        "subagent_status", {}, call_id=f"call-{task}-2"
    )
    _append_transcript_turn(
        transcript,
        "assistant",
        answer,
        item_id=f"a-{task}",
        allow_continuation=False,
    )
    await bridge.handle_function_call(
        "hangup", {"reason": "done"}, call_id=f"call-{task}-3"
    )

    await server._on_call_end(
        caller_id=CALLER,
        source="twilio",
        transcript=list(transcript),
        metadata={"call_sid": f"CA-{task}"},
        tool_bridge=bridge,
        session_config=config,
    )
    assert isinstance(status, dict)
    assert log_names == [bridge.subagent_log_name(receipt["task_id"])]
    return bridge, transcript, config.effective_instructions


def _archives(state_dir: Path) -> dict[str, dict]:
    """Archived legs keyed by call sid: back-to-back legs can share ended_at."""
    records = [json.loads(p.read_text()) for p in (state_dir / "archive").glob("*")]
    by_sid = {r["metadata"]["call_sid"]: r for r in records}
    assert len(by_sid) == len(records)
    return by_sid


def test_resumed_leg_keeps_each_legs_tool_calls_logs_and_session(tmp_path) -> None:
    async def scenario() -> None:
        server = VoiceServer(workspace=str(tmp_path))
        server.state_dir = tmp_path / "state"
        server.post_call_command = None
        server.resume_window_seconds = 300

        first_bridge, first_turns, first_instructions = await _run_leg(
            server,
            question="What shipped today?",
            answer="Checking the journal now.",
            task="summarise today's journal",
        )
        second_bridge, second_turns, second_instructions = await _run_leg(
            server,
            question="And what is next?",
            answer="Looking at the queue.",
            task="list the next queued task",
        )

        archives = _archives(server.state_dir)
        assert len(archives) == 2
        first = archives["CA-summarise today's journal"]
        second = archives["CA-list the next queued task"]

        # Both legs belong to one logical call.
        assert first["call_group_id"] == second["call_group_id"]
        assert first_bridge.call_group_id == second_bridge.call_group_id

        # Each leg archives only its own three tool calls, in dispatch order.
        for record, task in (
            (first, "summarise today's journal"),
            (second, "list the next queued task"),
        ):
            calls = record["tool_calls"]
            assert [c["name"] for c in calls] == [
                "subagent",
                "subagent_status",
                "hangup",
            ]
            assert [c["call_id"] for c in calls] == [
                f"call-{task}-1",
                f"call-{task}-2",
                f"call-{task}-3",
            ]
            assert all(c["status"] == "ok" for c in calls)
            assert json.loads(calls[0]["arguments"]) == {"task": task}

            # Tool activity falls between the right speech turns.
            user_turn, assistant_turn = record["transcript"]
            assert _ts(user_turn["at"]) <= _ts(calls[0]["at"])
            assert _ts(calls[1]["at"]) <= _ts(assistant_turn["at"])
            assert _ts(assistant_turn["at"]) <= _ts(calls[2]["at"])

        # The resumed leg's task counter restarts, but its log name must not
        # collide with the first leg's gptme conversation.
        first_dispatch = first["tool_calls"][0]
        second_dispatch = second["tool_calls"][0]
        assert first_dispatch["task_id"] == second_dispatch["task_id"]
        assert first_dispatch["log"] != second_dispatch["log"]
        for bridge, dispatch in (
            (first_bridge, first_dispatch),
            (second_bridge, second_dispatch),
        ):
            # The recorded name is the gptme --name the subprocess got.
            assert dispatch["log"] == bridge.subagent_log_name(dispatch["task_id"])
        # voice-<group hash>-<leg id>-<task id>: same group, different leg.
        first_parts = first_dispatch["log"].split("-", 3)
        second_parts = second_dispatch["log"].split("-", 3)
        assert first_parts[:2] == second_parts[:2]
        assert first_parts[2] != second_parts[2]

        # The resumed leg's status poll reports the prior leg's task too.
        second_status = json.loads(second["tool_calls"][1]["result"])
        prior = [
            item
            for item in second_status["recent_completions"]
            if item.get("source") == "prior_leg"
        ]
        assert [item["task"] for item in prior] == ["summarise today's journal"]
        assert first["subagent_timings"][0]["task_id"] == first_dispatch["task_id"]

        # Each leg's session block snapshots the exact instructions it got.
        assert "prior_leg" not in first["session"]["context_sources"]
        assert "prior_leg" in second["session"]["context_sources"]
        assert "What shipped today?" in second_instructions
        for record, instructions in (
            (first, first_instructions),
            (second, second_instructions),
        ):
            session = record["session"]
            assert session["instructions_sha256"] == text_sha256(instructions)
            brief = server.state_dir / session["brief"]
            assert brief.read_text(encoding="utf-8") == instructions
        assert first["session"]["brief"] != second["session"]["brief"]

        # recent/ holds the resumed leg, linked to both archived legs.
        recent = server._load_recent_call(CALLER)
        assert recent is not None
        assert recent.tool_calls == second["tool_calls"]
        assert recent.session == second["session"]
        assert recent.call_group_id == second["call_group_id"]
        assert len(recent.archive_record_paths) == 2
        linked = [
            json.loads(Path(p).read_text(encoding="utf-8"))
            for p in recent.archive_record_paths
        ]
        assert [r["tool_calls"] for r in linked] == [
            first["tool_calls"],
            second["tool_calls"],
        ]

        # Turn consumers see the old turn shape: speech only, no tool items.
        assert recent.transcript == second_turns
        for record, turns in ((first, first_turns), (second, second_turns)):
            assert [(t["role"], t["text"]) for t in record["transcript"]] == [
                (t.role, t.text) for t in turns
            ]
            for item in record["transcript"]:
                assert set(item) <= {"item_id", "role", "text", "at"}

    asyncio.run(scenario())
