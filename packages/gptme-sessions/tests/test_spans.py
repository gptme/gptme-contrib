"""Tests for span-level tracing (gptme_sessions.spans)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.signals import extract_usage_cc
from gptme_sessions.spans import (
    SpanAggregates,
    ToolSpan,
    extract_spans_from_cc_jsonl,
    extract_spans_from_codex_jsonl,
    extract_spans_from_gptme_jsonl,
)


def _write_jsonl(tmp_path: Path, records: list[dict], name: str = "session.jsonl") -> Path:
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return p


# ── CC JSONL fixtures ─────────────────────────────────────────────────────────


def _cc_assistant(tool_name: str, tool_id: str, cmd: str, ts: str) -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "id": tool_id,
                    "name": tool_name,
                    "input": {"command": cmd},
                }
            ]
        },
    }


def _cc_result(tool_use_id: str, output: str, ts: str, is_error: bool = False) -> dict:
    return {
        "type": "user",
        "timestamp": ts,
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": output,
                    "is_error": is_error,
                }
            ]
        },
    }


# ── extract_spans_from_cc_jsonl ───────────────────────────────────────────────


def test_single_bash_span(tmp_path: Path) -> None:
    records = [
        _cc_assistant("Bash", "tid1", "echo hello", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", "hello", "2026-04-21T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 1
    s = spans[0]
    assert s.tool_name == "Bash"
    assert s.session_id == "session"
    assert s.duration_ms == 1000
    assert s.success is True
    assert s.exit_code is None  # no "Exit code:" annotation
    assert s.output_size == len("hello")
    assert s.turn_index == 0


def test_error_span(tmp_path: Path) -> None:
    records = [
        _cc_assistant("Bash", "tid1", "false", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", "", "2026-04-21T10:00:00+00:00", is_error=True),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 1
    assert spans[0].success is False
    assert spans[0].duration_ms == 0


def test_exit_code_extracted(tmp_path: Path) -> None:
    output = "some output\nExit code: 2\n"
    records = [
        _cc_assistant("Bash", "tid1", "exit 2", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", output, "2026-04-21T10:00:00.5+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert spans[0].exit_code == 2


def test_exit_code_not_set_for_non_bash(tmp_path: Path) -> None:
    records = [
        _cc_assistant("Read", "tid1", "/path/to/file", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", "Exit code: 0\ncontent", "2026-04-21T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert spans[0].exit_code is None  # exit code only extracted for Bash


def test_multiple_spans_turn_index(tmp_path: Path) -> None:
    records = [
        _cc_assistant("Bash", "tid1", "git status", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", "clean", "2026-04-21T10:00:01+00:00"),
        _cc_assistant("Edit", "tid2", "file.py", "2026-04-21T10:00:02+00:00"),
        _cc_result("tid2", "ok", "2026-04-21T10:00:03+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 2
    assert spans[0].turn_index == 0
    assert spans[1].turn_index == 1


def test_batched_tool_calls(tmp_path: Path) -> None:
    """Multiple tool_use items in a single assistant message share turn_index."""
    records = [
        {
            "type": "assistant",
            "timestamp": "2026-04-21T10:00:00+00:00",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tid1",
                        "name": "Read",
                        "input": {"file_path": "a.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tid2",
                        "name": "Read",
                        "input": {"file_path": "b.py"},
                    },
                ]
            },
        },
        _cc_result("tid1", "content a", "2026-04-21T10:00:01+00:00"),
        _cc_result("tid2", "content b", "2026-04-21T10:00:02+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 2
    assert spans[0].turn_index == spans[1].turn_index == 0


def test_cc_usage_split_across_batched_tool_calls(tmp_path: Path) -> None:
    records = [
        {
            "type": "assistant",
            "timestamp": "2026-04-21T10:00:00+00:00",
            "message": {
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 101,
                    "output_tokens": 51,
                    "cache_creation_input_tokens": 3,
                    "cache_read_input_tokens": 7,
                },
                "content": [
                    {
                        "type": "tool_use",
                        "id": "tid1",
                        "name": "Read",
                        "input": {"file_path": "a.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "tid2",
                        "name": "Read",
                        "input": {"file_path": "b.py"},
                    },
                ],
            },
        },
        _cc_result("tid1", "content a", "2026-04-21T10:00:01+00:00"),
        _cc_result("tid2", "content b", "2026-04-21T10:00:02+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 2
    assert [s.model for s in spans] == ["claude-sonnet-4-6", "claude-sonnet-4-6"]
    assert [s.input_tokens for s in spans] == [51, 50]
    assert [s.output_tokens for s in spans] == [26, 25]
    assert [s.cache_creation_tokens for s in spans] == [2, 1]
    assert [s.cache_read_tokens for s in spans] == [4, 3]


def _cc_block(tool_id: str, ts: str, message_id: object = "msg_1") -> dict:
    record = _cc_assistant("Read", tool_id, f"{tool_id}.py", ts)
    if message_id is not None:
        record["message"]["id"] = message_id
    record["message"].update(
        model="claude-sonnet-4-6",
        usage={
            "input_tokens": 10,
            "output_tokens": 20,
            "cache_creation_input_tokens": 135,
            "cache_read_input_tokens": 703,
        },
    )
    return record


def test_cc_split_message_matches_batched_usage(tmp_path: Path) -> None:
    a = _cc_block("a", "2026-04-21T10:00:00Z")
    b = _cc_block("b", "2026-04-21T10:00:01Z")
    results = [
        _cc_result("b", "failed", "2026-04-21T10:00:02Z", is_error=True),
        _cc_result("a", "ok", "2026-04-21T10:00:03Z"),
    ]
    session = extract_usage_cc([a, b, *results])
    split = extract_spans_from_cc_jsonl(_write_jsonl(tmp_path, [a, b, *results]))
    a["message"]["content"].extend(b["message"]["content"])
    batched = extract_spans_from_cc_jsonl(_write_jsonl(tmp_path, [a, *results]))

    def usage(span: ToolSpan) -> tuple:
        return (
            span.input_tokens,
            span.output_tokens,
            span.cache_creation_tokens,
            span.cache_read_tokens,
        )

    assert sum(sum(usage(s)) for s in split) == session["total_tokens"] == 868
    assert [usage(s) for s in split] == [usage(s) for s in batched]
    assert [s.turn_index for s in split] == [0, 0]
    assert [s.model for s in split] == ["claude-sonnet-4-6"] * 2
    assert [s.timestamp for s in split] == [b["timestamp"], a["timestamp"]]
    assert [s.duration_ms for s in split] == [1000, 3000]
    assert [s.success for s in split] == [False, True]


def test_cc_split_message_retains_pending_share(tmp_path: Path) -> None:
    a = _cc_block("a", "2026-04-21T10:00:00Z")
    b = _cc_block("b", "2026-04-21T10:00:01Z")
    records = [a, b, _cc_result("a", "ok", "2026-04-21T10:00:02Z")]
    (done,) = extract_spans_from_cc_jsonl(_write_jsonl(tmp_path, records))
    assert done.cache_read_tokens == 352
    assert done.output_tokens == 10


def test_cc_split_message_with_early_result_and_replayed_block(tmp_path: Path) -> None:
    a = _cc_block("a", "2026-04-21T10:00:00Z")
    text = _cc_block("unused", "2026-04-21T10:00:01Z")
    text["message"]["content"] = [{"type": "text", "text": "Also checking b."}]
    b = _cc_block("b", "2026-04-21T10:00:02Z")
    # The second snapshot includes a call that already returned.
    b["message"]["content"].insert(0, a["message"]["content"][0])
    records = [
        a,
        _cc_result("a", "ok", "2026-04-21T10:00:01Z"),
        text,
        b,
        _cc_result("b", "ok", "2026-04-21T10:00:03Z"),
    ]
    spans = extract_spans_from_cc_jsonl(_write_jsonl(tmp_path, records))
    assert [s.turn_index for s in spans] == [0, 0]
    assert [s.cache_read_tokens for s in spans] == [352, 351]


@pytest.mark.parametrize(
    ("first_id", "second_id"),
    [(None, None), ("", ""), (42, 42), (["invalid"], ["invalid"]), ("msg_1", "msg_2")],
)
def test_cc_distinct_or_invalid_message_ids_keep_full_usage(
    tmp_path: Path, first_id: object, second_id: object
) -> None:
    a = _cc_block("a", "2026-04-21T10:00:00Z", first_id)
    b = _cc_block("b", "2026-04-21T10:00:01Z", second_id)
    records = [
        a,
        b,
        _cc_result("a", "ok", "2026-04-21T10:00:02Z"),
        _cc_result("b", "ok", "2026-04-21T10:00:03Z"),
    ]
    spans = extract_spans_from_cc_jsonl(_write_jsonl(tmp_path, records))
    assert [s.turn_index for s in spans] == [0, 1]
    assert [s.output_tokens for s in spans] == [20, 20]


def test_cc_reused_message_id_after_text_or_changed_usage(tmp_path: Path) -> None:
    a = _cc_block("a", "2026-04-21T10:00:00Z")
    text = _cc_block("unused", "2026-04-21T10:00:01Z")
    text["message"].update(id="msg_2", content=[{"type": "text", "text": "Retrying."}])
    b = _cc_block("b", "2026-04-21T10:00:02Z")
    c = _cc_block("c", "2026-04-21T10:00:03Z")
    c["message"]["usage"]["cache_read_input_tokens"] += 1
    records = [
        a,
        text,
        b,
        c,
        *[_cc_result(tool_id, "ok", "2026-04-21T10:00:04Z") for tool_id in ("a", "b", "c")],
    ]
    spans = extract_spans_from_cc_jsonl(_write_jsonl(tmp_path, records))
    assert [s.turn_index for s in spans] == [0, 1, 2]
    assert [s.cache_read_tokens for s in spans] == [703, 703, 704]


def test_timestamp_is_dispatch_time(tmp_path: Path) -> None:
    """span.timestamp must reflect dispatch time, not result-arrival time."""
    dispatch_ts = "2026-04-21T10:00:00+00:00"
    arrival_ts = "2026-04-21T10:00:05+00:00"
    records = [
        _cc_assistant("Bash", "tid1", "sleep 5", dispatch_ts),
        _cc_result("tid1", "done", arrival_ts),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 1
    assert spans[0].timestamp == dispatch_ts
    assert spans[0].duration_ms == 5000


def test_session_id_from_filename(tmp_path: Path) -> None:
    records = [
        _cc_assistant("Bash", "tid1", "echo hi", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", "hi", "2026-04-21T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="abc123def.jsonl")
    spans = extract_spans_from_cc_jsonl(p)

    assert spans[0].session_id == "abc123def"


def test_session_id_override(tmp_path: Path) -> None:
    records = [
        _cc_assistant("Bash", "tid1", "echo hi", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", "hi", "2026-04-21T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p, session_id="custom-id")

    assert spans[0].session_id == "custom-id"


def test_empty_file(tmp_path: Path) -> None:
    p = tmp_path / "empty.jsonl"
    p.write_text("")
    spans = extract_spans_from_cc_jsonl(p)
    assert spans == []


def test_missing_file() -> None:
    spans = extract_spans_from_cc_jsonl(Path("/nonexistent/path/session.jsonl"))
    assert spans == []


def test_malformed_lines(tmp_path: Path) -> None:
    p = tmp_path / "bad.jsonl"
    p.write_text("not json\n{}\n")
    spans = extract_spans_from_cc_jsonl(p)
    assert spans == []


def test_unknown_result_id_ignored(tmp_path: Path) -> None:
    """Result with unmatched tool_use_id should not produce a span."""
    records = [
        _cc_result("unknown-id", "output", "2026-04-21T10:00:00+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)
    assert spans == []


# ── SpanAggregates ────────────────────────────────────────────────────────────


def _span(tool: str, dur_ms: int = 100, success: bool = True) -> ToolSpan:
    return ToolSpan(
        span_id="test",
        session_id="s",
        tool_name=tool,
        timestamp="",
        duration_ms=dur_ms,
        success=success,
        input_size=10,
        output_size=20,
        exit_code=None,
        turn_index=0,
    )


def test_aggregates_empty() -> None:
    agg = SpanAggregates.from_spans([])
    assert agg.total_spans == 0
    assert agg.error_rate == 0.0
    assert agg.dominant_tool is None
    assert agg.avg_duration_ms == -1.0
    assert agg.max_duration_ms == -1
    assert agg.retry_depth == 0


def test_aggregates_basic() -> None:
    spans = [_span("Bash"), _span("Edit"), _span("Bash", success=False)]
    agg = SpanAggregates.from_spans(spans)

    assert agg.total_spans == 3
    assert agg.error_spans == 1
    assert abs(agg.error_rate - 1 / 3) < 1e-9
    assert agg.dominant_tool == "Bash"
    assert agg.tool_counts == {"Bash": 2, "Edit": 1}


def test_aggregates_duration() -> None:
    spans = [_span("Bash", 200), _span("Bash", 400), _span("Read", 600)]
    agg = SpanAggregates.from_spans(spans)

    assert agg.avg_duration_ms == pytest.approx(400.0)
    assert agg.max_duration_ms == 600


def test_aggregates_unknown_duration_excluded() -> None:
    spans = [_span("Bash", -1), _span("Edit", 300)]
    agg = SpanAggregates.from_spans(spans)

    assert agg.avg_duration_ms == pytest.approx(300.0)
    assert agg.max_duration_ms == 300


def test_mixed_timezone_timestamps_no_crash(tmp_path: Path) -> None:
    """Mixed tz-aware/naive timestamps should produce dur_ms=-1, not TypeError."""
    records = [
        _cc_assistant("Bash", "tid1", "cmd", "2026-04-21T10:00:00+00:00"),  # tz-aware
        _cc_result("tid1", "done", "2026-04-21T10:00:01"),  # tz-naive
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 1
    assert spans[0].duration_ms == -1  # sentinel; subtraction failed gracefully


def test_output_size_consistent_with_text_extraction(tmp_path: Path) -> None:
    """output_size should be non-zero when the result is a dict without 'text' key."""
    records = [
        _cc_assistant("Bash", "tid1", "cmd", "2026-04-21T10:00:00+00:00"),
        {
            "type": "user",
            "timestamp": "2026-04-21T10:00:01+00:00",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tid1",
                        "content": [{"type": "image", "source": "data:..."}],
                    }
                ]
            },
        },
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)

    assert len(spans) == 1
    # With the fix, output_size reflects the actual str() representation;
    # without it, output_size would be 0 (c.get("text", "") fallback).
    assert spans[0].output_size > 0


def test_aggregates_retry_depth() -> None:
    # Bash fails, Bash fails, Bash succeeds → 2 retries (each preceded by failure)
    spans = [
        _span("Bash", success=False),
        _span("Bash", success=False),
        _span("Bash"),
        _span("Edit"),
    ]
    agg = SpanAggregates.from_spans(spans)
    assert agg.retry_depth == 2


def test_aggregates_no_retry() -> None:
    spans = [_span("Bash"), _span("Edit"), _span("Read")]
    agg = SpanAggregates.from_spans(spans)
    assert agg.retry_depth == 0  # no consecutive same-tool calls


def test_aggregates_no_retry_when_successful_streak() -> None:
    # Bash × 3 consecutive, all successful → NOT retries; these are distinct
    # shell commands (grep, ls, cat, etc.), not stuck-loop behavior.
    spans = [_span("Bash"), _span("Bash"), _span("Bash"), _span("Edit")]
    agg = SpanAggregates.from_spans(spans)
    assert agg.retry_depth == 0


def test_aggregates_retry_only_after_failure() -> None:
    # Only the Bash after a failed Bash counts as a retry.
    spans = [
        _span("Bash"),  # ok
        _span("Bash"),  # consecutive but prev succeeded → not a retry
        _span("Bash", success=False),  # consecutive; prev succeeded → not a retry
        _span("Bash"),  # consecutive; prev failed → retry streak=1
        _span("Bash", success=False),  # consecutive; prev succeeded → not counted
        _span("Bash"),  # consecutive; prev failed → retry streak=1
    ]
    agg = SpanAggregates.from_spans(spans)
    assert agg.retry_depth == 1


# ── extract_spans_from_gptme_jsonl ────────────────────────────────────────────


def _gptme_assistant(tool: str, call_id: str, args: dict, ts: str) -> dict:
    args_str = json.dumps(args)
    return {
        "role": "assistant",
        "timestamp": ts,
        "content": f"\n@{tool}(call-{call_id}): {args_str}",
    }


def _gptme_result(content: str, ts: str, pinned: bool = False) -> dict:
    return {"role": "system", "timestamp": ts, "content": content, "pinned": pinned}


def _write_gptme_session(tmp_path: Path, records: list[dict], session_name: str) -> Path:
    """gptme stores conversations as <dir>/conversation.jsonl."""
    session_dir = tmp_path / session_name
    session_dir.mkdir()
    p = session_dir / "conversation.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return p


def test_gptme_single_shell_span(tmp_path: Path) -> None:
    records = [
        _gptme_assistant("shell", "abc-0", {"command": "echo hi"}, "2026-04-21T10:00:00"),
        _gptme_result(
            "Ran allowlisted command: `echo hi`\n\n```stdout\nhi\n```",
            "2026-04-21T10:00:01",
        ),
    ]
    p = _write_gptme_session(tmp_path, records, "autonomous-beef")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 1
    s = spans[0]
    assert s.tool_name == "shell"
    assert s.session_id == "autonomous-beef"  # directory name
    assert s.duration_ms == 1000
    assert s.success is True
    assert s.exit_code is None
    assert s.turn_index == 0
    assert s.output_size > 0


@pytest.mark.parametrize(
    "call_id",
    [
        "call-34f429474ef14b79a121e8841e29d070",
        "call_34f429474ef14b79a121e8841e29d070",
        "call_Zx9QkLm2Rt7VwYp4",
        "chatcmpl-tool-827ff9ca9327c102",
        "toolu_01AbCdEfGhIjKlMnOpQrStUv",
        "functions.shell:0",
    ],
)
def test_gptme_call_id_formats_populate_aggregates(tmp_path: Path, call_id: str) -> None:
    from gptme_sessions.record import SessionRecord

    records = [
        {
            "role": "assistant",
            "timestamp": "2026-04-21T10:00:00",
            "content": f'\n@shell({call_id}): {{"command": "printf fixture"}}',
        },
        _gptme_result("<system_warning>not a result", "2026-04-21T10:00:00.5"),
        _gptme_result("fixture", "2026-04-21T10:00:01"),
    ]
    path = _write_gptme_session(tmp_path, records, "call-id-formats")
    spans = extract_spans_from_gptme_jsonl(path)
    assert len(spans) == 1
    assert spans[0].tool_name == "shell"
    assert spans[0].duration_ms == 1000
    assert spans[0].output_size == len("fixture")

    record = SessionRecord(session_id="synthetic", harness="gptme", trajectory_path=str(path))
    assert record.populate_span_aggregates()
    assert record.span_aggregates is not None
    assert record.span_aggregates["total_spans"] == 1
    assert record.span_aggregates["tool_counts"] == {"shell": 1}


@pytest.mark.parametrize(
    "role,content",
    [
        ("user", '@shell(call_abc): {"command": "fixture"}'),
        ("assistant", 'Example: @shell(call_abc): {"command": "fixture"}'),
        ("assistant", '`@shell(call_abc): {"command": "fixture"}`'),
        ("assistant", '@shell(call abc): {"command": "fixture"}'),
        ("assistant", "@decorator(some_arg):"),
    ],
)
def test_gptme_call_id_format_does_not_match_non_dispatches(
    tmp_path: Path, role: str, content: str
) -> None:
    path = _write_gptme_session(
        tmp_path,
        [
            {"role": role, "content": content, "timestamp": "2026-04-21T10:00:00"},
            _gptme_result("fixture", "2026-04-21T10:00:01"),
        ],
        "non-dispatch",
    )
    assert extract_spans_from_gptme_jsonl(path) == []


def test_gptme_usage_metadata_attached_to_span(tmp_path: Path) -> None:
    records = [
        {
            "role": "assistant",
            "timestamp": "2026-04-21T10:00:00",
            "content": '\n@shell(call-abc-0): {"command": "echo hi"}',
            "metadata": {
                "model": "gpt-5.5",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cache_creation_tokens": 10,
                    "cache_read_tokens": 400,
                },
                "cost": 0.012,
            },
        },
        _gptme_result("Ran command: `echo hi`\n\nhi", "2026-04-21T10:00:01"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 1
    assert spans[0].model == "gpt-5.5"
    assert spans[0].input_tokens == 100
    assert spans[0].output_tokens == 20
    assert spans[0].cache_creation_tokens == 10
    assert spans[0].cache_read_tokens == 400
    assert spans[0].cost_usd == 0.012


def test_gptme_usage_split_across_batched_tool_calls(tmp_path: Path) -> None:
    records = [
        {
            "role": "assistant",
            "timestamp": "2026-04-21T10:00:00",
            "content": "\n".join(
                [
                    '@shell(call-abc-0): {"command": "echo a"}',
                    '@shell(call-def-1): {"command": "echo b"}',
                ]
            ),
            "metadata": {
                "model": "gpt-5.5",
                "usage": {
                    "input_tokens": 101,
                    "output_tokens": 51,
                    "cache_creation_tokens": 3,
                    "cache_read_tokens": 7,
                },
                "cost": 0.12,
            },
        },
        _gptme_result("Ran command: `echo a`\n\na", "2026-04-21T10:00:01"),
        _gptme_result("Ran command: `echo b`\n\nb", "2026-04-21T10:00:02"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 2
    assert [s.model for s in spans] == ["gpt-5.5", "gpt-5.5"]
    assert [s.input_tokens for s in spans] == [51, 50]
    assert [s.output_tokens for s in spans] == [26, 25]
    assert [s.cache_creation_tokens for s in spans] == [2, 1]
    assert [s.cache_read_tokens for s in spans] == [4, 3]
    assert [s.cost_usd for s in spans] == [0.06, 0.06]


def test_gptme_error_result_detected(tmp_path: Path) -> None:
    records = [
        _gptme_assistant("gh", "abc-0", {"url": "bad"}, "2026-04-21T10:00:00"),
        _gptme_result("Error: Unknown gh command.", "2026-04-21T10:00:00.1"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 1
    assert spans[0].success is False


def test_gptme_shell_exit_code_overrides_text(tmp_path: Path) -> None:
    """Nonzero exit code must mark success=False even without 'Error:' prefix."""
    records = [
        _gptme_assistant("shell", "abc-0", {"command": "false"}, "2026-04-21T10:00:00"),
        _gptme_result(
            "Ran command: `false`\n\n```stderr\n\n```\nExit code: 1\n",
            "2026-04-21T10:00:00.5",
        ),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert spans[0].exit_code == 1
    assert spans[0].success is False


@pytest.mark.parametrize(
    ("output", "exit_code"),
    [
        # As gptme's shell tool writes a failed command (gptme-contrib#4186).
        ("```stdout\nnope\n```\n\nReturn code: 1\n", 1),
        ("```stdout\nnope\n```\n\nReturn code: 2\nRedacted secret values on 1 output line\n", 2),
        # The command printed the words itself; gptme's own line comes last.
        ("```stdout\nReturn code: 0\n```\n\nReturn code: 3\n", 3),
        # Printed by a command that succeeded: gptme writes no line for 0.
        ("```stdout\nReturn code: 1\n```\n\n", None),
        ("```stdout\ntest runner exit code: 1\n```\n\n", None),
        ("```stderr\nExit code: 1\n```\n\n", None),
        ("```stdout\nexit code: 1\n```\nExit code: 2\n", 2),
        ("````stdout\n```\nReturn code: 1\n```\n````\n\n", None),
        # A cat result can contain tagged fences nested inside stdout/stderr.
        ("```stdout\n```python\nprint()\n```\nReturn code: 1\n```\n", None),
        ("```stderr\n```python\nprint()\n```\nReturn code: 1\n```\n", None),
        ("```stdout\n```python\nprint()\n```\nReturn code: 1\n```\nReturn code: 2\n", 2),
        ("````stdout\n```python\nprint()\n```\nReturn code: 1\n````\n", None),
        ("```stdout\nok\u2028```\u2028Return code: 1\n```\n", None),
        ("```stdout\nok\v```\vReturn code: 1\n```\nReturn code: 2\n", 2),
        # Unbalanced markdown in the output must not hide gptme's own trailer
        # (gptme-contrib#4203): a truncated cat leaves a tagged fence open.
        ("```stdout\n```python\nprint()\n```\n\nReturn code: 1\n", 1),
        ("```stderr\n```python\nprint()\n```\n\nReturn code: 1\n", 1),
        ("```stdout\n```python\n```\n\n```stderr\n```diff\n```\n\nReturn code: 4\n", 4),
        (
            "```stdout\n```python\nprint()\n```\n\nReturn code: 5\n"
            "Redacted secret values on 2 output lines\n",
            5,
        ),
        ("```stderr\n```python\nprint()\n```\n\nExit code: 6\n", 6),
        # ...nor make a line the command printed count as gptme's.
        ("```stdout\n````\nReturn code: 1\n```\n\n", None),
        ("```stdout\n```python\nReturn code: 1\n```\n\n", None),
    ],
    ids=[
        "failed",
        "before-redaction-note",
        "printed-then-failed",
        "printed",
        "printed-legacy-code-stdout",
        "printed-legacy-code-stderr",
        "printed-legacy-code-then-failed",
        "printed-in-long-fence",
        "nested-stdout",
        "nested-stderr",
        "nested-then-failed",
        "nested-in-long-fence",
        "unicode-separator-in-output",
        "vertical-tab-then-failed",
        "unbalanced-stdout-then-failed",
        "unbalanced-stderr-then-failed",
        "unbalanced-stdout-and-stderr-then-failed",
        "unbalanced-then-failed-before-redaction-note",
        "unbalanced-then-legacy-failed",
        "printed-after-unbalanced-long-fence",
        "printed-in-unbalanced-tagged-fence",
    ],
)
def test_gptme_shell_return_code_line(tmp_path: Path, output: str, exit_code: int | None) -> None:
    records = [
        _gptme_assistant("shell", "abc-0", {"command": "x"}, "2026-04-21T10:00:00"),
        _gptme_result(f"Ran command:\n```bash\nx\n```\n\n{output}", "2026-04-21T10:00:00.5"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert spans[0].exit_code == exit_code
    assert spans[0].success is (exit_code is None)


def test_gptme_unbalanced_output_failure_counts_in_aggregates(tmp_path: Path) -> None:
    """A failed command whose output leaves a fence open is an error span (gptme-contrib#4203)."""
    unbalanced = "Ran command:\n```bash\nx\n```\n\n```stdout\n```python\nprint()\n```\n\n"
    records = [
        _gptme_assistant("shell", "aa-0", {"command": "x"}, "2026-04-21T10:00:00"),
        _gptme_result(unbalanced + "Return code: 1\n", "2026-04-21T10:00:01"),
        _gptme_assistant("shell", "bb-1", {"command": "x"}, "2026-04-21T10:00:02"),
        _gptme_result(unbalanced, "2026-04-21T10:00:03"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert [(s.exit_code, s.success) for s in spans] == [(1, False), (None, True)]
    agg = SpanAggregates.from_spans(spans)
    assert agg.error_spans == 1
    assert agg.error_rate == 0.5
    assert agg.retry_depth == 1


def test_gptme_noise_skipped_lessons_warnings(tmp_path: Path) -> None:
    """Lesson injections and system warnings must not be paired as tool results."""
    records = [
        _gptme_assistant("shell", "abc-0", {"command": "ls"}, "2026-04-21T10:00:00"),
        _gptme_result(
            "<system_warning>Token usage: 1/1000</system_warning>", "2026-04-21T10:00:00.1"
        ),
        _gptme_result("# Relevant Lessons\n\n## Some Lesson\n...", "2026-04-21T10:00:00.2"),
        _gptme_result(
            "Shellcheck found potential issues:\n...",
            "2026-04-21T10:00:00.3",
        ),
        _gptme_result("Ran command: `ls`\n\nfile.txt\n", "2026-04-21T10:00:01"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 1
    # Duration must span across the noise messages to the real result
    assert spans[0].duration_ms == 1000
    # Output size should reflect the actual result, not the warnings
    assert "Ran command" in "Ran command: `ls`"
    assert spans[0].output_size == len("Ran command: `ls`\n\nfile.txt\n")


def test_gptme_pinned_system_skipped(tmp_path: Path) -> None:
    """Pinned system messages (system prompt, context) must not pair as results."""
    records = [
        _gptme_result("You are Bob, ...", "2026-04-21T09:00:00", pinned=True),
        _gptme_assistant("shell", "abc-0", {"command": "ls"}, "2026-04-21T10:00:00"),
        _gptme_result("Ran command: `ls`\n\nfile.txt\n", "2026-04-21T10:00:01"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 1


def test_gptme_multiple_tools_fifo_pairing(tmp_path: Path) -> None:
    """Sequential tool calls pair in FIFO order with their results."""
    records = [
        _gptme_assistant("shell", "aa-0", {"command": "a"}, "2026-04-21T10:00:00"),
        _gptme_result("Ran command: `a`\nout-a", "2026-04-21T10:00:01"),
        _gptme_assistant("shell", "bb-1", {"command": "b"}, "2026-04-21T10:00:02"),
        _gptme_result("Ran command: `b`\nout-b", "2026-04-21T10:00:04"),
        _gptme_assistant("save", "cc-2", {"path": "/x", "content": "y"}, "2026-04-21T10:00:05"),
        _gptme_result("Saved to /x", "2026-04-21T10:00:05.1"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 3
    assert [s.tool_name for s in spans] == ["shell", "shell", "save"]
    assert [s.turn_index for s in spans] == [0, 1, 2]
    assert spans[0].duration_ms == 1000
    assert spans[1].duration_ms == 2000
    # save tool completes quickly
    assert 0 <= spans[2].duration_ms <= 1000


def _gptme_turn(content: str, results: list[tuple[dict, str, int]]) -> list[dict]:
    records = [{"role": "assistant", "content": content, "timestamp": "2026-12-03T10:00:00Z"}]
    for link, text, second in results:
        records.append(
            {
                "role": "system",
                "content": text,
                "timestamp": f"2026-12-03T10:00:{second:02d}Z",
                **link,
            }
        )
    return records


def test_gptme_unlinked_results_follow_gptme_run_order(tmp_path: Path) -> None:
    # gptme runs the fenced call before the native one, whatever the text order.
    records = _gptme_turn(
        '@read(c1): {"path": "x"}\n\n```shell\nfalse\n```\n',
        [
            ({}, "Ran command: `false`\n\nExit code: 1", 1),
            ({}, "file contents", 2),
        ],
    )
    log = tmp_path / "conversation.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in records))
    spans = {s.tool_name: s for s in extract_spans_from_gptme_jsonl(log)}
    assert spans["shell"].success is False and spans["shell"].exit_code == 1
    assert spans["read"].success is True
    assert spans["read"].output_size == len("file contents")


def test_gptme_results_are_paired_by_call_id(tmp_path: Path) -> None:
    # c1 never got a result, c2 has a note before its two messages, and a hook
    # message names no call.
    records = _gptme_turn(
        '@shell(c1): {"command": "a"}\n@shell(c2): {"command": "b"}\n@read(c3): {"path": "x"}',
        [
            ({}, "hook output", 1),
            ({"call_id": "c2"}, "Shellcheck found potential issues: x", 1),
            ({"call_id": "c2"}, "Error: failed", 2),
            ({"call_id": "c2"}, "more", 3),
            ({"call_id": "c3"}, "text", 5),
        ],
    )
    log = tmp_path / "conversation.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in records))
    spans = extract_spans_from_gptme_jsonl(log)
    assert [(s.tool_name, s.duration_ms, s.success) for s in spans] == [
        ("shell", 2000, False),
        ("read", 5000, True),
    ]


def test_gptme_fenced_calls_are_paired_by_stamp(tmp_path: Path) -> None:
    records = _gptme_turn(
        "```shell\nls\n```\n```bash\nsample\n```\n",
        [({"metadata": {"tool_call": 0}}, "ok", 1)],
    )
    # The unknown ```bash block makes positions uncertain: no span is better than a wrong one.
    log = tmp_path / "conversation.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in records))
    assert extract_spans_from_gptme_jsonl(log) == []

    records = _gptme_turn(
        "```shell\nls\n```\n```save a.md\nx\n```\n",
        [
            ({"metadata": {"tool_call": 0}}, "ok", 1),
            ({"metadata": {"tool_call": 1}}, "Saved", 4),
        ],
    )
    log.write_text("".join(json.dumps(r) + "\n" for r in records))
    spans = extract_spans_from_gptme_jsonl(log)
    assert [(s.tool_name, s.duration_ms) for s in spans] == [("shell", 1000), ("save", 4000)]


def test_gptme_fence_keeps_its_result_in_a_log_that_links_only_native_calls(tmp_path: Path) -> None:
    # gptme wrote call_id on native results before it stamped the others.
    records = [
        *_gptme_turn('@shell(c1): {"command": "a"}', [({"call_id": "c1"}, "ok", 1)]),
        *_gptme_turn("```shell\nls\n```\n", [({}, "ok", 2)]),
        *_gptme_turn('@shell(c2): {"command": "a"}', [({}, "hook output", 3)]),
        # Resumed with a gptme that stamps results.
        *_gptme_turn("```shell\nls\n```\n", [({"metadata": {"tool_call": 0}}, "ok", 4)]),
        *_gptme_turn("```shell\nls\n```\n", [({}, "hook output", 5)]),
    ]
    log = tmp_path / "conversation.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in records))
    assert [s.duration_ms for s in extract_spans_from_gptme_jsonl(log)] == [1000, 2000, 4000]


def test_gptme_unpaired_dispatch_drops_span(tmp_path: Path) -> None:
    """A dispatch without a following result produces no span."""
    records = [
        _gptme_assistant("shell", "aa-0", {"command": "a"}, "2026-04-21T10:00:00"),
        # No result; conversation cut off
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)
    assert spans == []


def test_gptme_empty_args(tmp_path: Path) -> None:
    """Tools called with empty args (e.g. @todo, @complete) work fine."""
    records = [
        {
            "role": "assistant",
            "timestamp": "2026-04-21T10:00:00",
            "content": "\n@todo(call-abc-4): {}",
        },
        _gptme_result("📝 Todo list is empty", "2026-04-21T10:00:00.1"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess")
    spans = extract_spans_from_gptme_jsonl(p)

    assert len(spans) == 1
    assert spans[0].tool_name == "todo"
    assert spans[0].input_size == 0


def test_gptme_session_id_override(tmp_path: Path) -> None:
    records = [
        _gptme_assistant("shell", "aa-0", {"command": "ls"}, "2026-04-21T10:00:00"),
        _gptme_result("Ran command: `ls`\n", "2026-04-21T10:00:01"),
    ]
    p = _write_gptme_session(tmp_path, records, "sess-dir")
    spans = extract_spans_from_gptme_jsonl(p, session_id="explicit-id")
    assert spans[0].session_id == "explicit-id"


def test_gptme_empty_file(tmp_path: Path) -> None:
    session_dir = tmp_path / "empty-sess"
    session_dir.mkdir()
    p = session_dir / "conversation.jsonl"
    p.write_text("")
    spans = extract_spans_from_gptme_jsonl(p)
    assert spans == []


def test_gptme_missing_file() -> None:
    spans = extract_spans_from_gptme_jsonl(Path("/nonexistent/sess/conversation.jsonl"))
    assert spans == []


def test_gptme_malformed_lines_skipped(tmp_path: Path) -> None:
    session_dir = tmp_path / "malformed"
    session_dir.mkdir()
    p = session_dir / "conversation.jsonl"
    p.write_text("not json\n{}\n")
    spans = extract_spans_from_gptme_jsonl(p)
    assert spans == []


# ── codex rollout JSONL fixtures ──────────────────────────────────────────────


def _codex_function_call(name: str, call_id: str, args: dict, ts: str) -> dict:
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "name": name,
            "arguments": json.dumps(args),
            "call_id": call_id,
        },
    }


def _codex_function_output(call_id: str, output: str, ts: str) -> dict:
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {
            "type": "function_call_output",
            "call_id": call_id,
            "output": output,
        },
    }


def _codex_custom_call(name: str, call_id: str, tool_input: str, ts: str) -> dict:
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call",
            "status": "completed",
            "name": name,
            "input": tool_input,
            "call_id": call_id,
        },
    }


def _codex_custom_output(call_id: str, exit_code: int, ts: str, output_text: str = "ok") -> dict:
    payload_output = json.dumps(
        {"output": output_text, "metadata": {"exit_code": exit_code, "duration_seconds": 0.0}}
    )
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call_output",
            "call_id": call_id,
            "output": payload_output,
        },
    }


def _codex_reasoning(ts: str) -> dict:
    return {"timestamp": ts, "type": "response_item", "payload": {"type": "reasoning"}}


# ── extract_spans_from_codex_jsonl ────────────────────────────────────────────


def test_codex_single_exec_span(tmp_path: Path) -> None:
    records = [
        _codex_function_call(
            "exec_command", "c1", {"cmd": "git status"}, "2026-05-27T10:00:00+00:00"
        ),
        _codex_function_output(
            "c1", "Output:\nclean\nProcess exited with code 0\n", "2026-05-27T10:00:01+00:00"
        ),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 1
    s = spans[0]
    assert s.tool_name == "exec_command"
    assert s.session_id == "rollout-x"
    assert s.duration_ms == 1000
    assert s.success is True
    assert s.exit_code == 0
    assert s.turn_index == 0


def test_codex_model_from_turn_context(tmp_path: Path) -> None:
    records = [
        {
            "type": "turn_context",
            "payload": {"model": "gpt-5.5"},
        },
        _codex_function_call(
            "exec_command", "c1", {"cmd": "git status"}, "2026-05-27T10:00:00+00:00"
        ),
        _codex_function_output("c1", "Process exited with code 0\n", "2026-05-27T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 1
    assert spans[0].model == "gpt-5.5"


def test_codex_exec_nonzero_exit_is_error(tmp_path: Path) -> None:
    records = [
        _codex_function_call("exec_command", "c1", {"cmd": "false"}, "2026-05-27T10:00:00+00:00"),
        _codex_function_output("c1", "Process exited with code 2\n", "2026-05-27T10:00:00+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 1
    assert spans[0].success is False
    assert spans[0].exit_code == 2


def test_codex_no_exit_annotation_is_success(tmp_path: Path) -> None:
    """MCP / plan tools carry no exit annotation — treat as success absent a signal."""
    records = [
        _codex_function_call("_fetch_pr", "c1", {"number": 5}, "2026-05-27T10:00:00+00:00"),
        _codex_function_output("c1", '{"title": "some PR"}', "2026-05-27T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 1
    assert spans[0].tool_name == "_fetch_pr"
    assert spans[0].success is True
    assert spans[0].exit_code is None


def test_codex_custom_tool_apply_patch(tmp_path: Path) -> None:
    records = [
        _codex_custom_call(
            "apply_patch", "c1", "*** Begin Patch\n...\n", "2026-05-27T10:00:00+00:00"
        ),
        _codex_custom_output("c1", 0, "2026-05-27T10:00:00.2+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 1
    s = spans[0]
    assert s.tool_name == "apply_patch"
    assert s.success is True
    assert s.exit_code == 0
    assert s.input_size > 0


def test_codex_custom_tool_nonzero_exit_is_error(tmp_path: Path) -> None:
    records = [
        _codex_custom_call("apply_patch", "c1", "bad patch", "2026-05-27T10:00:00+00:00"),
        _codex_custom_output("c1", 1, "2026-05-27T10:00:01+00:00", output_text="patch failed"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 1
    assert spans[0].success is False
    assert spans[0].exit_code == 1


def test_codex_turn_index_increments_on_reasoning(tmp_path: Path) -> None:
    """A reasoning marker between dispatches opens a new model turn."""
    records = [
        _codex_function_call("exec_command", "c1", {"cmd": "a"}, "2026-05-27T10:00:00+00:00"),
        _codex_function_output("c1", "Process exited with code 0\n", "2026-05-27T10:00:01+00:00"),
        _codex_reasoning("2026-05-27T10:00:02+00:00"),
        _codex_function_call("exec_command", "c2", {"cmd": "b"}, "2026-05-27T10:00:03+00:00"),
        _codex_function_output("c2", "Process exited with code 0\n", "2026-05-27T10:00:04+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 2
    assert spans[0].turn_index == 0
    assert spans[1].turn_index == 1


def test_codex_consecutive_calls_same_turn(tmp_path: Path) -> None:
    """Back-to-back dispatches with no reasoning marker stay in the same turn."""
    records = [
        _codex_function_call("exec_command", "c1", {"cmd": "a"}, "2026-05-27T10:00:00+00:00"),
        _codex_function_call("exec_command", "c2", {"cmd": "b"}, "2026-05-27T10:00:00+00:00"),
        _codex_function_output("c1", "Process exited with code 0\n", "2026-05-27T10:00:01+00:00"),
        _codex_function_output("c2", "Process exited with code 0\n", "2026-05-27T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert len(spans) == 2
    assert spans[0].turn_index == spans[1].turn_index == 0


def test_codex_timestamp_is_dispatch_time(tmp_path: Path) -> None:
    dispatch_ts = "2026-05-27T10:00:00+00:00"
    arrival_ts = "2026-05-27T10:00:05+00:00"
    records = [
        _codex_function_call("exec_command", "c1", {"cmd": "sleep 5"}, dispatch_ts),
        _codex_function_output("c1", "Process exited with code 0\n", arrival_ts),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)

    assert spans[0].timestamp == dispatch_ts
    assert spans[0].duration_ms == 5000


def test_codex_unpaired_call_not_emitted(tmp_path: Path) -> None:
    records = [
        _codex_function_call("exec_command", "c1", {"cmd": "a"}, "2026-05-27T10:00:00+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p)
    assert spans == []


def test_codex_session_id_override(tmp_path: Path) -> None:
    records = [
        _codex_function_call("exec_command", "c1", {"cmd": "a"}, "2026-05-27T10:00:00+00:00"),
        _codex_function_output("c1", "Process exited with code 0\n", "2026-05-27T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records, name="rollout-x.jsonl")
    spans = extract_spans_from_codex_jsonl(p, session_id="custom-codex-id")
    assert spans[0].session_id == "custom-codex-id"


def test_codex_empty_file(tmp_path: Path) -> None:
    p = tmp_path / "rollout-empty.jsonl"
    p.write_text("")
    assert extract_spans_from_codex_jsonl(p) == []


def test_codex_missing_file() -> None:
    assert extract_spans_from_codex_jsonl(Path("/nonexistent/rollout-x.jsonl")) == []


def test_codex_malformed_lines_skipped(tmp_path: Path) -> None:
    p = tmp_path / "rollout-bad.jsonl"
    p.write_text('not json\n{}\n{"type": "event_msg"}\n')
    assert extract_spans_from_codex_jsonl(p) == []


# ── subagent traversal (items 1a + 1b) ────────────────────────────────────────


def _make_subagent_tree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a parent JSONL with one subagent (CC layout).

    Returns (parent_path, child_path).
    """
    parent_session_id = "parent-session-abc1"
    child_session_id = "agent-child001"

    # Parent: one Bash call
    parent_records = [
        _cc_assistant("Bash", "tid-p1", "ls /", "2026-09-01T10:00:00+00:00"),
        _cc_result("tid-p1", "bin\nusr\n", "2026-09-01T10:00:02+00:00"),
    ]
    parent_path = _write_jsonl(tmp_path, parent_records, name=f"{parent_session_id}.jsonl")

    # Subagents directory (CC convention: <stem>/subagents/)
    subagents_dir = tmp_path / parent_session_id / "subagents"
    subagents_dir.mkdir(parents=True)

    # Child: one Read call
    child_records = [
        _cc_assistant("Read", "tid-c1", "/etc/hosts", "2026-09-01T10:00:05+00:00"),
        _cc_result("tid-c1", "127.0.0.1 localhost\n", "2026-09-01T10:00:06+00:00"),
    ]
    child_path = _write_jsonl(subagents_dir, child_records, name=f"{child_session_id}.jsonl")

    # Meta sidecar
    meta = {"spawnDepth": 1, "agentType": "general-purpose", "toolUseId": "tid-agent-1"}
    (subagents_dir / f"{child_session_id}.meta.json").write_text(json.dumps(meta))

    return parent_path, child_path


def test_subagent_spans_included_by_default(tmp_path: Path) -> None:
    """extract_spans_from_cc_jsonl includes subagent spans with include_subagents=True."""
    parent_path, _ = _make_subagent_tree(tmp_path)
    spans = extract_spans_from_cc_jsonl(parent_path)
    tool_names = [s.tool_name for s in spans]
    assert "Bash" in tool_names, "parent span missing"
    assert "Read" in tool_names, "child span missing"
    assert len(spans) == 2


def test_subagent_spans_excluded_when_disabled(tmp_path: Path) -> None:
    """include_subagents=False returns only parent spans."""
    parent_path, _ = _make_subagent_tree(tmp_path)
    spans = extract_spans_from_cc_jsonl(parent_path, include_subagents=False)
    assert len(spans) == 1
    assert spans[0].tool_name == "Bash"


def test_subagent_spans_have_depth_and_type_tags(tmp_path: Path) -> None:
    """Subagent spans carry spawn_depth and agent_type from the .meta.json."""
    parent_path, _ = _make_subagent_tree(tmp_path)
    spans = extract_spans_from_cc_jsonl(parent_path)

    parent_spans = [s for s in spans if s.spawn_depth == 0]
    child_spans = [s for s in spans if s.spawn_depth == 1]

    assert len(parent_spans) == 1
    assert parent_spans[0].agent_type is None  # parent carries no agent_type

    assert len(child_spans) == 1
    assert child_spans[0].tool_name == "Read"
    assert child_spans[0].agent_type == "general-purpose"


def test_subagent_spans_attributed_to_parent_session(tmp_path: Path) -> None:
    """Both parent and child spans carry the parent's session_id."""
    parent_path, _ = _make_subagent_tree(tmp_path)
    spans = extract_spans_from_cc_jsonl(parent_path)
    parent_session_id = parent_path.stem
    assert all(s.session_id == parent_session_id for s in spans)


def test_no_subagents_directory_returns_only_parent(tmp_path: Path) -> None:
    """Sessions without a subagents/ dir return only parent spans (no crash)."""
    records = [
        _cc_assistant("Bash", "tid1", "echo hello", "2026-04-21T10:00:00+00:00"),
        _cc_result("tid1", "hello\n", "2026-04-21T10:00:01+00:00"),
    ]
    p = _write_jsonl(tmp_path, records)
    spans = extract_spans_from_cc_jsonl(p)
    assert len(spans) == 1
    assert spans[0].spawn_depth == 0
    assert spans[0].agent_type is None


@pytest.mark.parametrize(
    "line",
    [
        "null",
        "[1, 2]",
        '{"type": "user", "message": "hi"}',
        '{"type": "assistant", "timestamp": 1700000000, "message": {"content": []}}',
    ],
)
def test_odd_json_lines_are_skipped_not_fatal(tmp_path: Path, line: str) -> None:
    # One valid-JSON line that is not the expected shape must not abort the
    # whole file; the later tool span is still extracted.
    good = [
        {
            "type": "assistant",
            "timestamp": "2026-11-24T00:00:00Z",
            "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]},
        },
        {
            "type": "user",
            "timestamp": "2026-11-24T00:00:01Z",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
        },
    ]
    p = tmp_path / "session.jsonl"
    p.write_text(line + "\n" + "\n".join(json.dumps(r) for r in good) + "\n")
    spans = extract_spans_from_cc_jsonl(p)
    assert [s.tool_name for s in spans] == ["Bash"]


@pytest.mark.parametrize(
    "extract", [extract_spans_from_gptme_jsonl, extract_spans_from_codex_jsonl]
)
def test_non_object_lines_do_not_crash_other_extractors(tmp_path: Path, extract) -> None:
    p = tmp_path / "session.jsonl"
    p.write_text('null\n[1]\n"text"\n')
    assert extract(p) == []
