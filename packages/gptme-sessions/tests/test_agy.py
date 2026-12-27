"""Antigravity CLI (agy) trajectories: detection, identity, normalization, usage.

Fixtures are synthetic. They mirror the native step-event shape
(``brain/<uuid>/.system_generated/logs/transcript.jsonl`` plus its
``transcript_full.jsonl`` companion) and the headless runner-wrapper summary
(``session_meta`` with ``harness: agy``, then ``user`` and ``result``).
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions.agy import extract_usage_agy
from gptme_sessions.cli import _usage_backfill_fields, cli
from gptme_sessions.discovery import (
    discover_agy_sessions,
    extract_session_name,
    session_date_from_path,
)
from gptme_sessions.session_index import build_index, search_index
from gptme_sessions.store import SessionStore
from gptme_sessions.signals import detect_format, extract_from_path, parse_trajectory
from gptme_sessions.transcript import read_transcript

UUID = "0f1e2d3c-4b5a-6978-8a9b-acbdcedf0011"
MODEL = "gemini-test-model"
TRUNCATED = "first 20 chars only"
FULL = "first 20 chars only, and the remainder the compact log cut off"


def _native_events(*, truncated: bool) -> list[dict]:
    result = {
        "step_index": 2,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "created_at": "2026-12-06T10:00:03Z",
        "content": TRUNCATED if truncated else FULL,
    }
    if truncated:
        result["truncated_fields"] = ["content"]
    return [
        {
            "step_index": 0,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": "2026-12-06T10:00:00Z",
            "content": "fix the parser",
        },
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-06T10:00:01Z",
            "model": MODEL,
            "input_tokens": 1000,
            "cache_read_tokens": 0,
            "output_tokens": 50,
            "thinking": "read the file first",
            "tool_calls": [{"name": "read_file", "args": {"Path": "/w/src/parser.py"}}],
        },
        result,
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-06T10:00:04Z",
            "model": MODEL,
            "input_tokens": 200,
            "cache_read_tokens": 1000,
            "output_tokens": 80,
            "tool_calls": [
                {
                    "name": "edit_file",
                    "args": {"Path": "/w/src/parser.py", "Target": "a", "Replacement": "b"},
                },
                {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
            ],
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "ERROR",
            "created_at": "2026-12-06T10:00:06Z",
            "content": "",
            "error": "command exited 1",
        },
        {
            "step_index": 5,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-06T10:00:07Z",
            "model": MODEL,
            "input_tokens": 100,
            "cache_read_tokens": 1200,
            "output_tokens": 30,
            "content": "Done: parser fixed.",
        },
    ]


def _write_jsonl(path: Path, records: list[dict], trailer: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records) + trailer, encoding="utf-8")


def _native_session(tmp_path: Path, *, full: bool = True) -> Path:
    logs = tmp_path / "brain" / UUID / ".system_generated" / "logs"
    compact = logs / "transcript.jsonl"
    _write_jsonl(compact, _native_events(truncated=True))
    if full:
        _write_jsonl(logs / "transcript_full.jsonl", _native_events(truncated=False))
    return compact


def _wrapper_session(tmp_path: Path) -> Path:
    path = tmp_path / "agy-wrapper.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "session_meta",
                "harness": "agy",
                "session_id": "run-1234",
                "conversation_id": UUID,
                "model": MODEL,
                "recorded_at": "2026-12-06T11:00:00+00:00",
            },
            {"type": "user", "content": "summarize", "recorded_at": "2026-12-06T11:00:00+00:00"},
            {
                "type": "result",
                "status": "success",
                "response": "summary text",
                "usage": {"input_tokens": 900, "output_tokens": 40, "cache_read_tokens": 300},
                "error_message": None,
                "recorded_at": "2026-12-06T11:00:05+00:00",
            },
        ],
    )
    return path


def test_native_detected_as_agy(tmp_path: Path) -> None:
    assert detect_format(parse_trajectory(_native_session(tmp_path))) == "agy"


def test_wrapper_detected_as_agy_not_claude_code(tmp_path: Path) -> None:
    assert detect_format(parse_trajectory(_wrapper_session(tmp_path))) == "agy"


def test_truncated_fields_restored_from_matching_full_event(tmp_path: Path) -> None:
    msgs = parse_trajectory(_native_session(tmp_path))
    step2 = next(m for m in msgs if m["step_index"] == 2)
    assert step2["content"] == FULL
    assert "truncated_fields" not in step2


def test_missing_full_companion_keeps_compact_event(tmp_path: Path) -> None:
    msgs = parse_trajectory(_native_session(tmp_path, full=False))
    step2 = next(m for m in msgs if m["step_index"] == 2)
    assert step2["content"] == TRUNCATED
    assert step2["truncated_fields"] == ["content"]


def test_partial_trailing_line_in_full_companion_is_tolerated(tmp_path: Path) -> None:
    compact = _native_session(tmp_path)
    full = compact.with_name("transcript_full.jsonl")
    full.write_text(full.read_text(encoding="utf-8") + '{"step_index": 6, "sour', encoding="utf-8")
    msgs = parse_trajectory(compact)
    assert next(m for m in msgs if m["step_index"] == 2)["content"] == FULL


def test_partial_utf8_tail_preserves_complete_companion_events(tmp_path: Path) -> None:
    compact = _native_session(tmp_path)
    full = compact.with_name("transcript_full.jsonl")
    with full.open("ab") as fh:
        fh.write(b'{"content":"unfinished \xe2\x82')
    msgs = parse_trajectory(compact)
    assert next(m for m in msgs if m["step_index"] == 2)["content"] == FULL


def test_partial_utf8_tail_preserves_complete_compact_events(tmp_path: Path) -> None:
    compact = _native_session(tmp_path)
    with compact.open("ab") as fh:
        fh.write(b'{"content":"unfinished \xe2\x82')
    assert len(parse_trajectory(compact)) == 6
    assert read_transcript(compact).messages[-1].content == "Done: parser fixed."
    assert extract_from_path(compact)["usage"]["input_tokens"] == 1300


def test_upgrade_reindexes_old_agy_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    import gptme_sessions.session_index as module

    compact = _native_session(tmp_path, full=False)
    index = tmp_path / "index.db"
    build_index(path=index, paths=[compact])
    with sqlite3.connect(index) as conn:
        conn.execute("UPDATE meta SET value = '2' WHERE key = 'version'")
        conn.execute("DELETE FROM turn_rows")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    stats = build_index(path=index, paths=[compact])
    assert module.INDEX_VERSION > 2
    assert stats.indexed == 1
    assert search_index("parser", path=index).results


def test_full_event_is_matched_by_step_not_line_position(tmp_path: Path) -> None:
    compact = _native_session(tmp_path)
    full = compact.with_name("transcript_full.jsonl")
    # A companion still being written in a different order must not shift fields.
    _write_jsonl(full, list(reversed(_native_events(truncated=False))))
    msgs = parse_trajectory(compact)
    assert next(m for m in msgs if m["step_index"] == 2)["content"] == FULL
    assert next(m for m in msgs if m["step_index"] == 0)["content"] == "fix the parser"


def test_native_transcript_identity_and_messages(tmp_path: Path) -> None:
    t = read_transcript(_native_session(tmp_path))
    assert t.harness == "agy"
    assert t.session_id == UUID
    assert t.model == MODEL
    assert t.started_at is not None and t.last_activity is not None

    roles = [(m.role, m.is_reasoning, m.tool_name) for m in t.messages]
    assert roles[0] == ("user", False, None)
    assert ("assistant", True, None) in roles  # thinking
    assert ("assistant", False, "read_file") in roles
    assert ("assistant", False, "edit_file") in roles
    results = [m for m in t.messages if m.role == "tool_result"]
    assert results[0].tool_result == FULL
    # The first step's single call pairs with its single result; the second step
    # has two calls and one result, so neither is guessed at.
    assert results[0].tool_call_id == "seq-1"
    assert next(m for m in t.messages if m.tool_name == "read_file").tool_call_id == "seq-1"
    assert results[1].tool_call_id is None
    assert next(m for m in t.messages if m.tool_name == "edit_file").tool_call_id is None
    assert results[1].is_error and results[1].content == "command exited 1"
    assert t.messages[-1].content == "Done: parser fixed."


def test_wrapper_transcript_is_summary_only(tmp_path: Path) -> None:
    t = read_transcript(_wrapper_session(tmp_path))
    assert t.harness == "agy"
    assert t.session_id == "run-1234"
    assert t.model == MODEL
    assert [(m.role, m.content) for m in t.messages] == [
        ("user", "summarize"),
        ("assistant", "summary text"),
    ]


def test_native_signals_and_usage(tmp_path: Path) -> None:
    result = extract_from_path(_native_session(tmp_path))
    assert result["format"] == "agy"
    assert result["tool_calls"] == {"read_file": 1, "edit_file": 1, "run_command": 1}
    assert result["file_writes"] == ["/w/src/parser.py"]
    assert result["error_count"] == 1
    assert result["git_commits"] == []
    usage = result["usage"]
    assert usage["model"] == MODEL
    assert usage["input_tokens"] == 1300
    assert usage["cache_read_tokens"] == 2200
    assert usage["output_tokens"] == 160
    assert usage["total_tokens"] == 3660
    assert usage["context_peak_tokens"] == 1300
    assert "cost" not in usage  # agy records no price; unknown, not zero


def test_wrapper_usage_is_terminal_totals_only(tmp_path: Path) -> None:
    result = extract_from_path(_wrapper_session(tmp_path))
    assert result["format"] == "agy"
    assert result["tool_calls"] == {}
    assert result["usage"] == {
        "model": MODEL,
        "input_tokens": 900,
        "output_tokens": 40,
        "cache_read_tokens": 300,
        "total_tokens": 1240,
    }


def _wrapper_stream_session(tmp_path: Path, *, status: str = "SUCCESS") -> Path:
    """Wrapper shape the runner writes today: live ``stream_event`` tool steps."""

    def step(index: int, state: str, name: str, params: dict) -> dict:
        update = {
            "conversation_id": UUID,
            "step_index": index,
            "state": state,
            "step_type": "tool",
            "tool_name": name,
            "tool_info": {"name": name, "parameters": params},
        }
        return {"type": "stream_event", "event": {"event": "step_update", "step_update": update}}

    agent = {
        "type": "stream_event",
        "event": {
            "event": "step_update",
            "step_update": {
                "conversation_id": UUID,
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
            },
        },
    }
    records = [
        {"type": "session_meta", "harness": "agy", "session_id": "run-1234", "model": MODEL},
        {"type": "user", "content": "fix it"},
        agent,
        step(2, "ACTIVE", "read_file", {"Path": "/w/a.py"}),
        step(2, "DONE", "read_file", {"Path": "/w/a.py"}),
        step(3, "ACTIVE", "edit_file", {"Path": "/w/a.py"}),
        step(3, "DONE", "edit_file", {"Path": "/w/a.py"}),
        step(4, "ERROR", "edit_file", {"Path": "/w/b.py"}),
        step(5, "DONE", "write_file", {"Path": "/w/journal/2026-12-10/s.md"}),
        step(6, "DONE", "run_command", {"CommandLine": "pytest"}),
        {"type": "result", "status": status, "response": "done", "usage": {}},
    ]
    path = tmp_path / "agy-wrapper-stream.jsonl"
    _write_jsonl(path, records)
    return path


def test_wrapper_stream_tool_steps_are_counted(tmp_path: Path) -> None:
    result = extract_from_path(_wrapper_stream_session(tmp_path))
    assert result["format"] == "agy"
    # ACTIVE updates are not counted; each step counts once at DONE/ERROR.
    assert result["tool_calls"] == {
        "read_file": 1,
        "edit_file": 2,
        "write_file": 1,
        "run_command": 1,
    }
    assert result["steps"] == 5
    # A failed edit is an error but not a write; SUCCESS is not an error.
    assert result["file_writes"] == ["/w/a.py"]
    assert result["journal_paths"] == ["/w/journal/2026-12-10/s.md"]
    assert result["error_count"] == 1


def test_wrapper_error_result_is_an_error(tmp_path: Path) -> None:
    result = extract_from_path(_wrapper_stream_session(tmp_path, status="ERROR"))
    assert result["error_count"] == 2


def test_wrapper_stream_missing_step_index_counts_each_terminal(tmp_path: Path) -> None:
    """Dedup must not collapse distinct tool steps that lack ``step_index``."""

    def terminal(name: str, path: str) -> dict:
        update = {
            "state": "DONE",
            "step_type": "tool",
            "tool_name": name,
            "tool_info": {"name": name, "parameters": {"Path": path}},
        }
        return {"type": "stream_event", "event": {"event": "step_update", "step_update": update}}

    records = [
        {"type": "session_meta", "harness": "agy", "session_id": "run-1234", "model": MODEL},
        {"type": "user", "content": "fix it"},
        terminal("write_file", "/w/a.py"),
        terminal("write_file", "/w/b.py"),
        {"type": "result", "status": "SUCCESS", "response": "done", "usage": {}},
    ]
    path = tmp_path / "agy-wrapper-no-step-index.jsonl"
    _write_jsonl(path, records)
    result = extract_from_path(path)
    assert result["tool_calls"] == {"write_file": 2}
    assert result["steps"] == 2
    assert result["file_writes"] == ["/w/a.py", "/w/b.py"]


@pytest.mark.parametrize("shape,expected", [("native", 7), ("wrapper", 5)])
def test_agy_duration_from_recorded_timestamps(tmp_path: Path, shape: str, expected: int) -> None:
    path = _native_session(tmp_path) if shape == "native" else _wrapper_session(tmp_path)
    assert extract_from_path(path)["session_duration_s"] == expected


@pytest.mark.parametrize("mode", [[], ["--usage"]], ids=["summary", "usage"])
@pytest.mark.parametrize("shape", ["native", "wrapper", "wrapper-total-only", "wrapper-components"])
def test_cli_signals_displays_partial_agy_usage(
    tmp_path: Path, mode: list[str], shape: str
) -> None:
    if shape == "native":
        path = _native_session(tmp_path)
        total = 3660
    else:
        path = _wrapper_session(tmp_path)
        records = parse_trajectory(path)
        total = 1240
        if shape != "wrapper-components":
            records[-1]["usage"]["total_tokens"] = total
        if shape == "wrapper-total-only":
            records[-1]["usage"] = {"total_tokens": total}
        _write_jsonl(path, records)

    out = CliRunner().invoke(cli, ["signals", str(path), *mode])
    assert out.exit_code == 0, (out.output, out.exception)
    if mode:
        assert f"total={total}" in out.output
        assert "cache_create=0" in out.output
    else:
        assert f"Tokens: {total:,} total" in out.output
        assert "cache_create=0" in out.output
    # Display defaults must not fabricate measurements in extracted usage.
    assert "cache_creation_tokens" not in extract_from_path(path)["usage"]


def test_discovery_finds_native_compact_log_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compact = _native_session(tmp_path)
    (tmp_path / "brain" / "no-logs-yet").mkdir()
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    assert discover_agy_sessions(date(2026, 12, 1), date(2026, 12, 31)) == [compact]
    assert discover_agy_sessions(date(2026, 11, 1), date(2026, 11, 30)) == []
    assert session_date_from_path("agy", compact) == date(2026, 12, 6)
    assert extract_session_name("agy", compact) == UUID[:8]


def test_cli_discover_lists_agy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compact = _native_session(tmp_path)
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    monkeypatch.setattr(
        "gptme_sessions.discovery.discover_agy_sessions", lambda start, end: [compact]
    )
    out = CliRunner().invoke(
        cli,
        ["--sessions-dir", str(tmp_path / "store"), "discover", "--harness", "agy", "--json"],
    )
    assert out.exit_code == 0, out.output
    assert '"harness": "agy"' in out.output
    assert str(compact) in out.output


def test_index_reindexes_when_only_full_companion_changes(tmp_path: Path) -> None:
    compact = _native_session(tmp_path)
    index = tmp_path / "index" / "index.db"
    first = build_index(path=index, paths=[compact])
    assert first.indexed == 1
    hits = search_index("remainder", path=index).results
    assert [r.session_id for r in hits] == [UUID]

    full = compact.with_name("transcript_full.jsonl")
    events = _native_events(truncated=False)
    events[2]["content"] = "first 20 chars only, now ending with zeppelin"
    _write_jsonl(full, events)
    stat = full.stat()
    os.utime(full, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    second = build_index(path=index, paths=[compact])
    assert second.indexed == 1 and second.unchanged == 0
    assert [r.session_id for r in search_index("zeppelin", path=index).results] == [UUID]


def test_post_session_records_agy_and_round_trips(tmp_path: Path) -> None:
    compact = _native_session(tmp_path)
    store_dir = tmp_path / "store"
    out = CliRunner().invoke(
        cli,
        [
            "--sessions-dir",
            str(store_dir),
            "post-session",
            "--harness",
            "agy",
            "--trajectory",
            str(compact),
            "--json",
        ],
    )
    assert out.exit_code == 0, out.output
    (record,) = SessionStore(sessions_dir=store_dir).load_all()
    assert record.harness == "agy"
    assert record.model == MODEL
    assert record.input_tokens == 1300
    assert record.output_tokens == 160
    assert record.trajectory_path and record.trajectory_path.endswith("transcript.jsonl")


def test_session_name_requires_native_layout(tmp_path: Path) -> None:
    assert extract_session_name("agy", _wrapper_session(tmp_path)) is None
    assert read_transcript(_wrapper_session(tmp_path)).session_name is None
    assert extract_session_name("agy", Path("/x.jsonl")) is None


@pytest.mark.parametrize("archived", [False, True])
def test_index_tracks_independent_companion_mtime(tmp_path: Path, archived: bool) -> None:
    compact = _native_session(tmp_path)
    if archived:
        archived_path = tmp_path / "archive" / "saved.jsonl"
        _write_jsonl(archived_path, _native_events(truncated=True))
        _write_jsonl(
            archived_path.with_name("transcript_full.jsonl"), _native_events(truncated=False)
        )
        compact = archived_path
    full = compact.with_name("transcript_full.jsonl")
    os.utime(compact, ns=(200_000_000_000, 200_000_000_000))
    os.utime(full, ns=(100_000_000_000, 100_000_000_000))
    index = tmp_path / "index.db"
    assert build_index(path=index, paths=[compact]).indexed == 1
    assert search_index("remainder", path=index).results
    events = _native_events(truncated=False)
    events[2]["content"] = FULL.replace("remainder", "zeppelinX")
    old_size = full.stat().st_size
    _write_jsonl(full, events)
    assert full.stat().st_size == old_size
    os.utime(full, ns=(150_000_000_000, 150_000_000_000))
    second = build_index(path=index, paths=[compact])
    assert second.indexed == 1 and second.unchanged == 0
    assert search_index("zeppelinX", path=index).results
    assert not search_index("remainder", path=index).results


def test_sync_refreshes_growing_agy_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compact = _native_session(tmp_path, full=False)
    events = _native_events(truncated=False)[:2]
    _write_jsonl(compact, events)
    monkeypatch.setattr(
        "gptme_sessions.cli._discover_all",
        lambda **kw: [
            {
                "path": compact,
                "harness": "agy",
                "model": MODEL,
                "session_date": date(2026, 12, 6),
            }
        ],
    )
    store_dir = tmp_path / "store"
    args = ["--sessions-dir", str(store_dir), "sync", "--signals"]
    runner = CliRunner()
    first = runner.invoke(cli, args)
    assert first.exit_code == 0, (first.output, first.exception)
    store = SessionStore(sessions_dir=store_dir)
    (before,) = store.load_all()
    assert before.outcome == "noop"
    assert before.input_tokens == 1000
    more = _native_events(truncated=False)[3:]
    more[0]["tool_calls"].append({"name": "write_file", "args": {"Path": "/w/src/other.py"}})
    _write_jsonl(compact, events + more)
    second = runner.invoke(cli, args)
    assert second.exit_code == 0, (second.output, second.exception)
    (after,) = store.load_all()
    assert after.outcome == "productive"
    assert after.input_tokens == 1300
    assert after.duration_seconds == 7
    assert set(after.deliverables) == {"/w/src/parser.py", "/w/src/other.py"}
    assert after.trajectory_revision != before.trajectory_revision
    monkeypatch.setattr(
        "gptme_sessions.cli.extract_from_path", lambda p: pytest.fail("unchanged re-extracted")
    )
    third = runner.invoke(cli, args)
    assert third.exit_code == 0, (third.output, third.exception)
    assert "1 unchanged" in third.output


def test_sync_refreshes_companion_and_preserves_annotations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compact = _native_session(tmp_path)
    events = _native_events(truncated=True)
    events[3]["truncated_fields"] = ["tool_calls"]
    events[3]["tool_calls"] = []
    _write_jsonl(compact, events)
    monkeypatch.setattr(
        "gptme_sessions.cli._discover_all",
        lambda **kw: [
            {"path": compact, "harness": "agy", "model": MODEL, "session_date": date(2026, 12, 6)}
        ],
    )
    store_dir = tmp_path / "store"
    args = ["--sessions-dir", str(store_dir), "sync", "--signals"]
    runner = CliRunner()
    assert runner.invoke(cli, args).exit_code == 0
    store = SessionStore(sessions_dir=store_dir)
    (before,) = store.load_all()
    before.outcome = "failed"
    before.token_count = 99
    before.annotated_fields = ["outcome", "token_count"]
    store.rewrite([before])
    full = compact.with_name("transcript_full.jsonl")
    events = _native_events(truncated=False)
    events[3]["tool_calls"].append({"name": "write_file", "args": {"Path": "/w/new.py"}})
    _write_jsonl(full, events)
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, (result.output, result.exception)
    (after,) = store.load_all()
    assert "/w/new.py" in after.deliverables
    assert after.outcome == "failed"
    assert after.token_count == 99
    assert after.trajectory_revision != before.trajectory_revision


def test_agy_backfill_fields_are_ones_agy_emits(tmp_path: Path) -> None:
    # A listed field agy never emits would stay None and force re-extraction
    # on every ``sync --signals``.
    usage = extract_usage_agy(parse_trajectory(_native_session(tmp_path)))
    fields = _usage_backfill_fields("agy")
    assert fields == ()  # Missing optional counters do not trigger endless backfill.
    assert set(fields) <= set(usage)


def test_cli_signals_shows_unknown_duration_without_two_timestamps(tmp_path: Path) -> None:
    """A single-step log has no measurable duration: say so, don't print ``Nones``."""
    path = tmp_path / "brain" / UUID / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(path, _native_events(truncated=True)[:1])
    assert extract_from_path(path)["session_duration_s"] is None

    out = CliRunner().invoke(cli, ["signals", str(path)])
    assert out.exit_code == 0, (out.output, out.exception)
    assert "Duration: unknown" in out.output
    assert "Nones" not in out.output


