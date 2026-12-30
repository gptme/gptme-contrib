"""Tests for the direct agent launch ledger and ``gptme-sessions launch`` wrapper.

Every execution test spawns real child processes to verify start/end ordering,
exit codes, start failures, persistence flags, nested-wrapper deduplication,
and that raw argv/prompts/env never leak into the ledger.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from gptme_sessions.launch import (
    LAUNCH_ID_ENV,
    LAUNCH_LEDGER_ENV,
    detect_caller,
    inspect_command,
    read_launch_events,
    run_launch,
)


def _make_stub_bin(directory: Path, name: str, body: str = "#!/bin/sh\nexit 0\n") -> Path:
    script = directory / name
    script.write_text(body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_detect_caller_harnesses_and_ignores_dispatch_causality() -> None:
    assert detect_caller({"CLAUDE_CODE_SESSION_ID": "cc-1"}) == ("claude-code", "cc-1")
    assert detect_caller({"GPTME_SESSION_ID": "gptme-1"}) == ("gptme", "gptme-1")
    assert detect_caller({"CODEX_THREAD_ID": "codex-1"}) == ("codex", "codex-1")
    assert detect_caller({"GROK_BUILD_SESSION_ID": "grok-1"}) == ("grok", "grok-1")

    # Dispatch causality env vars must never be treated as spawn lineage.
    assert detect_caller(
        {
            "AGENT_PARENT_SESSION_ID": "mail-sender-1",
            "BOB_PARENT_SESSION_ID": "mail-sender-2",
        }
    ) == (None, None)


def test_run_launch_writes_start_before_child_and_end_after(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    observed = tmp_path / "observed.json"

    # Child reads the ledger while it is still running to prove the start row
    # was flushed before spawn, and records its inherited LAUNCH_ID_ENV.
    child_code = (
        "import json, os, pathlib\n"
        f"lines = pathlib.Path({str(ledger)!r}).read_text().splitlines()\n"
        f"pathlib.Path({str(observed)!r}).write_text(json.dumps({{\n"
        "  'count_during_run': len(lines),\n"
        "  'first_event': json.loads(lines[0])['event'],\n"
        f"  'launch_id_env': os.environ.get({LAUNCH_ID_ENV!r}),\n"
        "}))\n"
    )

    rc = run_launch(
        [sys.executable, "-c", child_code],
        ledger_path=ledger,
        host="worker-1",
        env={**os.environ, "CLAUDE_CODE_SESSION_ID": "parent-cc-123"},
    )
    assert rc == 0

    during = json.loads(observed.read_text())
    assert during["count_during_run"] == 1
    assert during["first_event"] == "start"
    assert during["launch_id_env"]

    events = read_launch_events(ledger)
    assert len(events) == 2
    start, end = events
    assert start["event"] == "start"
    assert end["event"] == "end"
    assert start["launch_id"] == end["launch_id"] == during["launch_id_env"]
    assert start["host"] == end["host"] == "worker-1"
    assert start["caller_harness"] == "claude-code"
    assert start["caller_session_id"] == "parent-cc-123"
    assert end["status"] == "ok"
    assert end["exit_code"] == 0
    assert end["error"] is None


def test_run_launch_nonzero_exit_code(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    rc = run_launch(
        [sys.executable, "-c", "raise SystemExit(42)"],
        ledger_path=ledger,
        env={"PATH": os.environ.get("PATH", "")},
    )
    assert rc == 42

    events = read_launch_events(ledger)
    assert len(events) == 2
    assert events[1]["event"] == "end"
    assert events[1]["status"] == "nonzero"
    assert events[1]["exit_code"] == 42
    assert events[1]["error"] is None


def test_run_launch_failed_to_start(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    missing_bin = str(tmp_path / "definitely-does-not-exist-binary")
    rc = run_launch(
        [missing_bin, "--secret-flag", "super-secret-prompt"],
        ledger_path=ledger,
        env={"PATH": ""},
    )
    assert rc == 127

    raw = ledger.read_text(encoding="utf-8")
    assert "super-secret-prompt" not in raw
    assert "--secret-flag" not in raw

    events = read_launch_events(ledger)
    assert len(events) == 2
    assert events[0]["event"] == "start"
    assert events[1]["event"] == "end"
    assert events[1]["status"] == "failed"
    assert events[1]["exit_code"] is None
    assert events[1]["error"] == "FileNotFoundError"


def test_run_launch_persistence_off_and_no_prompt_leakage(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude_stub = _make_stub_bin(bin_dir, "claude")
    codex_stub = _make_stub_bin(bin_dir, "codex")
    gptme_stub = _make_stub_bin(bin_dir, "gptme")

    secret = "TOP_SECRET_PROMPT_VALUE_999"

    rc1 = run_launch(
        [str(claude_stub), "-p", secret, "--session-id", "sid-cc-1", "--no-session-persistence"],
        ledger_path=ledger,
        env={"PATH": os.environ.get("PATH", ""), "GPTME_SESSION_ID": "caller-gptme-1"},
    )
    rc2 = run_launch(
        [str(codex_stub), "exec", "--ephemeral", secret],
        ledger_path=ledger,
        env={"PATH": os.environ.get("PATH", ""), "CODEX_THREAD_ID": "caller-codex-1"},
    )
    rc3 = run_launch(
        [str(gptme_stub), "--name", "child-gptme-1", "--no-persist", secret],
        ledger_path=ledger,
        env={"PATH": os.environ.get("PATH", ""), "GROK_BUILD_SESSION_ID": "caller-grok-1"},
    )
    assert (rc1, rc2, rc3) == (0, 0, 0)

    raw = ledger.read_text(encoding="utf-8")
    assert secret not in raw

    events = read_launch_events(ledger)
    starts = [e for e in events if e["event"] == "start"]
    assert len(starts) == 3

    assert starts[0]["child_harness"] == "claude-code"
    assert starts[0]["child_session_id"] == "sid-cc-1"
    assert starts[0]["persistence_off"] is True
    assert starts[0]["caller_harness"] == "gptme"

    assert starts[1]["child_harness"] == "codex"
    assert starts[1]["persistence_off"] is True
    assert starts[1]["caller_harness"] == "codex"

    assert starts[2]["child_harness"] == "gptme"
    assert starts[2]["child_session_id"] == "child-gptme-1"
    assert starts[2]["persistence_off"] is True
    assert starts[2]["caller_harness"] == "grok"


def test_nested_wrapper_same_command_writes_once(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Create a real executable ``gptme-sessions`` shim that invokes our module.
    cli_shim = _make_stub_bin(
        bin_dir,
        "gptme-sessions",
        f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n',
    )

    inner_cmd = [sys.executable, "-c", "print('nested ok')"]
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        LAUNCH_LEDGER_ENV: str(ledger),
        "CLAUDE_CODE_SESSION_ID": "parent-nested-1",
    }

    proc = subprocess.run(
        [
            str(cli_shim),
            "launch",
            "--",
            str(cli_shim),
            "launch",
            "--",
            *inner_cmd,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "nested ok" in proc.stdout

    events = read_launch_events(ledger)
    assert len(events) == 2
    assert [e["event"] for e in events] == ["start", "end"]


def test_grandchild_different_command_writes_second_launch(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    grandchild_script = tmp_path / "run_grandchild.py"
    grandchild_script.write_text(
        "import subprocess, sys\n"
        f"rc = subprocess.run([sys.executable, '-m', 'gptme_sessions', 'launch', '--ledger', {str(ledger)!r}, '--', sys.executable, '-c', 'pass']).returncode\n"
        "raise SystemExit(rc)\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "gptme_sessions",
            "launch",
            "--ledger",
            str(ledger),
            "--",
            sys.executable,
            str(grandchild_script),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    events = read_launch_events(ledger)
    assert len(events) == 4
    launch_ids = {e["launch_id"] for e in events}
    assert len(launch_ids) == 2


def test_cli_launch_overrides_and_exit_code(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "gptme_sessions",
            "launch",
            "--ledger",
            str(ledger),
            "--host",
            "remote-worker",
            "--child-harness",
            "claude-code",
            "--child-session-id",
            "explicit-sid-7",
            "--no-persistence",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(7)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 7, proc.stderr

    events = read_launch_events(ledger)
    assert len(events) == 2
    assert events[0]["host"] == "remote-worker"
    assert events[0]["child_harness"] == "claude-code"
    assert events[0]["child_session_id"] == "explicit-sid-7"
    assert events[0]["persistence_off"] is True
    assert events[1]["exit_code"] == 7
    assert events[1]["status"] == "nonzero"


def test_inspect_command_handles_equals_flags() -> None:
    meta = inspect_command(["claude", "--session-id=abc-456", "--no-session-persistence"])
    assert meta.child_harness == "claude-code"
    assert meta.child_session_id == "abc-456"
    assert meta.persistence_off is True
