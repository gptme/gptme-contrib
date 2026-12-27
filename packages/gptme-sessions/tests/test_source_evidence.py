"""What a harness records about a reply survives reading and ATIF export.

Synthetic records only; shapes follow real Claude Code, Codex, agy, Pi and gptme logs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.atif import session_transcript_to_atif, session_transcript_to_atif_v2
from gptme_sessions.signals import extract_usage_cc, extract_usage_pi, parse_trajectory
from gptme_sessions.transcript import SessionTranscript, read_transcript

TS = "2026-12-26T10:00:00Z"
PI_FIXTURES = Path(__file__).parent / "fixtures" / "pi"


def _read(tmp_path: Path, name: str, rows: list[dict]) -> SessionTranscript:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return read_transcript(path, include_reasoning=True)


def _v2(transcript: SessionTranscript):
    atif = pytest.importorskip("atif")
    doc = session_transcript_to_atif_v2(transcript)
    atif.dumps(doc)
    return doc.trajectories[0]


def _cc(kind: str, **fields) -> dict:
    return {"type": kind, "sessionId": "parent-id", "timestamp": TS, **fields}


def _cc_reply(msg_id: str, *blocks: dict, model: str = "claude-a", thinking: int = 7) -> dict:
    usage = {
        "input_tokens": 2,
        "output_tokens": 20,
        "cache_read_input_tokens": 100,
        "cache_creation_input_tokens": 0,
        "output_tokens_details": {"thinking_tokens": thinking},
    }
    message = {"id": msg_id, "role": "assistant", "model": model, "usage": usage}
    return _cc("assistant", message={**message, "content": list(blocks)})


def _cc_user(content, **fields) -> dict:
    return _cc("user", message={"role": "user", "content": content}, **fields)


def _tool_use(call_id: str) -> dict:
    return {"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": "ls"}}


def _tool_result(call_id: str) -> list[dict]:
    return [{"type": "tool_result", "tool_use_id": call_id, "content": "out"}]


SPLIT_REPLY = [
    _cc_user("go"),
    _cc_reply("m1", {"type": "thinking", "thinking": "hm"}),
    _cc_reply("m1", {"type": "text", "text": "on it"}),
    _cc_reply("m1", _tool_use("t1")),
]


def test_cc_split_reply_counts_reasoning_tokens_and_model_once(tmp_path):
    transcript = _read(tmp_path, "s.jsonl", SPLIT_REPLY)
    assert [m.usage["reasoning_tokens"] for m in transcript.messages if m.usage] == [7]
    assert {m.model for m in transcript.messages if m.role == "assistant"} == {"claude-a"}

    traj = _v2(transcript)
    step = traj.steps[1]
    assert step.model.name == "claude-a"
    assert (step.metrics.input_tokens, step.metrics.reasoning_tokens) == (102, 7)
    # A recorded zero is not an unknown.
    assert step.metrics.cache_write_tokens == 0
    assert traj.trajectory.final_metrics.total_reasoning_tokens == 7
    assert step.actions[0].canonical.type == "shell_command"
    assert step.actions[0].name == "Bash"


def test_cc_ledger_reasoning_tokens_count_a_split_reply_once():
    assert extract_usage_cc(SPLIT_REPLY)["reasoning_tokens"] == 7
    second = _cc_reply("m2", {"type": "text", "text": "done"})
    assert extract_usage_cc([*SPLIT_REPLY, second])["reasoning_tokens"] == 14


def test_hidden_reasoning_only_reply_keeps_its_model(tmp_path):
    path = tmp_path / "s.jsonl"
    rows = [_cc_user("go"), _cc_reply("m1", {"type": "thinking", "thinking": "hm"})]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    placeholder = read_transcript(path).messages[-1]
    assert (placeholder.content, placeholder.model) == ("", "claude-a")


def test_model_switch_starts_a_new_step(tmp_path):
    transcript = _read(
        tmp_path,
        "s.jsonl",
        [
            _cc_user("go"),
            _cc_reply("m1", _tool_use("t1")),
            _cc_reply("m2", _tool_use("t2"), model="claude-b"),
            _cc_reply("m3", {"type": "text", "text": "x"}, model="<synthetic>"),
        ],
    )
    v1 = session_transcript_to_atif(transcript)["steps"]
    assert [s.get("model_name") for s in v1] == [None, "claude-a", "claude-b", None]
    steps = _v2(transcript).steps
    assert [s.model and s.model.name for s in steps] == [None, "claude-a", "claude-b", None]


BOUNDARY = _cc(
    "system",
    subtype="compact_boundary",
    content="Conversation compacted",
    compactMetadata={"trigger": "auto", "preTokens": 900, "postTokens": 80},
)


def test_cc_compaction_marks_the_summary_without_adding_a_row(tmp_path):
    rows = [_cc_user("go"), BOUNDARY, _cc_user("Summary: x", isCompactSummary=True)]
    transcript = _read(tmp_path, "s.jsonl", rows)
    assert [m.content for m in transcript.messages] == ["go", "Summary: x"]

    steps = _v2(transcript).steps
    assert len(steps) == 2
    compaction = steps[1].compaction
    assert (compaction.trigger, compaction.boundary) == ("limit", "replace")
    assert (compaction.tokens_before, compaction.tokens_after) == (900, 80)
    assert steps[1].message_text == "Summary: x"


def test_compaction_without_a_summary_gets_its_own_step(tmp_path):
    transcript = _read(tmp_path, "s.jsonl", [_cc_user("go"), BOUNDARY, _cc_user("more")])
    assert len(transcript.messages) == 2
    steps = _v2(transcript).steps
    assert [s.source for s in steps] == ["user", "system", "user"]
    assert [s.compaction is not None for s in steps] == [False, True, False]
    assert [s.step_id for s in steps] == [1, 2, 3]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            {
                "permissionDecision": {
                    "decision": "accept",
                    "source": "config",
                    "reasonCode": "mode",
                }
            },
            {"decision": "approved", "authority": "policy", "reason": "mode"},
        ),
        (
            {
                "toolDenialKind": "permission-rule",
                "permissionDecision": {"decision": "reject", "source": "hook"},
            },
            {"decision": "rejected", "authority": "policy", "reason": "permission-rule"},
        ),
        (
            {"toolDenialKind": "user-rejected"},
            {"decision": "rejected", "authority": "user", "reason": "user-rejected"},
        ),
        ({}, None),
        ({"permissionDecision": "accept"}, None),
    ],
)
def test_cc_approval(tmp_path, fields, expected):
    rows = [
        _cc_user("go"),
        _cc_reply("m1", _tool_use("t1")),
        _cc_user(_tool_result("t1"), **fields),
    ]
    transcript = _read(tmp_path, "s.jsonl", rows)
    assert transcript.messages[-1].approval == expected
    approval = _v2(transcript).steps[1].actions[0].approval
    assert (approval and approval.model_dump(exclude_none=True)) == expected


def test_approval_without_a_known_authority_is_not_exported(tmp_path):
    fields = {"permissionDecision": {"decision": "accept"}}
    rows = [
        _cc_user("go"),
        _cc_reply("m1", _tool_use("t1")),
        _cc_user(_tool_result("t1"), **fields),
    ]
    transcript = _read(tmp_path, "s.jsonl", rows)
    assert transcript.messages[-1].approval == {"decision": "approved"}
    assert _v2(transcript).steps[1].actions[0].approval is None


def _codex(kind: str, **payload) -> dict:
    return {"type": kind, "timestamp": TS, "payload": payload}


def _codex_text(role: str, text: str) -> dict:
    return _codex(
        "response_item", type="message", role=role, content=[{"type": "output_text", "text": text}]
    )


def test_codex_models_and_compaction(tmp_path):
    rows = [
        _codex("session_meta", id="own", originator="codex_exec"),
        _codex("turn_context", model="gpt-a"),
        _codex_text("user", "go"),
        _codex_text("assistant", "one"),
        _codex("compacted", message="what happened so far"),
        _codex("turn_context", model="gpt-b"),
        _codex_text("assistant", "two"),
    ]
    transcript = _read(tmp_path, "rollout-x.jsonl", rows)
    assert [m.model for m in transcript.messages] == [None, "gpt-a", "gpt-b"]
    assert transcript.parent_session_id is None
    steps = _v2(transcript).steps
    assert [s.compaction.summary if s.compaction else None for s in steps] == [
        None,
        None,
        "what happened so far",
        None,
    ]


@pytest.mark.parametrize(
    ("meta", "parent"),
    [
        ({"source": {"subagent": {"thread_spawn": {"parent_thread_id": "p"}}}}, ("p", "subagent")),
        ({"source": "exec", "forked_from_id": "f"}, ("f", "fork")),
        ({"source": {"subagent": "review"}}, (None, None)),
    ],
)
def test_codex_lineage_uses_the_sessions_own_header(tmp_path, meta, parent):
    rows = [
        _codex("session_meta", id="own", originator="codex_exec", **meta),
        # A fork copies its parent's header after its own.
        _codex("session_meta", id="p", source="exec", forked_from_id="grandparent"),
        _codex_text("assistant", "hi"),
    ]
    transcript = _read(tmp_path, "rollout-x.jsonl", rows)
    assert (transcript.parent_session_id, transcript.parent_reason) == parent
    trajectory = _v2(transcript).trajectory
    assert (trajectory.parent_trajectory_id, trajectory.parent_reason) == parent


def test_cc_subagent_lineage(tmp_path):
    rows = [{**_cc_user("go"), "agentId": "a1", "isSidechain": True}]
    child = _read(tmp_path, "agent-a1.jsonl", rows)
    assert (child.parent_session_id, child.parent_reason) == ("parent-id", "subagent")
    assert _read(tmp_path, "s.jsonl", rows).parent_session_id is None


def test_gptme_cost_model_and_lineage(tmp_path):
    rows = [
        {"role": "user", "content": "go", "timestamp": TS},
        {
            "role": "assistant",
            "content": "ok",
            "timestamp": TS,
            "metadata": {
                "model": "openai/x",
                "cost": 0.25,
                "usage": {"input_tokens": 3, "output_tokens": 4},
            },
        },
    ]
    logdir = tmp_path / "subagent-1"
    logdir.mkdir()
    (logdir / "subagent-meta.json").write_text(json.dumps({"parent_logdir": "/logs/lead-chat"}))
    transcript = _read(tmp_path, "subagent-1/conversation.jsonl", rows)
    assert (transcript.parent_session_id, transcript.parent_reason) == ("lead-chat", "subagent")
    v1 = session_transcript_to_atif(transcript)["steps"][1]
    assert (v1["model_name"], v1["metrics"]["cost_usd"]) == ("openai/x", 0.25)
    traj = _v2(transcript)
    assert traj.steps[1].model.name == "openai/x"
    assert traj.trajectory.final_metrics.total_cost_usd == 0.25


def _agy(kind: str, **fields) -> dict:
    return {"type": kind, "step_index": 1, "source": "MODEL", "created_at": TS, **fields}


def test_agy_step_usage_lands_once_and_unknown_cost_stays_unknown(tmp_path):
    counters = {"input_tokens": 10, "cache_read_tokens": 90, "output_tokens": 5}
    rows = [
        _agy("USER_INPUT", content="<USER_REQUEST>go</USER_REQUEST>"),
        _agy(
            "PLANNER_RESPONSE",
            model="gemini-x",
            thinking="hm",
            content="on it",
            tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}],
            **counters,
        ),
        _agy("GENERIC", content="out"),
        _agy("PLANNER_RESPONSE", model="gemini-x", content="done", output_tokens=True),
    ]
    transcript = _read(tmp_path, "s.jsonl", rows)
    assert [(m.content, m.usage) for m in transcript.messages if m.usage] == [("on it", counters)]
    traj = _v2(transcript)
    assert [s.model.name for s in traj.steps if s.source == "agent"] == ["gemini-x"] * 2
    final = traj.trajectory.final_metrics
    assert (final.total_input_tokens, final.total_cache_read_tokens) == (100, 90)
    assert final.total_cost_usd is None and final.total_reasoning_tokens is None
    assert traj.steps[-1].metrics is None


@pytest.mark.parametrize("name", ["productive-codex.jsonl", "compaction-upstream.jsonl"])
def test_pi_step_metrics_add_up_to_the_ledger(name):
    path = PI_FIXTURES / name
    ledger = extract_usage_pi(parse_trajectory(path))
    traj = _v2(read_transcript(path, include_reasoning=True))
    final = traj.trajectory.final_metrics
    cached = ledger["cache_read_tokens"] + ledger["cache_creation_tokens"]
    assert final.total_input_tokens == ledger["input_tokens"] + cached
    assert final.total_output_tokens == ledger["output_tokens"]
    assert final.total_cost_usd == pytest.approx(ledger["cost"])
    assert ledger["model"] in {s.model.name for s in traj.steps if s.model}
    compactions = [s.compaction for s in traj.steps if s.compaction]
    assert len(compactions) == (1 if name.startswith("compaction") else 0)
    assert all(c.tokens_before for c in compactions)


def test_a_reply_that_only_reasoned_does_not_move_citations(tmp_path):
    from gptme_sessions.session_index import build_index, citable_session_id, read_turns

    def tokens(n: int) -> dict:
        return _codex(
            "event_msg", type="token_count", info={"last_token_usage": {"output_tokens": n}}
        )

    rows = [
        _codex("session_meta", id="own", originator="codex_exec"),
        _codex_text("user", "go"),
        _codex("response_item", type="reasoning", summary=[], encrypted_content="x"),
        tokens(5),
        _codex_text("assistant", "needle"),
        tokens(7),
    ]
    transcript = _read(tmp_path, "rollout-x.jsonl", rows)
    assert [(m.usage or {}).get("output_tokens") for m in transcript.messages] == [None, 5, 7]
    assert [m.content for m in transcript.turns] == ["go", "needle"]

    index = tmp_path / "index.db"
    build_index(index, paths=[tmp_path / "rollout-x.jsonl"])
    cited = f"{citable_session_id(transcript, tmp_path / 'rollout-x.jsonl')}:1"
    _, total, turns = read_turns(cited, window=0, path=index)
    assert (total, [t.text for t in turns]) == (2, ["needle"])


def test_an_empty_claude_code_reply_with_usage_does_not_move_citations(tmp_path):
    # Before gptme-contrib#3917 this reader gave ["go", "needle"]; #3917 alone
    # would make "needle" turn 2. ``turns`` restores the original numbering.
    rows = [
        _cc("user", message={"role": "user", "content": "go"}),
        _cc(
            "assistant",
            message={
                "id": "m1",
                "role": "assistant",
                "content": [],
                "usage": {"input_tokens": 3, "output_tokens": 1},
            },
        ),
        _cc("assistant", message={"id": "m2", "role": "assistant", "content": "needle"}),
    ]
    transcript = _read(tmp_path, "cc.jsonl", rows)
    assert [m.usage_only for m in transcript.messages] == [False, True, False]
    assert [m.content for m in transcript.turns] == ["go", "needle"]

    from gptme_sessions.session_index import build_index, citable_session_id, read_turns

    index = tmp_path / "index.db"
    build_index(index, paths=[tmp_path / "cc.jsonl"])
    cited = f"{citable_session_id(transcript, tmp_path / 'cc.jsonl')}:1"
    _, total, turns = read_turns(cited, window=0, path=index)
    assert (total, [t.text for t in turns]) == (2, ["needle"])


def test_a_cut_off_gptme_reasoning_turn_stays_a_citable_turn(tmp_path):
    # The reader has always numbered this empty message; master's index cites it.
    rows = [
        {"role": "user", "content": "go", "timestamp": TS},
        {"role": "assistant", "content": "<think>half a thought", "timestamp": TS},
        {"role": "assistant", "content": "needle", "timestamp": TS},
    ]
    path = tmp_path / "conversation.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path)
    assert [m.content for m in transcript.messages] == ["go", "", "needle"]
    assert transcript.turns == transcript.messages


def test_a_command_the_pi_user_ran_has_no_model_and_no_unknown_cost():
    from gptme_sessions.pi_transcript import normalize_pi_active

    def reply(text: str) -> dict:
        usage = {"input": 1, "output": 2, "cost": {"total": 0.5}}
        blocks = [{"type": "text", "text": text}]
        message = {"role": "assistant", "content": blocks, "model": "pi-m", "usage": usage}
        return {"type": "message", "timestamp": TS, "message": message}

    command = {"role": "bashExecution", "command": "ls", "output": "a", "exitCode": 0}
    ran = {"type": "message", "timestamp": TS, "message": command}
    messages = normalize_pi_active([reply("one"), ran, reply("two")])
    assert [m.model for m in messages] == ["pi-m", None, None, "pi-m"]
    transcript = SessionTranscript(1, "s", "pi", "x", messages=messages)
    traj = _v2(transcript)
    assert traj.trajectory.final_metrics.total_cost_usd == 1.0
    assert [s.model.name if s.model else None for s in traj.steps] == ["pi-m", None, "pi-m"]


def test_a_pi_reply_that_showed_nothing_keeps_its_usage_but_is_not_a_turn():
    from gptme_sessions.pi_transcript import normalize_pi_active

    usage = {"input": 10, "output": 5, "cost": {"total": 0.25}}
    empty = {"role": "assistant", "content": [], "model": "pi-m", "usage": usage}
    messages = normalize_pi_active([{"type": "message", "timestamp": TS, "message": empty}])
    assert [(m.usage_only, m.model) for m in messages] == [(True, "pi-m")]
    assert messages[0].usage
    transcript = SessionTranscript(1, "s", "pi", "x", messages=messages)
    assert transcript.turns == []
    assert _v2(transcript).trajectory.final_metrics.total_cost_usd == 0.25


def test_gptme_cost_without_counters_is_kept(tmp_path):
    rows = [
        {"role": "user", "content": "go", "timestamp": TS},
        {
            "role": "assistant",
            "content": "ok",
            "timestamp": TS,
            "metadata": {"model": "openai/x", "cost": 0.25},
        },
    ]
    transcript = _read(tmp_path, "conversation.jsonl", rows)
    assert transcript.messages[1].usage == {"cost": 0.25}
    assert _v2(transcript).trajectory.final_metrics.total_cost_usd == 0.25


@pytest.mark.parametrize("cost", ["n/a", True])
def test_gptme_cost_that_is_not_a_number_is_ignored(tmp_path, cost):
    rows = [
        {"role": "user", "content": "go", "timestamp": TS},
        {
            "role": "assistant",
            "content": "ok",
            "timestamp": TS,
            "metadata": {"model": "openai/x", "cost": cost},
        },
    ]
    transcript = _read(tmp_path, "conversation.jsonl", rows)
    assert not transcript.messages[1].usage
    assert session_transcript_to_atif(transcript)["steps"][1]["model_name"] == "openai/x"
    final = _v2(transcript).trajectory.final_metrics
    assert final is None or not final.total_cost_usd


def test_compaction_stays_before_the_reply_that_followed_it(tmp_path):
    # A reply that only reasoned (hidden) comes after the boundary in the file:
    # its placeholder, not an earlier message, is the first thing after it.
    rows = [_cc_user("go"), BOUNDARY, _cc_reply("m1", {"type": "thinking", "thinking": "hm"})]
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    messages = read_transcript(path).messages
    assert [(m.usage_only, m.compaction is not None) for m in messages] == [
        (False, False),
        (True, True),
    ]
    rows = [_cc_user("go"), _cc_reply("m0", {"type": "thinking", "thinking": "a"}), BOUNDARY]
    rows += [_cc_user("more")]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    messages = read_transcript(path).messages
    assert [(m.content, m.usage_only, m.compaction is not None) for m in messages] == [
        ("go", False, False),
        ("", True, False),
        ("more", False, True),
    ]


def _idless_tool_then_two_models():
    from gptme_sessions.transcript import NormalizedMessage as M

    return SessionTranscript(
        1,
        "s",
        "agy",
        "x",
        messages=[
            M(role="user", content="go", timestamp=TS),
            M(
                role="assistant",
                content="",
                timestamp=TS,
                tool_name="shell",
                tool_input={"command": "ls"},
                model="a",
            ),
            M(role="assistant", content="one", timestamp=TS, model="a"),
            M(role="assistant", content="two", timestamp=TS, model="b"),
            M(role="tool_result", content="out", timestamp=TS),
        ],
    )


def test_a_model_change_keeps_idless_results_on_the_tool_step():
    transcript = _idless_tool_then_two_models()
    tool_step = next(s for s in _v2(transcript).steps if s.actions)
    assert tool_step.actions[0].output
    v1 = session_transcript_to_atif(transcript)["steps"]
    assert next(s for s in v1 if s.get("tool_calls"))["observation"]["results"]


def test_a_command_the_user_ran_is_not_joined_by_the_models_next_call():
    from gptme_sessions.transcript import NormalizedMessage as M

    command = M(
        role="assistant",
        content="",
        timestamp=TS,
        tool_name="bash",
        tool_input={"command": "ls"},
        usage_carried=True,
    )
    call = M(
        role="assistant",
        content="",
        timestamp=TS,
        tool_name="bash",
        tool_input={"command": "pwd"},
        model="pi-m",
    )
    transcript = SessionTranscript(1, "s", "pi", "x", messages=[command, call])
    assert [s.get("model_name") for s in session_transcript_to_atif(transcript)["steps"]] == [
        None,
        "pi-m",
    ]
    assert [s.model and s.model.name for s in _v2(transcript).steps] == [None, "pi-m"]


def test_a_summary_after_a_reply_that_showed_nothing_stays_the_compaction(tmp_path):
    rows = [
        _cc_user("go"),
        BOUNDARY,
        _cc_reply("m1", {"type": "thinking", "thinking": "hm"}),
        _cc_user("Summary: x", isCompactSummary=True),
    ]
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    messages = read_transcript(path).messages
    marked = [m for m in messages if m.compaction]
    assert [(m.content, m.compaction["is_summary"]) for m in marked] == [("Summary: x", True)]
    assert (marked[0].compaction["tokens_before"]) == 900


def test_thinking_tokens_wait_for_the_block_that_reports_them():
    from gptme_session_records.signals import _cc_reasoning_telemetry

    def block(details: dict) -> dict:
        usage = {"input_tokens": 1, "output_tokens": 9, "output_tokens_details": details}
        return {"type": "assistant", "message": {"id": "m1", "role": "assistant", "usage": usage}}

    _, thinking = _cc_reasoning_telemetry([block({}), block({"thinking_tokens": 7})])
    assert thinking == 7
    _, thinking = _cc_reasoning_telemetry(
        [
            block({"thinking_tokens": 0}),
            block({"thinking_tokens": 7}),
            block({"thinking_tokens": 7}),
        ]
    )
    assert thinking == 7

    # A different reply in between ends the first one: a retry of it counts again.
    plain = {
        "type": "assistant",
        "message": {
            "id": "m2",
            "role": "assistant",
            "usage": {"input_tokens": 1, "output_tokens": 3},
        },
    }
    _, thinking = _cc_reasoning_telemetry(
        [block({"thinking_tokens": 7}), plain, block({"thinking_tokens": 7})]
    )
    assert thinking == 14


def test_a_summary_stays_the_one_compaction_when_a_reply_came_between(tmp_path):
    rows = [
        _cc_user("go"),
        BOUNDARY,
        _cc_reply("m1", {"type": "thinking", "thinking": "hm"}),
        _cc_user("Summary: x", isCompactSummary=True),
    ]
    transcript = _read(tmp_path, "s.jsonl", rows)  # include_reasoning=True
    assert [m.content for m in transcript.messages if m.compaction] == ["Summary: x"]
    assert sum(s.compaction is not None for s in _v2(transcript).steps) == 1


def test_codex_hidden_reasoning_keeps_later_models_and_compactions_after_it():
    from gptme_sessions.transcript import _normalize_codex

    def rec(kind: str, payload: dict) -> dict:
        return {"type": kind, "timestamp": TS, "payload": payload}

    reasoning = rec("response_item", {"type": "reasoning", "summary": [], "content": None})
    count = rec(
        "event_msg",
        {
            "type": "token_count",
            "info": {"last_token_usage": {"input_tokens": 5, "output_tokens": 2}},
        },
    )
    answer = rec(
        "response_item",
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "done"}],
        },
    )
    messages = _normalize_codex(
        [
            rec("turn_context", {"model": "a"}),
            reasoning,
            rec("compacted", {"message": ""}),
            rec("turn_context", {"model": "b"}),
            count,
            answer,
        ]
    )
    held = [m for m in messages if m.usage_only]
    assert len(held) == 1
    assert held[0].model == "a"
    assert held[0].compaction is None


@pytest.mark.parametrize("first_kind", ["text", "thinking", "empty"])
@pytest.mark.parametrize("include_reasoning", [False, True])
def test_cc_later_block_without_details_keeps_recorded_reasoning(
    tmp_path, first_kind, include_reasoning
):
    first = {
        "text": [{"type": "text", "text": "on it"}],
        "thinking": [{"type": "thinking", "thinking": "hm"}],
        "empty": [],
    }[first_kind]
    later = _cc_reply("m1", _tool_use("t1"))
    del later["message"]["usage"]["output_tokens_details"]
    rows = [_cc_user("go"), _cc_reply("m1", *first), later]
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path, include_reasoning=include_reasoning)
    assert [m.usage["reasoning_tokens"] for m in transcript.messages if m.usage] == [7]
    assert _v2(transcript).trajectory.final_metrics.total_reasoning_tokens == 7
    assert extract_usage_cc(rows)["reasoning_tokens"] == 7


@pytest.mark.parametrize("include_reasoning", [False, True])
@pytest.mark.parametrize("summary", [False, True])
def test_cc_consecutive_compactions_keep_each_hidden_reply_boundary(
    tmp_path, include_reasoning, summary
):
    second_boundary = {
        **BOUNDARY,
        "compactMetadata": {"trigger": "manual", "preTokens": 700, "postTokens": 60},
    }
    rows = [
        _cc_user("go"),
        BOUNDARY,
        _cc_reply("m1", {"type": "thinking", "thinking": "one"}),
        second_boundary,
        _cc_reply("m2", {"type": "thinking", "thinking": "two"}),
    ]
    if summary:
        rows.append(_cc_user("Summary: x", isCompactSummary=True))
    rows.append(_cc_user("more"))
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path, include_reasoning=include_reasoning)
    marked = [m for m in transcript.messages if m.compaction]
    assert [m.compaction["tokens_before"] for m in marked] == [900, 700]
    assert [m.compaction["tokens_after"] for m in marked] == [80, 60]
    assert marked[0].role == "assistant"
    assert marked[1].content == ("Summary: x" if summary else "two" if include_reasoning else "")
    exported = [s.compaction for s in _v2(transcript).steps if s.compaction]
    assert [(c.tokens_before, c.tokens_after) for c in exported] == [(900, 80), (700, 60)]


@pytest.mark.parametrize("include_reasoning", [False, True])
def test_cc_each_summary_replaces_its_own_boundary(tmp_path, include_reasoning):
    rows = [
        _cc_user("go"),
        BOUNDARY,
        _cc_reply("m1", {"type": "thinking", "thinking": "one"}),
        _cc_user("Summary: first", isCompactSummary=True),
        {**BOUNDARY, "compactMetadata": {"preTokens": 700}},
        _cc_reply("m2", {"type": "thinking", "thinking": "two"}),
        _cc_user("Summary: second", isCompactSummary=True),
    ]
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path, include_reasoning=include_reasoning)
    assert [
        (m.content, m.compaction["tokens_before"]) for m in transcript.messages if m.compaction
    ] == [
        ("Summary: first", 900),
        ("Summary: second", 700),
    ]


@pytest.mark.parametrize("include_reasoning", [False, True])
@pytest.mark.parametrize(
    "content", [[{"type": "text", "text": "answer"}], [{"type": "thinking", "thinking": "hm"}]]
)
def test_cc_reasoning_counter_does_not_require_base_counters(tmp_path, include_reasoning, content):
    reply = _cc_reply("m1", *content)
    reply["message"]["usage"] = {"output_tokens_details": {"thinking_tokens": 7}}
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in [_cc_user("go"), reply]))
    transcript = read_transcript(path, include_reasoning=include_reasoning)
    assert [m.usage for m in transcript.messages if m.usage] == [{"reasoning_tokens": 7}]
    metrics = _v2(transcript).trajectory.final_metrics
    assert metrics.total_reasoning_tokens == 7
    assert metrics.total_input_tokens is None
    assert metrics.total_output_tokens is None


def test_cc_reply_without_usage_ends_prior_reasoning_deduplication():
    middle = _cc_reply("m2", {"type": "text", "text": "no counters"})
    del middle["message"]["usage"]
    rows = [_cc_reply("m1", _tool_use("t1")), middle, _cc_reply("m1", _tool_use("t2"))]
    assert extract_usage_cc(rows)["reasoning_tokens"] == 14


@pytest.mark.parametrize("include_reasoning", [False, True])
def test_codex_compactions_either_side_of_hidden_reply_keep_source_order(
    tmp_path, include_reasoning
):
    rows = [
        _codex("session_meta", id="x", originator="codex_exec"),
        _codex("turn_context", model="a"),
        {"type": "compacted", "payload": {"message": "first summary"}},
        {"type": "response_item", "payload": {"type": "reasoning", "summary": []}},
        {"type": "compacted", "payload": {"message": "second summary"}},
        {"type": "turn_context", "payload": {"model": "b"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": {"input_tokens": 3, "output_tokens": 7}},
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "answer"}],
            },
        },
    ]
    path = tmp_path / "rollout-x.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path, include_reasoning=include_reasoning)
    assert [(m.model, m.compaction["summary"]) for m in transcript.messages if m.compaction] == [
        ("a", "first summary"),
        ("b", "second summary"),
    ]
    assert [s.compaction.summary for s in _v2(transcript).steps if s.compaction] == [
        "first summary",
        "second summary",
    ]


def test_codex_compactions_with_no_message_between_are_all_kept(tmp_path):
    answer = {"role": "assistant", "content": [{"type": "output_text", "text": "answer"}]}
    rows = [
        _codex("session_meta", id="x", originator="codex_exec"),
        *({"type": "compacted", "payload": {"message": m}} for m in ("one", "two", "three")),
        {"type": "response_item", "payload": {"type": "message", **answer}},
    ]
    path = tmp_path / "rollout-x.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path)
    assert [m.content for m in transcript.messages] == ["answer"]
    assert transcript.messages[0].compaction == {
        "summary": "three",
        "earlier": [{"summary": "one"}, {"summary": "two"}],
    }
    steps = _v2(transcript).steps
    assert [s.compaction.summary if s.compaction else None for s in steps] == [
        "one",
        "two",
        "three",
        None,
    ]


@pytest.mark.parametrize("summary", [False, True])
def test_cc_compactions_with_no_message_between_are_all_kept(tmp_path, summary):
    last = _cc_user("Summary: x", isCompactSummary=True) if summary else _cc_user("more")
    rows = [
        _cc_user("go"),
        BOUNDARY,
        {**BOUNDARY, "compactMetadata": {"trigger": "manual", "preTokens": 700}},
        last,
    ]
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path)
    assert len(transcript.messages) == 2
    steps = _v2(transcript).steps
    assert [s.compaction.tokens_before for s in steps if s.compaction] == [900, 700]
    # The summary is a step of its own; otherwise each boundary gets one.
    assert len(steps) == (3 if summary else 4)


@pytest.mark.parametrize("shown", [False, True])
def test_cc_later_block_with_a_smaller_reasoning_count_keeps_the_larger(tmp_path, shown):
    kind = "text" if shown else "thinking"
    rows = [_cc_user("go")]
    for thinking in (7, 0):
        reply = _cc_reply("m1", {"type": kind, kind: "a"})
        reply["message"]["usage"]["output_tokens_details"] = {"thinking_tokens": thinking}
        rows.append(reply)
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    used = [m.usage for m in read_transcript(path).messages if m.usage]
    assert [u["reasoning_tokens"] for u in used] == [7]
    assert extract_usage_cc(rows)["reasoning_tokens"] == 7


def test_cc_summary_without_a_boundary_leaves_the_earlier_one_alone(tmp_path):
    rows = [
        BOUNDARY,
        _cc_user("Summary: a", isCompactSummary=True),
        _cc_user("go"),
        _cc_user("Summary: b", isCompactSummary=True),
    ]
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    transcript = read_transcript(path)
    first, second = (m.compaction for m in transcript.messages if m.compaction)
    assert (first["tokens_before"], first["is_summary"]) == (900, True)
    assert second == {"is_summary": True}
    exported = [s.compaction.tokens_before for s in _v2(transcript).steps if s.compaction]
    assert exported == [900, None]
