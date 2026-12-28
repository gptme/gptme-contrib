"""Behavior counters: 20 made-up Claude Code transcripts, one situation each."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from gptme_session_records.behavior_counters import (
    QUEUE_LOOKBACK_CALLS,
    VERSIONS,
    BehaviorSettings,
    _sleeps_in_loop,
    blocked_waiting,
    count_transcript,
    failed_calls,
    minutes_left,
    slow_searches,
)
from gptme_session_records.behavior_history import (
    BehaviorHistory,
    BehaviorRow,
    backfill,
    one_per_session,
)
from gptme_sessions.record import SessionRecord
from gptme_sessions.transcript import NormalizedMessage

CASES = Path(__file__).parent / "fixtures" / "behavior-counters"
EXPECTED = json.loads((CASES / "expected.json").read_text())


def _flat(name: str) -> dict:
    c = count_transcript(CASES / f"{name}.jsonl", "claude-code")
    s = c.slow_searches or {}
    return {
        "slow_searches": s.get("count", 0),
        "slow_search_seconds": s.get("seconds", 0),
        "minutes_left": c.minutes_left["minutes"],
        "queue_checked_late": c.minutes_left["queue_checked_late"],
        "blocked_seconds": c.blocked_waiting["seconds"],
        "calls": c.failed_calls["calls"],
        "failed_calls": c.failed_calls["failed"],
        "auto_compactions": c.auto_compaction["count"],
    }


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_case(name: str) -> None:
    got = _flat(name)
    want = {k: v for k, v in EXPECTED[name].items() if k != "why"}
    assert {k: got[k] for k in want} == want, EXPECTED[name]["why"]


def test_auto_compaction_keeps_tokens() -> None:
    c = count_transcript(CASES / "compact-auto.jsonl", "claude-code")
    assert c.auto_compaction["count"] == 1
    assert c.auto_compaction["tokens_before"] == [368000]


def test_codex_has_no_slow_search_value() -> None:
    c = count_transcript(CASES / "search-slow.jsonl", "codex")
    assert c.slow_searches is None


def test_every_counter_has_a_version() -> None:
    c = count_transcript(CASES / "search-slow.jsonl", "claude-code")
    assert c.versions == VERSIONS


def _record(session_id: str, path: Path) -> SessionRecord:
    return SessionRecord(session_id=session_id, harness="claude-code", trajectory_path=str(path))


def test_history_one_row_per_session_and_idempotent(tmp_path: Path) -> None:
    history = BehaviorHistory(tmp_path)
    records = [_record("a", CASES / "search-slow.jsonl"), _record("b", CASES / "stop-early.jsonl")]
    assert backfill(records, history) == (2, 0)
    assert backfill(records, history) == (0, 0)  # already has rows
    rows = history.current()
    assert set(rows) == {"a", "b"}
    assert rows["a"].counters["slow_searches"]["count"] == 1
    assert rows["a"].counters["slow_searches"]["version"] == VERSIONS["slow_searches"]
    assert history.append([rows["a"]]) == 0  # an unchanged row is not written again


def test_add_does_not_read_the_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every session adds a row, so the cost must not grow with the file."""
    history = BehaviorHistory(tmp_path)
    monkeypatch.setattr(history, "load", lambda: pytest.fail("read the history"))
    row = BehaviorRow("a", "claude-code", "m", "high", {})
    history.add([row])
    history.add([row])
    monkeypatch.undo()
    assert history.current() == {"a": row}


def test_backfill_counts_records_without_transcript(tmp_path: Path) -> None:
    history = BehaviorHistory(tmp_path)
    assert backfill([_record("gone", tmp_path / "missing.jsonl")], history) == (0, 1)


def test_backfill_finds_a_moved_transcript(tmp_path: Path) -> None:
    history = BehaviorHistory(tmp_path)
    moved = _record("moved", tmp_path / "search-slow.jsonl")
    found = backfill([moved], history, locate=lambda r: CASES / Path(r.trajectory_path or "").name)
    assert found == (1, 0)


@pytest.mark.parametrize("harness", ["claude-code", "codex"])
@pytest.mark.parametrize("older", [{"slow_searches": "slow-searches-v0"}, {"slow_searches": None}])
def test_backfill_recounts_rows_of_an_older_version(
    tmp_path: Path, harness: str, older: dict
) -> None:
    """Also when the counter had no value (codex) or did not exist yet."""
    history = BehaviorHistory(tmp_path)
    record = _record("a", CASES / "search-slow.jsonl")
    record.harness = harness
    backfill([record], history)
    old = history.current()["a"]
    old.versions = {k: v for k, v in (old.versions | older).items() if v}
    old.at = "2026-01-01T00:00:00+00:00"
    history.path.write_text(json.dumps(old.to_row()) + "\n")
    assert backfill([record], history) == (1, 0)
    assert history.current()["a"].versions == VERSIONS
    assert backfill([record], history) == (0, 0)


@pytest.mark.parametrize(
    ("command", "in_loop"),
    [
        ("for f in a b; do echo $f; done && sleep 5 && pytest", False),
        ("until gh pr checks 1; do sleep 30; done", True),
        ("while :; do echo done; sleep 5; done", True),
        ("while :; do for f in a b; do echo $f; done; sleep 5; done", True),
        ("for f in a b\ndo\n  echo $f\ndone\nsleep 5", False),
    ],
)
def test_only_a_sleep_inside_the_loop_counts_as_one(command: str, in_loop: bool) -> None:
    assert _sleeps_in_loop(command) is in_loop


def _call(command: str, n: int, at: str) -> NormalizedMessage:
    return NormalizedMessage(
        role="assistant",
        content="",
        timestamp=at,
        tool_name="Bash",
        tool_input={"command": command},
        tool_call_id=f"c{n}",
    )


