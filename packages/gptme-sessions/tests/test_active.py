"""Tests for the live ``active`` view (process table -> top-level sessions)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptme_sessions import active as act
from gptme_sessions import active_cli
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


def test_codex_node_wrapper_reads_child_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # npm `node /…/bin/codex exec` is the kept row; the native `codex exec`
    # child is a skipped shim and is the process that holds the rollout fd.
    traj = tmp_path / f"rollout-{SID_A}.jsonl"
    traj.write_text("{}\n")

    def fake_open(pid: int, roots: list[Path]) -> Path | None:
        return traj if pid == 51 else None

    monkeypatch.setattr(act, "_open_trajectory", fake_open)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    procs = [_p(50, 1, "node", "/x/bin/codex", "exec"), _p(51, 50, "codex", "exec")]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert (row.pid, row.session_id, row.source) == (50, SID_A, "open-trajectory")


def test_nested_codex_node_wrapper_reads_child_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same npm wrapper layout, nested under a gptme parent: the subagent
    # entry must get the rollout id, not `pid:N`.
    traj = tmp_path / f"rollout-{SID_A}.jsonl"
    traj.write_text("{}\n")

    def fake_open(pid: int, roots: list[Path]) -> Path | None:
        return traj if pid == 51 else None

    monkeypatch.setattr(act, "_open_trajectory", fake_open)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    procs = [
        _p(30, 1, "python3", "/home/u/.local/bin/gptme", "hello"),
        _p(50, 30, "node", "/x/bin/codex", "exec"),
        _p(51, 50, "codex", "exec"),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [s.pid for s in report.sessions] == [30]
    assert report.sessions[0].subagents[0]["id"] == SID_A


def test_codex_app_server_is_not_a_session() -> None:
    procs = [_p(60, 1, "codex", "app-server", "--listen", "x")]
    assert act.find_active_sessions(procs=procs, now=NOW).sessions == []


def test_codex_mcp_server_is_not_a_session() -> None:
    procs = [_p(60, 1, "codex", "mcp-server")]
    assert act.find_active_sessions(procs=procs, now=NOW).sessions == []
    wrapped = [_p(61, 1, "node", "/x/bin/codex", "mcp-server")]
    assert act.find_active_sessions(procs=wrapped, now=NOW).sessions == []


def test_claude_mcp_serve_is_not_a_session() -> None:
    procs = [_p(61, 1, "claude", "mcp", "serve")]
    assert act.find_active_sessions(procs=procs, now=NOW).sessions == []
    wrapped = [_p(62, 1, "node", "/x/bin/claude", "mcp", "serve")]
    assert act.find_active_sessions(procs=wrapped, now=NOW).sessions == []


def test_mcp_servers_nested_under_parent_are_not_subagents() -> None:
    # Real caller: a gptme/Claude session that launched `codex mcp-server` or
    # `claude mcp serve` as an MCP server. Those processes must not inflate
    # active_subagents (review finding 81ffc9965d00).
    procs = [
        _p(30, 1, "python3", "/home/u/.local/bin/gptme", "hello"),
        _p(31, 30, "codex", "mcp-server"),
        _p(32, 30, "claude", "mcp", "serve"),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [(s.harness, s.pid) for s in report.sessions] == [("gptme", 30)]
    assert report.sessions[0].subagents == []
    assert report.to_dict()["counts"] == {"sessions": 1, "active_subagents": 0}


def test_harness_filter() -> None:
    procs = [_claude(12, 1, SID_A), _p(30, 1, "python3", "/b/gptme", "hi")]
    report = act.find_active_sessions(("gptme",), procs=procs, now=NOW)
    assert [s.harness for s in report.sessions] == ["gptme"]


def test_harness_filter_promotes_nested_match_when_parent_filtered() -> None:
    # Real vtabs caller: `gptme-sessions active --harness claude-code` while a
    # codex session has launched `claude -p` as a reviewer. Filtering after
    # "is this top-level?" drops the live claude process entirely.
    procs = [
        _p(40, 1, "codex", "exec", "x"),
        _claude(41, 40, SID_A),
    ]
    report = act.find_active_sessions(("claude-code",), procs=procs, now=NOW)
    assert [(s.harness, s.pid, s.session_id) for s in report.sessions] == [
        ("claude-code", 41, SID_A)
    ]
    assert report.sessions[0].subagents == []


def test_harness_filter_still_nests_matching_children() -> None:
    procs = [_claude(12, 1, SID_A), _claude(13, 12, SID_B)]
    report = act.find_active_sessions(("claude-code",), procs=procs, now=NOW)
    assert [s.pid for s in report.sessions] == [12]
    assert report.sessions[0].subagents[0]["id"] == SID_B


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


def test_direct_gptme_subagent_nests_not_dropped() -> None:
    # Real caller: gptme/tools/subagent/execution.py `_run_subagent_subprocess`
    # (`sys.executable -m gptme -n --no-confirm --name=<logdir.name> ...`).
    procs = [
        _p(1, 0, "systemd"),
        _p(30, 1, "python3", "/home/u/.local/bin/gptme", "hello"),
        _p(
            32,
            30,
            "python3",
            "-m",
            "gptme",
            "-n",
            "--no-confirm",
            "--name=agent-sub",
            "do the subtask",
        ),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [(s.harness, s.pid) for s in report.sessions] == [("gptme", 30)]
    assert [(c["pid"], c["kind"], c["id"]) for c in report.sessions[0].subagents] == [
        (32, "process", "agent-sub")
    ]
    assert report.to_dict()["counts"] == {"sessions": 1, "active_subagents": 1}


def test_direct_claude_child_nests_not_dropped() -> None:
    # `claude` spawning `claude -p` with no shell in between (review finding).
    procs = [_claude(12, 1, SID_A), _claude(13, 12, SID_B)]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [s.pid for s in report.sessions] == [12]
    assert report.sessions[0].subagents[0]["id"] == SID_B
    assert report.subagent_count == 1


def test_gptme_resume_flag_is_not_a_session_id() -> None:
    # Real caller: gptme/cli/main.py — `-r/--resume` is `is_flag=True`.
    # `gptme -r 'continue the task'` must not treat the prompt as session_id.
    procs = [_p(30, 1, "python3", "/home/u/.local/bin/gptme", "-r", "continue the task")]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert row.session_id is None


def test_gptme_name_flag_is_session_id() -> None:
    # Real caller: gptme/tools/subagent/execution.py
    # `sys.executable -m gptme -n --no-confirm --name=<logdir.name> [--model ...]`.
    # Interpreter `-m gptme` must not be read as the model flag.
    procs = [
        _p(
            30,
            1,
            "python3",
            "-m",
            "gptme",
            "-n",
            "--no-confirm",
            "--name=agent-sub",
            "--model",
            "anthropic/claude-sonnet-4-6",
        ),
    ]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert row.session_id == "agent-sub"
    assert row.model == "anthropic/claude-sonnet-4-6"


def test_gptme_trajectory_id_wins_over_resume_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / "logs" / "2026-12-18-real-session"
    logs.mkdir(parents=True)
    traj = logs / "conversation.jsonl"
    traj.write_text("{}\n")
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: traj)
    procs = [_p(30, 1, "python3", "/b/gptme", "-r", "continue the task")]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert row.session_id == "2026-12-18-real-session"
    assert row.source == "open-trajectory"


def _conversation(root: Path, name: str, mtime: float) -> Path:
    conv = root / name / "conversation.jsonl"
    conv.parent.mkdir(parents=True)
    conv.write_text("{}\n")
    os.utime(conv, (mtime, mtime))
    return conv


def test_gptme_finds_its_conversation_through_the_held_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A run with its own GPTME_LOGS_HOME holds <logs>/<name>/.lock but has no
    # conversation.jsonl open between appends, so the default-root fd scan misses it.
    other = _conversation(tmp_path / "other-logs", "2026-12-20-other", NOW - 5)
    conv = _conversation(tmp_path / "run-logs", "run-default-x", NOW - 30)
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: None)
    monkeypatch.setattr(act, "_locked_gptme_conversations", lambda pid: [other, conv])
    procs = [_p(30, 1, "python3", "/b/gptme", "--non-interactive", "--name", "run-default-x")]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert (row.session_id, row.source) == ("run-default-x", "conversation-lock")
    assert row.last_write == act._iso(NOW - 30)


@pytest.mark.parametrize(
    ("name_flags", "locked_names", "session_id"),
    [
        # `--name` whose own log dir is not locked: never borrow another one's mtime.
        (("--name", "run-default-x"), ["2026-12-20-other"], "run-default-x"),
        # No `--name` and several locks: fd order must not pick the conversation.
        ((), ["2026-12-20-one", "2026-12-20-two"], None),
    ],
)
def test_gptme_does_not_claim_an_unrelated_locked_conversation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name_flags: tuple[str, ...],
    locked_names: list[str],
    session_id: str | None,
) -> None:
    locked = [_conversation(tmp_path, name, NOW - 5) for name in locked_names]
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: None)
    monkeypatch.setattr(act, "_locked_gptme_conversations", lambda pid: locked)
    procs = [_p(30, 1, "python3", "/b/gptme", "--non-interactive", *name_flags)]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert (row.session_id, row.last_write) == (session_id, None)
    assert row.source != "conversation-lock"


def test_gptme_server_lists_recently_written_chats_as_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = _conversation(tmp_path, "chat-fresh", NOW - 10)
    idle = _conversation(tmp_path, "chat-idle", NOW - 3600)  # loaded, lock held, not active
    monkeypatch.setattr(act, "_locked_gptme_conversations", lambda pid: [fresh, idle])
    procs = [
        _p(641, 1, "python3", "/b/gptme-server", "serve", "--model", "openai/gpt-x"),
        _p(642, 1, "python3", "/b/gptme-server", "--help"),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [(s.pid, s.session_id, s.name, s.model) for s in report.sessions] == [
        (641, "chat-fresh", "gptme-server", "openai/gpt-x")
    ]
    assert report.sessions[0].source == "gptme-server"
    assert act.find_active_sessions(harnesses=("codex",), procs=procs, now=NOW).sessions == []


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs Linux /proc")
def test_locked_gptme_conversations_reads_lock_fds(tmp_path: Path) -> None:
    conv = _conversation(tmp_path, "chat-a", NOW)
    lock = conv.parent / ".lock"
    lock.write_text("")
    (tmp_path / "no-conv").mkdir()
    stray = tmp_path / "no-conv" / ".lock"
    stray.write_text("")
    with open(lock) as held, open(stray) as held_stray:
        assert held and held_stray
        assert act._locked_gptme_conversations(os.getpid()) == [conv]


def test_cli_waiting_pattern_colon_stays_one_regex(monkeypatch: pytest.MonkeyPatch) -> None:
    # `--waiting-pattern '(?:wait|queue)-slot'` is a real CLI value; splitting on
    # `os.pathsep` (`:`) yields `'(?'`, which `re.compile` rejects.
    procs = [
        _claude(12, 1, SID_A),
        _p(70, 1, "python3", "pm.py", "wait-slot"),
        _p(71, 1, "python3", "unrelated.py", "wait"),
    ]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    out = CliRunner().invoke(cli, ["active", "--json", "--waiting-pattern", r"(?:wait|queue)-slot"])
    assert out.exit_code == 0, out.output
    data = json.loads(out.output)
    assert [w["pid"] for w in data["waiting"]] == [70]


def test_cli_waiting_patterns_env_splits_on_pathsep(monkeypatch: pytest.MonkeyPatch) -> None:
    procs = [
        _p(70, 1, "python3", "a.py", "--wait-for-slot"),
        _p(71, 1, "python3", "b.py", "--queued"),
    ]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    monkeypatch.setenv(
        "GPTME_SESSIONS_WAITING_PATTERNS",
        os.pathsep.join(("--wait-for-slot", "--queued")),
    )
    out = CliRunner().invoke(cli, ["active", "--json"])
    assert out.exit_code == 0, out.output
    assert sorted(w["pid"] for w in json.loads(out.output)["waiting"]) == [70, 71]


def test_cli_waiting_patterns_env_keeps_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    # Click's default STRING type splits multiple=True env values on whitespace.
    # `admit-after-slot.py --wait` must stay one regex (otherwise `--wait`
    # matches any process whose command line contains that flag).
    procs = [
        _p(70, 1, "python3", "admit-after-slot.py", "--wait"),
        _p(71, 1, "python3", "unrelated.py", "--wait"),
        _p(72, 1, "python3", "ok.py", "wait for slot"),
    ]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    monkeypatch.setenv(
        "GPTME_SESSIONS_WAITING_PATTERNS",
        os.pathsep.join(("admit-after-slot.py --wait", "wait for slot")),
    )
    out = CliRunner().invoke(cli, ["active", "--json"])
    assert out.exit_code == 0, out.output
    assert sorted(w["pid"] for w in json.loads(out.output)["waiting"]) == [70, 72]


def test_nested_process_subagents_flatten_onto_top_row() -> None:
    # gptme(30) → gptme(32) → gptme(34): 34's nearest agent ancestor is 32,
    # which is itself a child. Flatten both onto the top-level row.
    procs = [
        _p(30, 1, "python3", "/b/gptme", "hello"),
        _p(32, 30, "python3", "-m", "gptme", "--name=mid", "do mid"),
        _p(34, 32, "python3", "-m", "gptme", "--name=leaf", "do leaf"),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [(s.harness, s.pid) for s in report.sessions] == [("gptme", 30)]
    assert [(c["pid"], c["id"]) for c in report.sessions[0].subagents] == [
        (32, "mid"),
        (34, "leaf"),
    ]
    assert report.to_dict()["counts"] == {"sessions": 1, "active_subagents": 2}


def test_shim_then_child_attaches_to_kept_parent() -> None:
    # node /x/codex exec → native `codex exec` (shim, skipped) → claude reviewer.
    # The reviewer's ancestor is the skipped pid; it must still nest under 50.
    procs = [
        _p(50, 1, "node", "/x/bin/codex", "exec"),
        _p(51, 50, "codex", "exec"),
        _claude(52, 51, SID_A),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [s.pid for s in report.sessions] == [50]
    assert [(c["pid"], c["id"]) for c in report.sessions[0].subagents] == [(52, SID_A)]
    assert report.subagent_count == 1


def test_parse_etime() -> None:
    assert act._parse_etime("01:23") == 83
    assert act._parse_etime("02:03:04") == 7384
    assert act._parse_etime("1-02:03:04") == 93784
    assert act._parse_etime(" 01-02:03:04 ") == 93784


def test_read_ps_table_falls_back_to_etime(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> object:
        calls.append(cmd)
        kind = next(a.split("=")[0] for a in cmd[2].split(",") if a.endswith("=") and a[0] == "e")
        if kind == "etimes":
            return type(
                "R", (), {"returncode": 1, "stdout": "", "stderr": "unknown keyword: etimes"}
            )()
        return type(
            "R",
            (),
            {
                "returncode": 0,
                "stdout": "  12  1  01:23 claude -p --session-id x\n",
                "stderr": "",
            },
        )()

    monkeypatch.setattr(act.subprocess, "run", fake_run)
    procs = act._read_ps_table()
    assert [c[2] for c in calls] == ["pid=,ppid=,etimes=,args=", "pid=,ppid=,etime=,args="]
    assert len(procs) == 1
    assert procs[0].pid == 12
    assert procs[0].ppid == 1
    assert procs[0].argv[:1] == ["claude"]


def test_read_ps_table_raises_when_both_keywords_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(cmd: list[str], **kwargs: object) -> object:
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": "unknown keyword"})()

    monkeypatch.setattr(act.subprocess, "run", fake_run)
    with pytest.raises(act.ProcessTableError, match="could not read process table"):
        act._read_ps_table()


def test_waiting_excludes_scanner_pid() -> None:
    scanner = os.getpid()
    procs = [
        _claude(12, 1, SID_A),
        _p(
            scanner,
            1,
            "python3",
            "/usr/bin/gptme-sessions",
            "active",
            "--waiting-pattern",
            "--wait-for-slot",
        ),
        _p(70, 1, "python3", "pm-admit-after-slot.py", "--wait-for-slot"),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"--wait-for-slot",), procs=procs, now=NOW)
    assert [w["pid"] for w in report.waiting] == [70]


def test_waiting_counts_queued_parent_of_scanner() -> None:
    # A queued dispatcher that invokes the scanner is a genuine waiter; only the
    # scanner itself is excluded. A peer waiter still appears.
    scanner = os.getpid()
    procs = [
        _p(70, 1, "python3", "pm-admit-after-slot.py", "--wait-for-slot"),
        _p(71, 1, "python3", "pm-admit-after-slot.py", "--wait-for-slot"),
        _p(scanner, 70, "gptme-sessions", "active", "--waiting-pattern", "--wait-for-slot"),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"--wait-for-slot",), procs=procs, now=NOW)
    assert [w["pid"] for w in report.waiting] == [70, 71]


@pytest.mark.parametrize(
    "dispatcher",
    [
        ("python3", "dispatch.py", "--non-interactive", "--wait-for-slot"),
        ("python3", "/srv/active-queue/dispatch.py", "--wait-for-slot"),
        ("python3", "dispatch.py", "active", "--wait-for-slot"),
        ("python3", "dispatch.py", "--waiting-pattern", "--wait-for-slot"),
    ],
)
@pytest.mark.parametrize(
    "scanner_prefix", [("gptme-sessions",), ("python3", "/usr/bin/gptme-sessions")]
)
@pytest.mark.parametrize("cli_args", [("active",), ("active", "--json")])
def test_cli_env_waiting_counts_queued_ancestor(
    monkeypatch: pytest.MonkeyPatch,
    dispatcher: tuple[str, ...],
    scanner_prefix: tuple[str, ...],
    cli_args: tuple[str, ...],
) -> None:
    scanner = os.getpid()
    procs = [
        _p(70, 1, *dispatcher),
        _p(71, 1, "python3", "peer.py", "--wait-for-slot"),
        _p(72, 70, "sh", "-c", " ".join(("gptme-sessions", *cli_args))),
        _p(73, 72, "timeout", "30", "uv", "run", "gptme-sessions", *cli_args),
        _p(scanner, 73, *scanner_prefix, *cli_args),
    ]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    # Match the wrappers too, so counting the parent cannot hide wrapper leaks.
    monkeypatch.setenv(
        "GPTME_SESSIONS_WAITING_PATTERNS", os.pathsep.join(("--wait-for-slot", "active"))
    )
    out = CliRunner().invoke(cli, cli_args)
    assert out.exit_code == 0, out.output
    if "--json" in cli_args:
        assert [w["pid"] for w in json.loads(out.output)["waiting"]] == [70, 71]
    else:
        assert out.output == "sessions: 0\nwaiting: 2\n"


@pytest.mark.parametrize("shell,option", [("bash", "-lc"), ("sh", "-ec")])
@pytest.mark.parametrize("suffix", [" ; wait", "; wait", "&& wait", "| cat"])
def test_cli_env_waiting_excludes_combined_shell_option_wrapper(
    monkeypatch: pytest.MonkeyPatch, shell: str, option: str, suffix: str
) -> None:
    scanner = os.getpid()
    procs = [
        _p(72, 1, shell, option, "gptme-sessions active --json" + suffix),
        _p(scanner, 72, "gptme-sessions", "active", "--json"),
    ]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    monkeypatch.setenv("GPTME_SESSIONS_WAITING_PATTERNS", "active")
    out = CliRunner().invoke(cli, ["active", "--json"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output)["waiting"] == []


@pytest.mark.parametrize(
    "options",
    [
        ("-o", "pipefail", "-c"),
        ("-O", "extglob", "-c"),
        ("-eo", "pipefail", "-c"),
        ("-e", "-o", "pipefail", "-c"),
        ("+o", "pipefail", "-c"),
    ],
)
def test_cli_env_waiting_excludes_shell_wrapper_with_valued_options(
    monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...]
) -> None:
    scanner = os.getpid()
    procs = [
        _p(72, 1, "bash", *options, "gptme-sessions active --waiting-pattern wait-for-slot"),
        _p(scanner, 72, "gptme-sessions", "active", "--waiting-pattern", "wait-for-slot"),
    ]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    monkeypatch.setenv("GPTME_SESSIONS_WAITING_PATTERNS", "wait-for-slot")
    out = CliRunner().invoke(cli, ["active", "--json", "--waiting-pattern", "wait-for-slot"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.output)["waiting"] == []


@pytest.mark.parametrize("suffix", ["", "; wait", "&& wait", "| cat"])
def test_waiting_excludes_shell_wrapper_with_ps_split_script(suffix: str) -> None:
    # The `ps` fallback (macOS/BSD) splits the `-c` script on whitespace, so the
    # wrapper's argv is ["bash", "-c", "gptme-sessions", "active", "--json;", ...].
    scanner = os.getpid()
    script = ("gptme-sessions active --json" + suffix).split()
    procs = [
        _p(72, 1, "bash", "-c", *script),
        _p(scanner, 72, "gptme-sessions", "active", "--json"),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"active",), procs=procs, now=NOW)
    assert report.waiting == []


def test_waiting_excludes_ps_split_shell_wrapper_with_quoted_pattern() -> None:
    scanner = os.getpid()
    procs = [
        _p(
            72,
            1,
            *"bash -c gptme-sessions active --waiting-pattern 'wait for slot'; wait".split(),
        ),
        _p(scanner, 72, "gptme-sessions", "active", "--waiting-pattern", "wait", "for", "slot"),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"wait for slot",), procs=procs, now=NOW)
    assert report.waiting == []


def test_incomplete_shell_dash_c_ancestor_does_not_abort_scan() -> None:
    scanner = os.getpid()
    procs = [
        _p(72, 1, "bash", "-c"),
        _p(scanner, 72, "gptme-sessions", "active"),
    ]
    assert act.find_active_sessions(procs=procs, now=NOW).waiting == []


def test_waiting_excludes_wrapper_only_ancestors_of_scanner() -> None:
    # `sh -c`/`uv run`/`timeout` wrappers carry the scanner's own arguments in
    # their command line but are not queued dispatchers; the real queued parent
    # above them still counts.
    scanner = os.getpid()
    invocation = "gptme-sessions active --waiting-pattern --wait-for-slot"
    procs = [
        _p(70, 1, "python3", "pm-admit-after-slot.py", "--wait-for-slot"),
        _p(72, 70, "sh", "-c", invocation),
        _p(
            73,
            72,
            "timeout",
            "30",
            "uv",
            "run",
            "gptme-sessions",
            "active",
            "--waiting-pattern",
            "--wait-for-slot",
        ),
        _p(
            scanner,
            73,
            "python3",
            "/usr/bin/gptme-sessions",
            "active",
            "--waiting-pattern",
            "--wait-for-slot",
        ),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"--wait-for-slot",), procs=procs, now=NOW)
    assert [w["pid"] for w in report.waiting] == [70]


@pytest.mark.parametrize(
    "probe",
    [
        "gptme-sessions active --json",
        "gptme-sessions active --waiting-pattern --wait-for-slot",
    ],
)
def test_waiting_counts_dispatcher_embedding_scanner_command_in_one_argument(
    probe: str,
) -> None:
    # The scanner command appears as ONE argv token of the queued dispatcher (not
    # as the tail of a wrapper): the dispatcher is a waiter, not a wrapper.
    scanner = os.getpid()
    procs = [
        _p(70, 1, "python3", "dispatch.py", "--wait-for-slot", "--probe-command", probe),
        _p(scanner, 70, *probe.split()),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"--wait-for-slot",), procs=procs, now=NOW)
    assert [w["pid"] for w in report.waiting] == [70]


def test_waiting_counts_shell_dispatcher_with_quoted_probe_command() -> None:
    # `bash -c` lexes into a command whose --probe-command value merely CONTAINS the
    # scanner command; the shell ancestor is a queued dispatcher, not a wrapper.
    scanner = os.getpid()
    script = (
        'python3 dispatch.py --wait-for-slot --probe-command "gptme-sessions active --json"; wait'
    )
    procs = [
        _p(72, 1, "bash", "-c", script),
        _p(scanner, 72, "gptme-sessions", "active", "--json"),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"--wait-for-slot",), procs=procs, now=NOW)
    assert [w["pid"] for w in report.waiting] == [72]


def test_waiting_wrapper_only_ancestors_do_not_create_waiters() -> None:
    scanner = os.getpid()
    procs = [
        _p(72, 1, "sh", "-c", "gptme-sessions active --waiting-pattern --wait-for-slot"),
        _p(
            scanner,
            72,
            "python3",
            "/usr/bin/gptme-sessions",
            "active",
            "--waiting-pattern",
            "--wait-for-slot",
        ),
    ]
    report = act.find_active_sessions(waiting_patterns=(r"--wait-for-slot",), procs=procs, now=NOW)
    assert report.waiting == []


def test_cli_process_table_error_is_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise act.ProcessTableError("could not read process table via ps (etimes: unknown keyword)")

    monkeypatch.setattr(active_cli, "find_active_sessions", boom)
    out = CliRunner().invoke(cli, ["active", "--json"])
    assert out.exit_code != 0
    assert "could not read process table" in (out.output + str(out.exception))


def test_tmux_walk_does_not_hang_on_pid0_cycle() -> None:
    # BSD/macOS kernel_task is pid 0 / ppid 0. Walking ppid without a visited
    # set loops forever. A top-level claude whose ancestor chain hits that
    # cycle must still return.
    procs = [
        _p(0, 0, "kernel_task"),
        _claude(12, 0, SID_A),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [s.pid for s in report.sessions] == [12]


def test_parse_ps_rows_drops_pid_zero() -> None:
    out = "  0  0  01:23 kernel_task\n  12  1  01:23 claude -p --session-id x\n"
    procs = act._parse_ps_rows(out, NOW, "etime")
    assert [p.pid for p in procs] == [12]


def test_cli_invalid_waiting_pattern_is_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(act, "_read_proc_table", lambda: [_claude(12, 1, SID_A)])
    out = CliRunner().invoke(cli, ["active", "--waiting-pattern", "("])
    assert out.exit_code != 0
    assert "waiting-pattern" in (out.output + str(out.exception)).lower()


def test_classify_harness_ignores_inline_code_payload() -> None:
    # `-c` takes arbitrary code, not a script. A single-token payload must not
    # turn an unrelated interpreter into a harness session.
    assert act.classify_harness(["python3", "-c", "gptme"]) is None
    assert act.classify_harness(["python3", "-c", "import gptme"]) is None
    assert act.classify_harness(["node", "-e", "codex"]) is None


def test_classify_harness_skips_interpreter_value_flags() -> None:
    # `-W`/`-X` consume their argument; the real script follows it.
    assert act.classify_harness(["python3", "-W", "ignore", "/usr/bin/gptme", "hello"]) == "gptme"
    assert act.classify_harness(["python3", "-X", "importtime", "-m", "gptme"]) == "gptme"
    assert act.classify_harness(["python3", "-m", "gptme", "hello"]) == "gptme"


def test_self_parented_session_is_top_level() -> None:
    # Some namespaces report pid == ppid. The walk must not treat the process
    # as its own ancestor and drop the row.
    procs = [_claude(95, 95, SID_A)]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert [s.pid for s in report.sessions] == [95]


def test_ancestor_walk_terminates_on_cycle_through_starting_pid() -> None:
    # 90 -> 91 -> 90: a cycle that re-enters the starting pid must terminate
    # rather than loop or emit a row for a process that nests under itself.
    procs = [_claude(90, 91, SID_A), _claude(91, 90, SID_B)]
    report = act.find_active_sessions(procs=procs, now=NOW)
    assert report.sessions == []


def test_proc_stat_with_invalid_utf8_is_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `comm` is 16 raw bytes and can be cut mid-character. Strict decoding
    # raised UnicodeDecodeError (a ValueError, not OSError) and aborted the
    # whole listing.
    pid_dir = tmp_path / "123"
    pid_dir.mkdir()
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "cmdline").write_bytes(b"python3\x00")
    (pid_dir / "cmdline").write_bytes(b"claude\x00-p\x00")
    fields = [
        "S",
        "1",
        "1",
        "1",
        "0",
        "-1",
        "0",
        "0",
        "0",
        "0",
        "0",
        "0",
        "0",
        "0",
        "0",
        "0",
        "20",
        "0",
        "1",
        "0",
        "4242",
    ]
    (pid_dir / "stat").write_bytes(b"123 (cl\xffaude) " + " ".join(fields).encode())
    monkeypatch.setattr(act, "_boot_time", lambda: 0.0)
    procs = act._read_proc_table(root=tmp_path)
    assert [(p.pid, p.ppid, p.argv) for p in procs] == [(123, 1, ["claude", "-p"])]


def test_claude_registry_read_from_shim_child(_isolate: Path) -> None:
    # `node /x/bin/claude` keeps the row, but the native child owns the
    # registry entry; looking it up by the wrapper pid loses state/name.
    (_isolate / "sessions" / "51.json").write_text(
        json.dumps({"pid": 51, "sessionId": SID_B, "status": "busy", "name": "bob-shim"})
    )
    procs = [
        _p(50, 1, "node", "/x/bin/claude", "-p", "--session-id", SID_A),
        _p(51, 50, "claude", "-p", "--session-id", SID_A),
    ]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert row.pid == 50
    assert (row.session_id, row.state, row.name, row.source) == (
        SID_B,
        "busy",
        "bob-shim",
        "claude-registry",
    )


def test_session_id_flag_wins_over_resume_flags() -> None:
    # A fork: `--resume A --fork-session --session-id B` is session B.
    procs = [
        _p(12, 1, "claude", "--resume", "old-session", "--fork-session", "--session-id", SID_A)
    ]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert row.session_id == SID_A


def test_nested_claude_sidechains_count_as_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    traj = tmp_path / "proj" / f"{SID_A}.jsonl"
    sub = traj.parent / SID_A / "subagents"
    sub.mkdir(parents=True)
    traj.write_text("{}\n")
    fresh = sub / "agent-fresh.jsonl"
    fresh.write_text("{}\n")
    os.utime(fresh, (NOW - 10, NOW - 10))
    monkeypatch.setattr(act, "find_cc_session_file", lambda sid: traj)
    monkeypatch.setattr(act, "extract_cc_model", lambda path: None)
    procs = [
        _p(30, 1, "python3", "/home/u/.local/bin/gptme", "hello"),
        _claude(41, 30, SID_A),
    ]
    report = act.find_active_sessions(procs=procs, now=NOW, window=120)
    assert [s.pid for s in report.sessions] == [30]
    assert [s["id"] for s in report.sessions[0].subagents] == [SID_A, "agent-fresh"]
    assert report.to_dict()["counts"] == {"sessions": 1, "active_subagents": 2}


def test_cli_text_keeps_non_uuid_session_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = "autonomous-session-abc123"
    procs = [_p(30, 1, "python3", "/b/gptme", "--name", name)]
    monkeypatch.setattr(act, "_read_proc_table", lambda: procs)
    text = CliRunner().invoke(cli, ["active"])
    assert text.exit_code == 0, text.output
    assert name in text.output


def test_agy_session_id_from_open_cli_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # agy keeps its cli-<ts>.log open but no transcript fd; the log names the
    # conversation, whose transcript lives under brain/<uuid>/.
    brain = tmp_path / "brain"
    traj = brain / SID_A / ".system_generated" / "logs" / "transcript.jsonl"
    traj.parent.mkdir(parents=True)
    traj.write_text("{}\n")
    log = tmp_path / "log" / "cli-20261220_073132.log"
    log.parent.mkdir()
    log.write_text(
        f"I1220 server.go:1579] Created conversation {SID_A} (backend=X)\n"
        f"I1220 conversation_manager.go:1973] Streaming conversation {SID_A}\n"
    )
    seen: list[tuple[list[Path], str]] = []

    def fake_open(pid: int, roots: list[Path], suffix: str = ".jsonl") -> Path | None:
        seen.append((roots, suffix))
        return log if suffix == ".log" else None

    monkeypatch.setattr(act, "_open_trajectory", fake_open)
    monkeypatch.setattr(act, "_get_agy_brain_dir", lambda: brain)
    procs = [_p(60, 1, "agy", "--dangerously-skip-permissions", "-p", "hi")]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert (row.pid, row.session_id, row.source) == (60, SID_A, "agy-log")
    assert row.last_write is not None
    assert seen == [([tmp_path / "log"], ".log")]


@pytest.mark.parametrize("argv", [("--resume", "-p", "hi"), ("--conversation", "/x", "-p", "hi")])
def test_agy_non_uuid_argv_id_falls_back_to_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
) -> None:
    brain = tmp_path / "brain"
    traj = brain / SID_A / ".system_generated" / "logs" / "transcript.jsonl"
    traj.parent.mkdir(parents=True)
    traj.write_text("{}\n")
    log = tmp_path / "log" / "cli-20261220_073132.log"
    log.parent.mkdir()
    log.write_text(f"I1220 server.go:1579] Created conversation {SID_A} (backend=X)\n")
    monkeypatch.setattr(
        act,
        "_open_trajectory",
        lambda pid, roots, suffix=".jsonl": log if suffix == ".log" else None,
    )
    monkeypatch.setattr(act, "_get_agy_brain_dir", lambda: brain)
    row = act.find_active_sessions(procs=[_p(60, 1, "agy", *argv)], now=NOW).sessions[0]
    assert (row.session_id, row.source) == (SID_A, "agy-log")
    assert row.last_write is not None


def test_agy_without_open_log_keeps_argv_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots, suffix=".jsonl": None)
    monkeypatch.setattr(act, "_get_agy_brain_dir", lambda: tmp_path / "brain")
    procs = [_p(60, 1, "agy", "-p", "hi")]
    row = act.find_active_sessions(procs=procs, now=NOW).sessions[0]
    assert (row.session_id, row.last_write) == (None, None)


SID_C = "33333333-3333-4333-8333-333333333333"


def _rollout(dir_: Path, tid: str, parent: str | None, age: float) -> Path:
    # Shape of codex-cli 0.177.3 session_meta for a spawn_agent child thread.
    payload: dict[str, object] = {"id": tid, "session_id": parent or tid}
    if parent:
        payload["thread_source"] = "subagent"
        payload["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent, "depth": 1}}}
    else:
        payload["source"] = "exec"
    f = dir_ / f"rollout-2026-12-20T07-40-58-{tid}.jsonl"
    f.write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n")
    os.utime(f, (NOW - age, NOW - age))
    return f


def test_codex_in_process_subagents_are_active_subagents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = _rollout(tmp_path, SID_A, None, 5)
    child = _rollout(tmp_path, SID_B, SID_A, 10)
    _rollout(tmp_path, SID_C, SID_B, 20)  # grandchild counts too
    _rollout(tmp_path, "44444444-4444-4444-8444-444444444444", SID_A, 3600)  # stale
    _rollout(tmp_path, "55555555-5555-4555-8555-555555555555", None, 5)  # unrelated

    # The process holds every thread's rollout open; the first fd may be a child's.
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: child)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    report = act.find_active_sessions(procs=[_p(40, 1, "codex", "exec")], now=NOW, window=120)
    row = report.sessions[0]
    assert (row.session_id, row.last_write) == (SID_A, act._iso(act._mtime(parent)))
    assert [s["id"] for s in row.subagents] == [SID_B, SID_C]
    assert report.to_dict()["counts"] == {"sessions": 1, "active_subagents": 2}


def test_codex_worker_under_idle_intermediate_subagent_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The orchestrator pattern: B spawned C and waits on it, so B's rollout is
    # stale while C (a grandchild of A) is writing.
    parent = _rollout(tmp_path, SID_A, None, 5)
    _rollout(tmp_path, SID_B, SID_A, 600)
    _rollout(tmp_path, SID_C, SID_B, 5)
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: parent)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    report = act.find_active_sessions(procs=[_p(40, 1, "codex", "exec")], now=NOW, window=120)
    assert [s["id"] for s in report.sessions[0].subagents] == [SID_C]


def _rollout_at(day: str, tid: str, parent: str | None, age: float, root: Path) -> Path:
    d = root / day
    d.mkdir(parents=True, exist_ok=True)
    f = _rollout(d, tid, parent, age)
    stamp = day.replace("/", "-")
    return f.rename(d / f.name.replace("2026-12-20", stamp))


def test_codex_parent_and_children_in_different_day_partitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A session started on the 19th crossed midnight and spawned B on the 20th;
    # Codex files B under 2026/12/20 while the root stays under 2026/12/19.
    parent = _rollout_at("2026/12/19", SID_A, None, 5, tmp_path)
    child = _rollout_at("2026/12/20", SID_B, SID_A, 10, tmp_path)
    _rollout_at("2026/12/20", SID_C, SID_B, 5, tmp_path)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    procs = [_p(40, 1, "codex", "exec")]
    # The child's fd comes first: its root must still resolve to the parent's rollout.
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: child)
    row = act.find_active_sessions(procs=procs, now=NOW, window=120).sessions[0]
    assert (row.session_id, row.last_write) == (SID_A, act._iso(act._mtime(parent)))
    assert [s["id"] for s in row.subagents] == [SID_B, SID_C]
    # Parent first: later-day children are still found.
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: parent)
    row = act.find_active_sessions(procs=procs, now=NOW, window=120).sessions[0]
    assert [s["id"] for s in row.subagents] == [SID_B, SID_C]


def test_codex_resumed_thread_in_two_partitions_uses_newest_rollout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _rollout_at("2026/12/18", SID_A, None, 86400, tmp_path)
    new = _rollout_at("2026/12/20", SID_A, None, 5, tmp_path)
    child = _rollout_at("2026/12/20", SID_B, SID_A, 10, tmp_path)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    assert old != new
    assert act._codex_root_rollout(child) == new


def test_codex_resumed_root_keeps_children_filed_before_the_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rollout_at("2026/12/18", SID_A, None, 86400, tmp_path)
    child = _rollout_at("2026/12/18", SID_B, SID_A, 10, tmp_path)
    new = _rollout_at("2026/12/20", SID_A, None, 5, tmp_path)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    # Child's fd first: the newest A rollout wins even though an old one sits beside the child.
    assert act._codex_root_rollout(child) == new
    # And B (filed before the resumed rollout existed) is still A's active subagent.
    assert [s["id"] for s in act._active_codex_subagents(new, 120, NOW)] == [SID_B]


def test_codex_malformed_subagent_source_is_not_a_child() -> None:
    for source in ({"subagent": None}, {"subagent": "x"}, {"subagent": {"thread_spawn": 1}}):
        assert act._codex_parent_id({"source": source}) is None


def test_codex_rollout_without_session_meta_falls_back_to_filename_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    traj = tmp_path / f"rollout-{SID_A}.jsonl"
    traj.write_text("{}\n")
    _rollout(tmp_path, SID_B, SID_A, 10)
    monkeypatch.setattr(act, "_open_trajectory", lambda pid, roots: traj)
    monkeypatch.setattr(act, "_get_codex_sessions_dir", lambda: tmp_path)
    row = act.find_active_sessions(procs=[_p(40, 1, "codex", "exec")], now=NOW).sessions[0]
    # Falls back to the filename id, so the child is still found.
    assert row.session_id == SID_A
    assert [s["id"] for s in row.subagents] == [SID_B]
