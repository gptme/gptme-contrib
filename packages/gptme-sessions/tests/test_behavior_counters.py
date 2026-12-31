"""Behavior counters: 20 made-up Claude Code transcripts, one situation each."""

from __future__ import annotations

import json
import re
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
    configured_settings,
    count_record,
    harness_version,
    one_per_session,
)
from gptme_session_records.post_session import _write_behavior_row
from gptme_session_records.store import SessionStore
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


def test_backfill_counts_unknown_launches_again_once_the_parser_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without tree-sitter-bash the launch count is unknown; that row must not be
    stamped final (78501ce18d51)."""
    history = BehaviorHistory(tmp_path)
    record = _record("a", CASES / "search-slow.jsonl")
    with monkeypatch.context() as m:
        m.setattr("gptme_session_records.ephemeral_launches._PARSER", None)
        assert backfill([record], history) == (1, 0)
        assert backfill([record], history) == (0, 0)  # still unknown: nothing new
        held = history.current()["a"]
        assert held.counters["ephemeral_launches"] is None
        assert "ephemeral_launches" not in held.versions
        # The transcript is gone: unrecountable, but not a failure to report.
        assert backfill([_record("a", tmp_path / "missing.jsonl")], history) == (0, 0)
    assert backfill([record], history) == (1, 0)  # parser is back
    counted = history.current()["a"]
    assert counted.counters["ephemeral_launches"] is not None
    assert counted.versions == VERSIONS


def test_backfill_does_not_recount_a_transcript_the_launch_parser_fails_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parser is there and would fail again: the row is final, without a value."""

    def fail(*_: object) -> None:
        raise RecursionError

    history = BehaviorHistory(tmp_path)
    record = _record("a", CASES / "search-slow.jsonl")
    monkeypatch.setattr("gptme_session_records.behavior_counters.ephemeral_launches", fail)
    assert backfill([record], history) == (1, 0)
    held = history.current()["a"]
    assert held.counters["ephemeral_launches"] is None
    assert held.versions == VERSIONS
    monkeypatch.setattr(
        "gptme_session_records.behavior_history.count_record",
        lambda *_: pytest.fail("counted again"),
    )
    assert backfill([record], history) == (0, 0)


def test_backfill_does_not_report_pruned_transcripts_for_a_newly_added_counter(
    tmp_path: Path,
) -> None:
    """A row that only lacks a counter added later cannot be recounted without its
    transcript; that is not a failure to report on every later run."""
    history = BehaviorHistory(tmp_path)
    record = _record("a", CASES / "search-slow.jsonl")
    backfill([record], history)
    old = history.current()["a"]
    old.versions = {k: v for k, v in old.versions.items() if k != "ephemeral_launches"}
    old.at = "2026-01-01T00:00:00+00:00"
    history.path.write_text(json.dumps(old.to_row()) + "\n")
    gone = _record("a", tmp_path / "missing.jsonl")
    assert backfill([gone], history) == (0, 0)
    old.versions["slow_searches"] = "slow-searches-v0"
    history.path.write_text(json.dumps(old.to_row()) + "\n")
    assert backfill([gone], history) == (0, 1)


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


@pytest.mark.parametrize(
    ("line", "version"),
    [
        ({"sessionId": "s", "type": "user", "version": "2.1.358"}, "2.1.358"),
        ({"type": "session_meta", "payload": {"cli_version": "0.177.3"}}, "0.177.3"),
        (
            {
                "role": "system",
                "content": "You are Bob, an agent running in gptme v0.41.1+cdecd05e, a",
            },
            "0.41.1+cdecd05e",
        ),
        ({"role": "user", "content": "an agent running in gptme v0.41.1, really"}, None),
        ({"type": "tool_call", "version": "7"}, None),
    ],
)
def test_harness_version(tmp_path: Path, line: dict, version: str | None) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text("not json\n[]\n" + json.dumps(line) + "\n")
    assert harness_version(path) == version