def _planner(calls: list[tuple[str, dict]], idx: int = 1) -> dict:
    return {
        "step_index": idx,
        "type": "PLANNER_RESPONSE",
        "tool_calls": [{"name": n, "args": a} for n, a in calls],
    }


def _generic(content: str, idx: int = 2) -> dict:
    return {"step_index": idx, "type": "GENERIC", "status": "DONE", "content": content}


def _background(description: str) -> str:
    return (
        "Created At: 2026-12-26T06:38:30Z\n"
        "Tool is running as a background task with task id: s/task-1\n"
        f"Task Description: {description}"
    )


def _pairs(messages) -> list[tuple[str | None, str | None]]:
    return [(m.tool_name or m.role, m.tool_call_id) for m in messages if m.tool_call_id is not None]


def test_native_agy_pairs_several_calls_in_one_step_in_order() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            {"type": "USER_INPUT", "content": "go"},
            _planner(
                [
                    ("read_file", {"Path": '"/a"'}),
                    ("run_command", {"CommandLine": '"ls"'}),
                ]
            ),
            _generic("contents of a"),
            _generic(_background("ls") + "\nLog output:\nfoo"),
            _planner([("read_file", {"Path": '"/b"'})]),
            _generic("contents of b"),
        ]
    )
    calls = [m for m in msgs if m.tool_name]
    results = [m for m in msgs if m.role == "tool_result"]
    assert [c.tool_call_id for c in calls] == ["seq-1", "seq-2", "seq-3"]
    assert [r.tool_call_id for r in results] == ["seq-1", "seq-2", "seq-3"]
    assert results[1].content.endswith("foo")