@pytest.mark.parametrize(
    ("command", "end", "blocked"),
    [
        ("for f in a b; do echo $f; done; sleep 5; pytest", "2026-01-01T00:10:00Z", 5),
        ("sleep 1m; pytest", "2026-01-01T00:10:00Z", 60),
        ("sleep 2.5 && sleep 1.5s; pytest", "2026-01-01T00:10:00Z", 4),
        (
            "while true; do for x in a b; do echo $x; done; sleep 30; done",
            "2026-01-01T00:05:00Z",
            300,
        ),
    ],
)
def test_waiting_time_of_a_command(command: str, end: str, blocked: int) -> None:
    result = NormalizedMessage(
        role="tool_result", content="", timestamp=end, tool_result="ok", tool_call_id="c0"
    )
    got = blocked_waiting([_call(command, 0, "2026-01-01T00:00:00Z"), result])
    assert got["seconds"] == blocked


@pytest.mark.parametrize(
    ("calls_after", "late"), [(QUEUE_LOOKBACK_CALLS - 1, True), (QUEUE_LOOKBACK_CALLS, False)]
)
def test_late_queue_look_is_one_of_the_last_calls(calls_after: int, late: bool) -> None:
    commands = ["gptodo status"] + ["ls"] * calls_after
    messages = [_call(c, n, "2026-01-01T00:00:00Z") for n, c in enumerate(commands)]
    assert minutes_left(messages, BehaviorSettings())["queue_checked_late"] is late


def test_only_a_timed_completion_ends_a_background_search() -> None:
    def said(role: str, content: str, at: str | None) -> NormalizedMessage:
        return NormalizedMessage(role=role, content=content, timestamp=at, tool_call_id="c0")

    messages = [
        _call("find / -name x", 0, "2026-01-01T00:00:00Z"),
        said("tool_result", "moved to the background (ID: b1)", "2026-01-01T00:00:10Z"),
        said("user", "b1 completed", None),
        said("user", "b1 is still running", "2026-01-01T00:00:20Z"),
        said("user", "b1 completed", "2026-01-01T00:01:00Z"),
    ]
    assert slow_searches(messages, "claude-code") == {"count": 1, "seconds": 60}


@pytest.mark.parametrize(("chars", "blocked"), [("", 10), ("y\n", 0)])
def test_an_empty_write_stdin_is_a_poll(chars: str, blocked: int) -> None:
    call = _call("", 0, "2026-01-01T00:00:00Z")
    call = replace(call, tool_name="write_stdin", tool_input={"session_id": 1, "chars": chars})
    result = NormalizedMessage(
        role="tool_result", content="ok", timestamp="2026-01-01T00:00:10Z", tool_call_id="c0"
    )
    assert blocked_waiting([call, result])["seconds"] == blocked


def test_parallel_waits_count_once() -> None:
    def result(n: int, at: str) -> NormalizedMessage:
        return NormalizedMessage(
            role="tool_result", content="ok", timestamp=at, tool_call_id=f"c{n}"
        )

    messages = [
        _call("sleep 30", 0, "2026-01-01T00:00:00Z"),
        _call("sleep 40", 1, "2026-01-01T00:00:00Z"),
        result(0, "2026-01-01T00:00:30Z"),
        result(1, "2026-01-01T00:00:40Z"),
        _call("sleep 5", 2, "2026-01-01T00:01:00Z"),
        result(2, "2026-01-01T00:01:05Z"),
    ]
    assert blocked_waiting(messages)["seconds"] == 45


def test_a_search_for_write_stdin_is_not_a_poll() -> None:
    result = NormalizedMessage(
        role="tool_result", content="ok", timestamp="2026-01-01T00:00:40Z", tool_call_id="c0"
    )
    call = _call("grep -rn write_stdin packages/", 0, "2026-01-01T00:00:00Z")
    assert blocked_waiting([call, result])["seconds"] == 0


@pytest.mark.parametrize(
    ("body", "failed"),
    [
        ("Command exited with code 2.\n\nCommand output:\nusage: x", 1),
        ("Executed code block.\n\n**Job #9** - Finished (exit code: 1) (3.3s)", 1),
        ("some output\nExit code: 1", 1),
        ("Command exited with code 0.", 0),
        ("abc123 fix: handle exit code 2\ndef456 docs: x", 0),
        ("mypy....Failed\n- hook id: mypy\n- exit code: 1\n\nerror", 0),
        ("##[error]Process completed with exit code 1.", 0),
    ],
)
def test_only_the_harness_status_marks_a_failed_call(body: str, failed: int) -> None:
    result = NormalizedMessage(role="tool_result", content=body, timestamp=None, tool_call_id="c0")
    got = failed_calls([_call("x", 0, "2026-01-01T00:00:00Z"), result])
    assert got["failed"] == failed


def test_controller_and_worker_count_once(tmp_path: Path) -> None:
    history = BehaviorHistory(tmp_path)
    path = CASES / "search-slow.jsonl"
    backfill([_record("ctl1", path), _record("worker-1", path)], history)
    raw = [
        {"session_id": "ctl1", "execution_role": "controller", "child_session_ids": ["worker-1"]},
        {"session_id": "worker-1"},
    ]
    kept = one_per_session(history.current().values(), raw)
    assert [r.session_id for r in kept] == ["worker-1"]
    # a controller whose worker has no row stays
    only = [r for r in history.current().values() if r.session_id == "ctl1"]
    assert one_per_session(only, raw) == only


def test_row_roundtrip() -> None:
    row = BehaviorRow(
        "s", "claude-code", "m", "high", {"failed_calls": {"failed": 1, "version": "v"}}
    )
    assert BehaviorRow.from_row(row.to_row()) == row
