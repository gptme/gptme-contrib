"""Tests for wake_summary: wake noise and hook re-injection (ErikBjare/bob#2151)."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from gptme_sessions.cli import cli
from gptme_sessions.signals import extract_from_path
from gptme_sessions.wake_summary import summarize_wakes, weekly_trend

_TS = "2026-12-14T10:00:00.000Z"


def _prompt(text: str) -> dict:
    return {"type": "user", "timestamp": _TS, "message": {"role": "user", "content": text}}


def _wake(summary: str = 'Monitor event: "pr watcher"', *, origin: bool = True) -> dict:
    record = _prompt(
        f"<task-notification>\n<task-id>t1</task-id>\n<summary>{summary}</summary>\n"
        "<event>poll</event>\n</task-notification>"
    )
    if origin:
        record["origin"] = {"kind": "task-notification", "producer": "session-task"}
    return record


def _assistant(
    mid: str, *, tool: bool = False, cache_read: int = 1000, new_input: int = 10
) -> dict:
    content = (
        [{"type": "tool_use", "id": f"tu-{mid}", "name": "Bash", "input": {"command": "ls"}}]
        if tool
        else [{"type": "text", "text": "Nothing to do."}]
    )
    return {
        "type": "assistant",
        "timestamp": _TS,
        "message": {
            "id": mid,
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "usage": {
                "input_tokens": new_input,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": 5,
                "output_tokens": 7,
            },
        },
    }


def _tool_result(mid: str) -> dict:
    return {
        "type": "user",
        "timestamp": _TS,
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"tu-{mid}", "content": "ok"}],
        },
    }


def _hook(text: str, event: str = "UserPromptSubmit") -> dict:
    return {
        "type": "attachment",
        "timestamp": _TS,
        "attachment": {
            "type": "hook_additional_context",
            "content": [text],
            "hookName": event,
            "hookEvent": event,
        },
    }


def _session() -> list[dict]:
    memory = "## Relevant Memory\n" + "x" * 400
    return [
        _prompt("Watch the release PRs."),
        _hook(memory),
        _assistant("m1", tool=True),
        _tool_result("m1"),  # continues the human turn, not a new one
        _assistant("m2"),
        # No-op wake: split assistant records share one message id and usage.
        _wake(),
        _hook(memory),
        _assistant("m3", cache_read=5000, new_input=20),
        _assistant("m3", cache_read=5000, new_input=20),
        # Productive wake.
        _wake('Agent "review" finished'),
        _hook("## Live fleet\nfresh"),
        _assistant("m4", tool=True),
        _tool_result("m4"),
        _assistant("m5"),
    ]


def test_counts_noop_wakes_and_their_tokens() -> None:
    summary = summarize_wakes(_session())

    assert summary["user_turns"] == 3
    assert summary["wake_turns"] == 2
    assert summary["wake_sources"] == {"monitor": 1, "agent": 1}
    assert summary["noop_wakes"] == 1
    assert summary["noop_wake_ratio"] == 0.5
    # m3 counted once despite two records.
    assert summary["noop_wake_cache_read_tokens"] == 5000
    assert summary["noop_wake_new_input_tokens"] == 25
    assert summary["noop_wake_output_tokens"] == 7
    assert summary["noop_wake_hook_tokens"] == 105
    assert summary["wake_cache_read_tokens"] == 7000
    assert summary["api_requests"] == 5


def test_repeated_hook_text_is_counted_once_per_repeat() -> None:
    summary = summarize_wakes(_session())

    assert summary["hook_injections"] == 3
    assert summary["hook_repeated_injections"] == 1
    assert summary["hook_repeated_tokens"] == 105
    assert summary["hook_tokens_by_event"] == {"UserPromptSubmit": 210 + 5}
    # Identical text from a different hook event is not a repeat.
    other = summarize_wakes([_hook("same"), _hook("same", event="PreToolUse")])
    assert other["hook_repeated_injections"] == 0


def test_legacy_wake_without_origin_and_queued_notifications() -> None:
    queued = {
        "type": "attachment",
        "attachment": {
            "type": "queued_command",
            "prompt": "<task-notification><summary>Agent x</summary></task-notification>",
        },
    }
    summary = summarize_wakes(
        [_prompt("go"), _assistant("a", tool=True), queued, _wake(origin=False), _assistant("b")]
    )

    assert summary["wake_turns"] == 1
    assert summary["noop_wakes"] == 1
    assert summary["queued_notifications"] == 1


def test_wake_noise_threshold() -> None:
    def session(noop: int, busy: int) -> list[dict]:
        records = [_prompt("go")]
        for i in range(noop):
            records += [_wake(), _assistant(f"n{i}")]
        for i in range(busy):
            records += [_wake(), _assistant(f"b{i}", tool=True)]
        return records

    assert summarize_wakes(session(2, 3))["wake_noise"] is True
    assert summarize_wakes(session(1, 4))["wake_noise"] is False
    # Too few wakes to judge, even when every one was a no-op.
    assert summarize_wakes(session(4, 0))["wake_noise"] is False
    assert summarize_wakes([_prompt("go"), _assistant("a")])["noop_wake_ratio"] is None


def _write(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def test_extract_from_path_attaches_wake_summary(tmp_path: Path) -> None:
    traj = _write(tmp_path / "proj" / "sess-1.jsonl", _session())

    result = extract_from_path(traj)

    assert result["format"] == "claude_code"
    assert result["wake_summary"]["noop_wakes"] == 1


def test_wake_signals_cli_jsonl_and_summary(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _write(proj / "sess-1.jsonl", _session())
    _write(proj / "sess-1" / "subagents" / "agent-a.jsonl", [_wake(), _assistant("c")])
    archive = tmp_path / "archive"
    _write(archive / "sess-1.jsonl", _session())

    runner = CliRunner()
    result = runner.invoke(
        cli, ["wake-signals", "--path", str(proj), "--path", str(archive), "--jsonl"]
    )
    assert result.exit_code == 0, result.output
    rows = [json.loads(line) for line in result.output.splitlines()]
    assert [r["session_id"] for r in rows] == ["sess-1"]
    assert rows[0]["noop_wake_ratio"] == 0.5

    result = runner.invoke(cli, ["wake-signals", "--path", str(proj)])
    assert result.exit_code == 0, result.output
    assert "with wakes: 1" in result.output


def test_weekly_trend_flags_noop_regression() -> None:
    def row(mtime: int, wakes: int, noop: int, per_req: float) -> dict:
        return {
            "mtime": mtime,
            "wake_turns": wakes,
            "noop_wakes": noop,
            "noop_wake_cache_read_tokens": noop * 1000,
            "hook_tokens_per_request": per_req,
        }

    week1, week2 = 1765756800, 1765756800 + 7 * 86400  # Mondays, 2025-12-15 and -22
    lines = weekly_trend([row(week1, 10, 2, 100.0), row(week2, 10, 6, 110.0)])

    assert lines[1].startswith("2025-W51") and "20%" in lines[1]
    assert lines[2].startswith("2025-W52") and "60%" in lines[2]
    assert lines[2].endswith("noop-regression")
    assert "hook-regression" not in lines[2]


def test_sync_signals_backfills_wake_summary_for_known_cc_record(
    tmp_path: Path, monkeypatch
) -> None:
    """A CC record with known outcome and full usage still gets wake_summary.

    Real extraction of the one CC trajectory: the record is what a
    pre-wake_summary sync left in the store, so none of the other re-extract
    triggers fire. Discovery is stubbed for every harness so the host's real
    sessions never enter the run.
    """
    import sys

    from gptme_sessions import SessionRecord, SessionStore
    from gptme_sessions.cli import _usage_backfill_fields, main

    traj = _write(tmp_path / "proj" / "sess-1.jsonl", _session())
    monkeypatch.setattr("gptme_sessions.discovery.discover_gptme_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_cc_sessions", lambda *a, **kw: [traj])
    monkeypatch.setattr("gptme_sessions.discovery.discover_codex_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_copilot_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_pi_sessions", lambda *a, **kw: [])
    monkeypatch.setattr("gptme_sessions.discovery.discover_agy_sessions", lambda *a, **kw: [])

    store = SessionStore(sessions_dir=tmp_path / "sessions")
    record = SessionRecord(
        harness="claude-code",
        trajectory_path=str(traj),
        outcome="productive",
        duration_seconds=12,
    )
    for field in _usage_backfill_fields("claude-code"):
        setattr(record, field, "m" if field == "model" else 1)
    store.append(record)
    assert store.load_all()[0].wake_summary is None

    argv = ["gptme-sessions", "--sessions-dir", str(tmp_path / "sessions"), "sync", "--signals"]
    monkeypatch.setattr(sys, "argv", argv)
    assert main() == 0

    records = store.load_all()
    assert len(records) == 1
    loaded = records[0]
    assert loaded.wake_summary is not None
    assert loaded.wake_summary["noop_wakes"] == 1


def test_malformed_nested_records_do_not_abort_the_report(tmp_path: Path) -> None:
    bad = [
        {"type": "attachment", "attachment": "oops"},
        {"type": "attachment", "attachment": ["a"]},
        {"type": "user", "message": ["x"]},
        {"type": "assistant", "message": "text"},
        {
            "type": "assistant",
            "message": {"id": "bad", "usage": {"input_tokens": "n/a", "output_tokens": None}},
        },
    ]
    proj = tmp_path / "proj"
    _write(proj / "sess-1.jsonl", [*bad, *_session()])

    summary = summarize_wakes([*bad, *_session()])
    assert summary["noop_wakes"] == 1

    result = CliRunner().invoke(cli, ["wake-signals", "--path", str(proj), "--jsonl"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output.splitlines()[0])["noop_wakes"] == 1


def test_newest_copy_of_a_session_wins_regardless_of_path_order(tmp_path: Path) -> None:
    import os
    import time

    archive = tmp_path / "archive"
    stale = _write(archive / "sess-1.jsonl", _session())
    live = _write(tmp_path / "proj" / "sess-1.jsonl", _session() + [_wake(), _assistant("z")])
    old = time.time() - 10 * 86400
    os.utime(stale, (old, old))

    # Archive path first, as in ``--path ~/archive --path ~/.claude/projects/-x``.
    result = CliRunner().invoke(
        cli,
        [
            "wake-signals",
            "--path",
            str(archive),
            "--path",
            str(live.parent),
            "--since-days",
            "7",
            "--jsonl",
        ],
    )

    assert result.exit_code == 0, result.output
    rows = [json.loads(line) for line in result.output.splitlines()]
    assert [r["path"] for r in rows] == [str(live)]


def test_wake_summary_is_a_tail_field_of_session_record() -> None:
    from dataclasses import fields

    from gptme_sessions.record import SessionRecord

    names = [f.name for f in fields(SessionRecord) if not f.name.startswith("_")]
    assert names.index("wake_summary") > names.index("selector_decision_id")
    assert names.index("unknown_reason") < names.index("selector_decision_id")