def test_native_agy_log_cut_after_a_call_pairs_what_it_has() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            {"type": "USER_INPUT", "content": "go"},
            _planner([("read_file", {"Path": '"/a"'})]),
            _generic("a"),
            _planner([("read_file", {"Path": '"/b"'}), ("read_file", {"Path": '"/c"'})]),
            _generic("b"),
        ]
    )
    assert _pairs(msgs) == [
        ("read_file", "seq-1"),
        ("tool_result", "seq-1"),
        ("read_file", "seq-2"),
        ("tool_result", "seq-2"),
    ]
    assert msgs[-1].role == "tool_result" and msgs[-1].tool_call_id == "seq-2"
    assert [m.tool_call_id for m in msgs if m.tool_name][-1] is None


def test_native_agy_unanswered_call_mid_log_drops_pairing_for_the_rest() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            {"type": "USER_INPUT", "content": "go"},
            _planner([("read_file", {"Path": '"/a"'})]),
            _generic("a"),
            _planner([("read_file", {"Path": '"/b"'}), ("read_file", {"Path": '"/c"'})]),
            _generic("b"),
            _planner([("read_file", {"Path": '"/d"'})]),
            _generic("d"),
        ]
    )
    # Step 2 lost a result: its surviving pair is unreliable, and so is everything after.
    assert [m.tool_call_id for m in msgs if m.tool_call_id] == ["seq-1", "seq-1"]