def test_rows_say_when_and_what_kind_of_run(tmp_path: Path) -> None:
    """A row from before these fields is counted again; one that has them is not."""
    history = BehaviorHistory(tmp_path)
    record = _record("a", CASES / "search-slow.jsonl")
    record.run_type = "autonomous"
    backfill([record], history)
    row = history.current()["a"]
    assert row.started_at and row.run_type == "autonomous"
    bare = {k: v for k, v in row.to_row().items() if k not in ("started_at", "run_type")}
    history.path.write_text(json.dumps(bare) + "\n")
    assert backfill([record], history) == (1, 0)
    assert history.current()["a"].started_at == row.started_at
    assert backfill([record], history) == (0, 0)

    history.path.write_text(json.dumps(bare) + "\n")
    record.trajectory_path = str(tmp_path / "pruned.jsonl")
    assert backfill([record], history) == (0, 0)  # it has a current row, so not missing


def test_the_time_of_the_record_is_not_a_start(tmp_path: Path) -> None:
    undated = tmp_path / "t.jsonl"
    undated.write_text(
        json.dumps({"type": "user", "sessionId": "s", "message": {"role": "user", "content": "x"}})
        + "\n"
    )
    record = _record("a", undated)
    assert record.timestamp
    row = count_record(record)
    assert row is not None and row.started_at is None
    history = BehaviorHistory(tmp_path / "sessions")
    assert backfill([record], history) == (1, 0)
    assert backfill([record], history) == (0, 0)  # finished, though it has no start
    old = {k: v for k, v in row.to_row().items() if k != "started_at"}
    history.path.write_text(json.dumps(old) + "\n")
    assert backfill([record], history) == (1, 0)  # from before the field
    assert backfill([record], history) == (0, 0)


def test_an_agent_sets_its_own_phrases_and_can_switch_rows_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.toml"
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(config))
    transcript = tmp_path / "t.jsonl"
    rows = [
        ("user", "2026-12-01T10:00:00Z", "Stop by 11.00Z"),
        ("assistant", "2026-12-01T10:30:00Z", "done"),
    ]
    transcript.write_text(
        "".join(
            json.dumps(
                {"type": r, "sessionId": "s", "timestamp": t, "message": {"role": r, "content": c}}
            )
            + "\n"
            for r, t, c in rows
        )
    )
    record = _record("a", transcript)
    row = count_record(record)
    assert row is not None and row.counters["minutes_left"]["minutes"] is None
    history = BehaviorHistory(tmp_path)
    assert backfill([record], history) == (1, 0)
    config.write_text("[behavior]\ndeadline_pattern = 'Stop by (\\d\\d)\\.(\\d\\d)Z'\n")
    row = count_record(record)
    assert row is not None and row.counters["minutes_left"]["minutes"] == 30
    assert backfill([record], history) == (1, 0)  # other phrases: counted again, once
    assert history.current()["a"].counters["minutes_left"]["minutes"] == 30
    assert backfill([record], history) == (0, 0)
    for groups in ("(Stop) by (\\d\\d)", "(\\d\\d):|Stop(x)? by"):  # no two numbers
        config.write_text(f"[behavior]\ndeadline_pattern = '{groups}'\n")
        row = count_record(record)
        assert row is not None and row.counters["minutes_left"]["minutes"] is None
    config.write_text("[behavior]\nqueue_pattern = ''\n")  # matches every command
    assert configured_settings().queue_pattern.pattern == ""
    config.write_text("")
    assert backfill([record], history) == (1, 0)
    assert history.current()["a"].counters["minutes_left"]["minutes"] is None

    store = SessionStore(sessions_dir=tmp_path / "sessions")
    _write_behavior_row(store, record)
    assert set(store.behavior_history().current()) == {"a"}
    store.behavior_history().path.unlink()
    for text in ("", "[[roots]]\n"):  # also with a mistake elsewhere in the file
        config.write_text(text + "[behavior]\nenabled = false\n")
        _write_behavior_row(store, record)
        assert not store.behavior_history().path.exists()


