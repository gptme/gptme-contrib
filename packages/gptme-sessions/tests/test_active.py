"""Tests for the live ``active`` view (process table -> top-level sessions)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import active as act
from gptme_sessions.reader_cli import cli

SID_A = "11111111-1111-4111-8111-111111111111"
SID_B = "22222222-2222-4222-8222-222222222222"
NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    claude_home = tmp_path / "claude"
    (claude_home / "sessions").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setattr(act, "_tmux_panes", lambda: {})
    monkeypatch.setattr(act, "_cwd_of", lambda pid: None)
    return claude_home


def _p(pid: int, ppid: int, *argv: str) -> act.Proc:
    return act.Proc(pid, ppid, list(argv), NOW - 100)


def _claude(pid: int, ppid: int, sid: str) -> act.Proc:
    return _p(pid, ppid, "claude", "-p", "--model", "claude-opus-5-5", "--session-id", sid)


def test_dispatcher_wrappers_are_not_sessions() -> None:
    procs = [
        _p(10, 1, "bash", "/tmp/run.sh", "--backend", "claude-code"),
        _p(11, 10, "timeout", "--kill-after=30s", "1200", "env", "claude"),
        _claude(12, 11, SID_A),
        _claude(20, 1, SID_B),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [(s.pid, s.session_id) for s in report.sessions] == [(12, SID_A), (20, SID_B)]
    assert report.sessions[0].model == "claude-opus-5-5"
    assert report.to_dict()["counts"] == {"sessions": 2, "active_subagents": 0}


def test_child_harness_process_nests_under_parent_session() -> None:
    # A gptme parent that spawned a child gptme process is 1 + 1, not 2 sessions.
    procs = [
        _p(1, 0, "systemd"),
        _p(30, 1, "python3", "/home/u/.local/bin/gptme", "hello"),
        _p(31, 30, "bash", "-c", "gptme sub"),
        _p(32, 31, "python3", "/home/u/.local/bin/gptme", "sub"),
        # claude reviewer launched from inside a codex session
        _p(40, 1, "codex", "exec", "x"),
        _claude(41, 40, SID_A),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [(s.harness, s.pid) for s in report.sessions] == [("gptme", 30), ("codex", 40)]
    assert [(c["pid"], c["kind"]) for c in report.sessions[0].subagents] == [(32, "process")]
    assert report.sessions[1].subagents[0]["id"] == SID_A
    assert report.subagent_count == 2


def test_same_harness_shim_reexec_is_one_session() -> None:
    procs = [_p(50, 1, "node", "/x/bin/codex", "exec"), _p(51, 50, "codex", "exec")]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [s.pid for s in report.sessions] == [50]
    assert report.sessions[0].subagents == []


def test_codex_app_server_is_not_a_session() -> None:
    procs = [_p(60, 1, "codex", "app-server", "--listen", "x")]
    assert act.find_active_sessions(procs=procs, now=NOW).sessions == []


def test_harness_filter() -> None:
    procs = [_claude(12, 1, SID_A), _p(30, 1, "python3", "/b/gptme", "hi")]
    report = act.find_active_sessions(("gptme",), procs=procs, now=NOW)
    assert [s.harness for s in report.sessions] == ["gptme"]


def test_claude_registry_wins_over_argv(_isolate: Path) -> None:
    (_isolate / "sessions" / "12.json").write_text(
        json.dumps({"pid": 12, "sessionId": SID_B, "status": "busy", "name": "bob-ab", "cwd": "/w"})
    )
    row = act.find_active_sessions(procs=[_claude(12, 1, SID_A)], now=NOW).sessions[0]
    assert (row.session_id, row.state, row.name, row.cwd) == (SID_B, "busy", "bob-ab", "/w")
    assert row.source == "claude-registry"


def test_claude_sidechains_are_active_subagents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    traj = tmp_path / "proj" / f"{SID_A}.jsonl"
    sub = traj.parent / SID_A / "subagents"
    sub.mkdir(parents=True)
    traj.write_text("{}\n")
    fresh, stale = sub / "agent-fresh.jsonl", sub / "agent-stale.jsonl"
    for f, age in ((fresh, 10), (stale, 3600)):
        f.write_text("{}\n")
        os.utime(f, (NOW - age, NOW - age))
    monkeypatch.setattr(act, "find_cc_session_file", lambda sid: traj)
    monkeypatch.setattr(act, "extract_cc_model", lambda path: None)
    report = act.find_active_sessions(procs=[_claude(12, 1, SID_A)], now=NOW, window=120)
    assert [s["id"] for s in report.sessions[0].subagents] == ["agent-fresh"]
    assert report.to_dict()["counts"] == {"sessions": 1, "active_subagents": 1}


def test_waiting_items_reported_separately() -> None:
    procs = [
        _claude(12, 1, SID_A),
        _p(70, 1, "python3", "pm-admit-after-slot.py", "--wait-for-slot", "/w", "slot-1"),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"--wait-for-slot",), procs=procs, now=NOW)
    assert len(report.sessions) == 1
    assert [w["pid"] for w in report.waiting] == [70]


def test_cli_json_and_text(monkeypatch: pytest.MonkeyPatch) -> None:
    procs = [_claude(12, 1, SID_A)]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    runner = CliRunner()
    out = runner.invoke(cli, ["active", "--json"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output)["sessions"][0]["session_id"] == SID_A
    text = runner.invoke(cli, ["active"])
    assert text.exit_code == 0 and "sessions: 1" in text.output