def test_native_agy_result_quoting_another_command_drops_pairing() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            {"type": "USER_INPUT", "content": "go"},
            _planner([("run_command", {"CommandLine": '"git status"'})]),
            _generic(_background("git status")),
            _planner([("run_command", {"CommandLine": '"pytest -q"'})]),
            _generic(_background("gh pr list --state open")),
            _planner([("read_file", {"Path": '"/x"'})]),
            _generic("x"),
        ]
    )
    assert [m.tool_call_id for m in msgs if m.tool_call_id] == ["seq-1", "seq-1"]
    # The step that broke the pairing loses its ids too: the call it made and the
    # result that contradicted it are both unlinked, as is everything after.
    broken = [m for m in msgs if m.tool_name == "run_command"][1]
    assert broken.tool_input == {"CommandLine": '"pytest -q"'}
    assert broken.tool_call_id is None
    assert [m.tool_call_id for m in msgs if m.role == "tool_result"] == ["seq-1", None, None]


def test_native_agy_contradiction_is_found_in_a_full_agy_background_header() -> None:
    """The header as agy writes it (recorded 2026-12-17, all 3,145 background
    results in 620 local transcripts have this shape): the quoted command sits on
    the line right after the marker, followed by the log location and the output.
    """
    from gptme_sessions.agy_transcript import normalize_agy

    def background(command: str) -> str:
        return (
            "Created At: 2026-12-17T10:23:28Z\n"
            "Tool is running as a background task with task id: 002c5313/task-14\n"
            f"Task Description: {command}\n"
            "Task logs are available at: file:///brain/002c5313/.system_generated/tasks/task-14.log\n"
            "Log output:\n<truncated 2 lines>\nTask Description: git status\r\n"
        )

    matching = normalize_agy(
        [
            _planner([("run_command", {"CommandLine": '"cargo test -j 2"'})]),
            _generic(background("cargo test -j 2")),
        ]
    )
    assert [m.tool_call_id for m in matching] == ["seq-1", "seq-1"]

    contradicting = normalize_agy(
        [
            _planner([("run_command", {"CommandLine": '"cargo test -j 2"'})]),
            _generic(background("npm run build")),
        ]
    )
    assert [m.tool_call_id for m in contradicting] == [None, None]