def test_a_prompt_that_gives_a_duration_counts_from_that_prompt() -> None:
    def left(prompt: str, end: str, settings: BehaviorSettings) -> dict:
        messages = [
            NormalizedMessage(role="user", content=prompt, timestamp="2026-12-01T23:40:00Z"),
            NormalizedMessage(role="user", content="You have 5 minutes", timestamp=end),
        ]
        return minutes_left(messages, settings)

    own = BehaviorSettings(duration_pattern=re.compile(r"You have ~?(\d+) minutes"))
    early = left("You have ~50 minutes.", "2026-12-02T00:10:00Z", own)
    assert (early["minutes"], early["stopped_early"]) == (20, True)  # past midnight, first phrase
    late = left("You have 50 minutes", "2026-12-02T00:40:00Z", own)
    assert (late["minutes"], late["stopped_early"]) == (-10, False)
    both = left("You have 50 minutes. Soft deadline: **00:20 UTC", "2026-12-02T00:10:00Z", own)
    assert both["minutes"] == 10  # the clock time wins
    unset = left("You have 50 minutes", "2026-12-02T00:10:00Z", BehaviorSettings())
    assert unset["minutes"] is None and unset["stopped_early"] is None
    assert own.fingerprint() and BehaviorSettings().fingerprint() is None

    def resumed(prompt_at: str | None) -> float | None:
        messages = [
            NormalizedMessage(role="user", content="Hello", timestamp="2026-11-30T10:00:00Z"),
            NormalizedMessage(role="user", content="You have 50 minutes", timestamp=prompt_at),
            NormalizedMessage(role="assistant", content="Ok", timestamp="2026-12-01T10:01:00Z"),
            NormalizedMessage(role="assistant", content="Done", timestamp="2026-12-01T10:40:00Z"),
        ]
        return minutes_left(messages, own)["minutes"]

    assert resumed("2026-12-01T10:00:00Z") == 10  # not from the day before
    assert resumed(None) == 11  # no time of its own: from the next message


@pytest.mark.parametrize("caller", ["count_record", "backfill"])
@pytest.mark.parametrize("settings", [None, BehaviorSettings()])
@pytest.mark.parametrize(
    "invalid", ["[[roots]]\n", "typo = true\n", "[behavior]\nenabled = 'no'\n"]
)
def test_behavior_config_errors_are_not_missing_transcripts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    settings: BehaviorSettings | None,
    invalid: str,
) -> None:
    from gptme_sessions.config import ConfigError

    config = tmp_path / "config.toml"
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(config))
    config.write_text(invalid)
    record = _record("a", CASES / "search-slow.jsonl")
    history = BehaviorHistory(tmp_path / "sessions")
    with pytest.raises(ConfigError, match="config.toml"):
        if caller == "backfill":
            backfill([record], history, settings=settings)
        else:
            count_record(record, settings=settings)
    assert not history.path.exists()


@pytest.mark.parametrize("settings", [None, BehaviorSettings()])
def test_backfill_and_direct_count_respect_behavior_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: BehaviorSettings | None
) -> None:
    config = tmp_path / "config.toml"
    monkeypatch.setenv("GPTME_SESSIONS_CONFIG", str(config))
    record = _record("a", CASES / "search-slow.jsonl")
    missing = _record("gone", tmp_path / "missing.jsonl")
    history = BehaviorHistory(tmp_path / "sessions")

    # The same inputs write a row by default, but none after opting out.
    assert backfill([record, missing], history, settings=settings) == (1, 1)
    history.path.unlink()
    config.write_text("[behavior]\nenabled = false\n")
    assert count_record(record, settings=settings) is None
    assert backfill([record, missing], history, settings=settings) == (0, 0)
    assert not history.path.exists()