def test_native_agy_schedule_result_quoting_a_timer_is_not_a_contradiction() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            {"type": "USER_INPUT", "content": "go"},
            _planner([("schedule", {"Seconds": "120"})]),
            _generic(_background("Timer: 2m, Prompt: check the build")),
        ]
    )
    assert [m.tool_call_id for m in msgs if m.tool_call_id] == ["seq-1", "seq-1"]


def test_native_agy_extra_result_without_a_call_is_not_paired() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            {"type": "USER_INPUT", "content": "go"},
            _generic("orphan"),
            _planner([("read_file", {"Path": '"/x"'})]),
            _generic("x"),
        ]
    )
    assert not any(m.tool_call_id for m in msgs)


def test_native_agy_empty_result_answers_its_call() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            _planner([("write_file", {"Path": '"/a"'}), ("read_file", {"Path": '"/b"'})]),
            _generic(""),
            _generic("contents of b"),
        ]
    )
    results = [m for m in msgs if m.role == "tool_result"]
    assert [(m.content, m.tool_call_id) for m in results] == [
        ("", "seq-1"),
        ("contents of b", "seq-2"),
    ]


def test_native_agy_output_that_mentions_a_task_description_keeps_the_pair() -> None:
    from gptme_sessions.agy_transcript import normalize_agy

    msgs = normalize_agy(
        [
            _planner([("run_command", {"CommandLine": '"cat old.log"'})]),
            _generic("Created At: x\nCompleted At: y\n" + _background("git status")),
        ]
    )
    assert [m.tool_call_id for m in msgs] == ["seq-1", "seq-1"]
