"""Tests for the direct agent launch ledger and ``gptme-sessions launch`` wrapper.

Every execution test spawns real child processes to verify start/end ordering,
exit codes, start failures, persistence flags, nested-wrapper deduplication,
and that raw argv/prompts/env never leak into the ledger.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gptme_sessions.launch import (
    _CALLER_ENV_VARS,
    LAUNCH_CHILD_HARNESS_ENV,
    LAUNCH_ID_ENV,
    LAUNCH_LEDGER_ENV,
    CommandMetadata,
    _unwrap_nested_launch,
    _unwrap_with_overrides as _unwrap_nested_launch_with_flags,
    detect_caller,
    inspect_command,
    read_launch_events,
    run_launch,
)


@pytest.fixture(autouse=True)
def _no_ambient_launch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests copy ``os.environ``: drop caller and launch settings of the surrounding session."""
    session_vars = {name for name, _harness in _CALLER_ENV_VARS}
    for name in list(os.environ):
        if name in session_vars or name.startswith(
            ("GPTME_SESSIONS_CALLER_", "GPTME_SESSIONS_LAUNCH_")
        ):
            monkeypatch.delenv(name)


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
        [
            str(claude_stub),
            "-p",
            secret,
            "--session-id",
            "11111111-2222-3333-4444-555555555555",
            "--no-session-persistence",
        ],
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
    assert starts[0]["child_session_id"] == "11111111-2222-3333-4444-555555555555"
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


@pytest.mark.parametrize("exit_code", [0, 42])
def test_standalone_click_launch_preserves_child_exit_code(tmp_path: Path, exit_code: int) -> None:
    ledger = tmp_path / "launches.jsonl"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from gptme_sessions.reader_cli import cli; cli()",
            "launch",
            "--ledger",
            str(ledger),
            "--",
            sys.executable,
            "-c",
            f"raise SystemExit({exit_code})",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == exit_code, proc.stderr
    events = read_launch_events(ledger)
    assert [event["event"] for event in events] == ["start", "end"]
    assert events[1]["exit_code"] == exit_code


def test_inspect_command_handles_equals_flags() -> None:
    meta = inspect_command(
        ["claude", "--session-id=66666666-7777-8888-9999-000000000000", "--no-session-persistence"]
    )
    assert meta.child_harness == "claude-code"
    assert meta.child_session_id == "66666666-7777-8888-9999-000000000000"
    assert meta.persistence_off is True


_NESTED_ENV = {
    "CLAUDE_CODE_SESSION_ID": "root-cc",
    "GPTME_SESSION_ID": "mid-gptme",
}


def test_detect_caller_prefers_innermost_harness_over_ancestors() -> None:
    # Fixed priority alone would blame the root claude session.
    assert detect_caller(_NESTED_ENV) == ("claude-code", "root-cc")
    # A parent wrapper recorded that it launched gptme.
    hinted = {**_NESTED_ENV, LAUNCH_CHILD_HARNESS_ENV: "gptme"}
    assert detect_caller(hinted) == ("gptme", "mid-gptme")
    # Process ancestry (nearest first) when no wrapper was in the chain.
    assert detect_caller(_NESTED_ENV, ancestry=["gptme", "claude-code"]) == ("gptme", "mid-gptme")
    # Ancestors without a session variable are skipped, not trusted blindly.
    assert detect_caller(
        {"CLAUDE_CODE_SESSION_ID": "root-cc"}, ancestry=["gptme", "claude-code"]
    ) == (
        "claude-code",
        "root-cc",
    )


def test_wrapper_hands_child_harness_to_nested_launch(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    # Stub "gptme" runs a second wrapped launch of a different command.
    inner = (
        "import sys\n"
        "from gptme_sessions.launch import run_launch\n"
        "sys.exit(run_launch([sys.executable, '-c', 'pass']))\n"
    )
    stub = _make_stub_bin(
        stub_dir, "gptme", f'#!/bin/sh\n{sys.executable} -c "$GPTME_TEST_INNER"\n'
    )
    rc = run_launch(
        [str(stub)],
        ledger_path=ledger,
        env={
            **os.environ,
            **_NESTED_ENV,
            "GPTME_TEST_INNER": inner,
            LAUNCH_LEDGER_ENV: str(ledger),
        },
    )
    assert rc == 0
    starts = [e for e in read_launch_events(ledger) if e["event"] == "start"]
    assert [(e["caller_harness"], e["caller_session_id"]) for e in starts] == [
        ("claude-code", "root-cc"),
        ("gptme", "mid-gptme"),
    ]


def test_child_killed_by_signal_reports_shell_exit_code(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    code = "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"
    rc = run_launch([sys.executable, "-c", code], ledger_path=ledger)
    assert rc == 128 + signal.SIGTERM
    end = read_launch_events(ledger)[-1]
    assert (end["status"], end["exit_code"], end["error"]) == ("signaled", rc, "SIGTERM")


def test_wrapper_sigterm_records_end_and_kills_child(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    child_pid = tmp_path / "child.pid"
    child_code = (
        "import os, pathlib, time\n"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    wrapper_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from gptme_sessions.launch import run_launch\n"
        f"sys.exit(run_launch([sys.executable, '-c', {child_code!r}], ledger_path=Path({str(ledger)!r})))\n"
    )
    wrapper = subprocess.Popen([sys.executable, "-c", wrapper_code])
    try:
        deadline = time.monotonic() + 20
        while not child_pid.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child_pid.exists()
        wrapper.send_signal(signal.SIGTERM)
        assert wrapper.wait(timeout=20) == 143
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
    end = read_launch_events(ledger)[-1]
    assert (end["event"], end["status"], end["error"]) == ("end", "interrupted", "SIGTERM")
    child = int(child_pid.read_text())
    time.sleep(0.2)
    try:
        os.kill(child, 0)
        child_alive = True
    except ProcessLookupError:
        child_alive = False
    assert not child_alive


def test_inspect_command_ignores_flags_after_option_terminator() -> None:
    assert not inspect_command(["codex", "exec", "--", "--ephemeral"]).persistence_off
    assert not inspect_command(["claude", "-p", "--", "--no-session-persistence"]).persistence_off
    assert inspect_command(["codex", "exec", "--ephemeral", "--", "hi"]).persistence_off


def test_ancestry_outranks_stale_launch_hint() -> None:
    env = {**_NESTED_ENV, LAUNCH_CHILD_HARNESS_ENV: "claude-code"}
    assert detect_caller(env, ancestry=["gptme", "claude-code"]) == ("gptme", "mid-gptme")


def test_same_argv_descendant_of_plain_launch_is_recorded(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    script = tmp_path / "relaunch.py"
    # The launched command re-launches its own exact argv once.
    script.write_text(
        "import os, sys\n"
        "from gptme_sessions.launch import run_launch\n"
        "if not os.environ.get('GPTME_TEST_REENTERED'):\n"
        "    os.environ['GPTME_TEST_REENTERED'] = '1'\n"
        "    sys.exit(run_launch([sys.executable, __file__]))\n",
        encoding="utf-8",
    )
    rc = run_launch(
        [sys.executable, str(script)],
        ledger_path=ledger,
        env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger)},
    )
    assert rc == 0
    starts = [e for e in read_launch_events(ledger) if e["event"] == "start"]
    assert len(starts) == 2


def test_nested_wrapper_sigterm_leaves_no_orphan(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    child_pid = tmp_path / "child.pid"
    child_code = (
        "import os, pathlib, time\n"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    inner_wrapper = (
        "import sys\n"
        "from gptme_sessions.launch import run_launch\n"
        f"sys.exit(run_launch([sys.executable, '-c', {child_code!r}]))\n"
    )
    outer = (
        "import sys\n"
        "from pathlib import Path\n"
        "from gptme_sessions.launch import run_launch\n"
        f"sys.exit(run_launch([sys.executable, '-c', {inner_wrapper!r}], ledger_path=Path({str(ledger)!r})))\n"
    )
    wrapper = subprocess.Popen(
        [sys.executable, "-c", outer], env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger)}
    )
    try:
        deadline = time.monotonic() + 20
        while not child_pid.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child_pid.exists()
        wrapper.send_signal(signal.SIGTERM)
        assert wrapper.wait(timeout=30) == 143
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
    child = int(child_pid.read_text())
    time.sleep(0.3)
    try:
        os.kill(child, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive


def test_inspect_command_drops_session_id_that_is_prompt_text() -> None:
    sid = "123e4567-e89b-12d3-a456-426614174000"
    assert inspect_command(["claude", "--session-id", sid]).child_session_id == sid
    leaked = inspect_command(["claude", "--system-prompt", "--session-id=TOP_SECRET", "-p", "hi"])
    assert leaked.child_session_id is None
    assert inspect_command(["gptme", "--name=my run", "x"]).child_session_id is None
    assert inspect_command(["gptme", "-n", "run-1", "x"]).child_session_id == "run-1"


def test_triple_wrapper_records_one_launch(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    shim = _make_stub_bin(
        tmp_path, "gptme-sessions", f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n'
    )
    proc = subprocess.run(
        [str(shim), "launch", "--", str(shim), "launch", "--", str(shim), "launch", "--"]
        + [sys.executable, "-c", "pass"],
        env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    events = read_launch_events(ledger)
    assert [e["event"] for e in events] == ["start", "end"]


def test_nested_wrappers_kill_sigterm_ignoring_child(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    child_pid = tmp_path / "child.pid"
    child_code = (
        "import os, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(120)\n"
    )
    inner_wrapper = (
        "import sys\n"
        "from gptme_sessions.launch import run_launch\n"
        f"sys.exit(run_launch([sys.executable, '-c', {child_code!r}]))\n"
    )
    outer = (
        "import sys\n"
        "from pathlib import Path\n"
        "from gptme_sessions.launch import run_launch\n"
        f"sys.exit(run_launch([sys.executable, '-c', {inner_wrapper!r}], ledger_path=Path({str(ledger)!r})))\n"
    )
    wrapper = subprocess.Popen(
        [sys.executable, "-c", outer],
        env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger), "GPTME_SESSIONS_LAUNCH_GRACE_S": "2"},
    )
    try:
        deadline = time.monotonic() + 20
        while not child_pid.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child_pid.exists()
        wrapper.send_signal(signal.SIGTERM)
        assert wrapper.wait(timeout=30) == 143
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
    child = int(child_pid.read_text())
    time.sleep(0.3)
    try:
        os.kill(child, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive


def test_unwrap_uses_click_parse_for_positional_before_terminator() -> None:
    # `launch codex exec -- prompt` runs (codex, exec, prompt): Click keeps the
    # positionals before the first `--` and everything after it.
    cmd = (
        "gptme-sessions",
        "launch",
        "--",
        "gptme-sessions",
        "launch",
        "codex",
        "exec",
        "--",
        "prompt",
    )
    assert _unwrap_nested_launch(cmd) == ("codex", "exec", "prompt")
    opts = (
        "gptme-sessions",
        "launch",
        "--ledger",
        "x.jsonl",
        "--no-persistence",
        "--",
        "codex",
        "exec",
    )
    assert _unwrap_nested_launch(opts) == ("codex", "exec")


def test_nested_wrapper_with_positional_before_terminator_records_one_launch(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "launches.jsonl"
    shim = _make_stub_bin(
        tmp_path, "gptme-sessions", f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n'
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _make_stub_bin(bindir, "codex")
    proc = subprocess.run(
        [str(shim), "launch", "--", str(shim), "launch", "codex", "exec", "--", "prompt"],
        env={
            **os.environ,
            LAUNCH_LEDGER_ENV: str(ledger),
            "PATH": f"{bindir}:{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    events = read_launch_events(ledger)
    assert [e["event"] for e in events] == ["start", "end"]


def test_second_sigterm_during_cleanup_still_kills_child(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    child_pid = tmp_path / "child.pid"
    child_code = (
        "import os, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pathlib.Path({str(child_pid)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(120)\n"
    )
    outer = (
        "import sys\n"
        "from gptme_sessions.launch import run_launch\n"
        f"sys.exit(run_launch([sys.executable, '-c', {child_code!r}]))\n"
    )
    wrapper = subprocess.Popen(
        [sys.executable, "-c", outer],
        env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger), "GPTME_SESSIONS_LAUNCH_GRACE_S": "4"},
    )
    try:
        deadline = time.monotonic() + 20
        while not child_pid.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert child_pid.exists()
        wrapper.send_signal(signal.SIGTERM)
        time.sleep(0.5)
        wrapper.send_signal(signal.SIGTERM)
        assert wrapper.wait(timeout=30) == 143
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
    child = int(child_pid.read_text())
    time.sleep(0.3)
    try:
        os.kill(child, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive


def test_end_row_write_failure_keeps_child_exit_code(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    # The child swaps the ledger file for a directory, so the end-row append fails.
    child_code = (
        f"import os, sys\nos.remove({str(ledger)!r}); os.mkdir({str(ledger)!r})\nsys.exit(42)\n"
    )
    assert run_launch([sys.executable, "-c", child_code], ledger_path=ledger) == 42


def test_nested_grace_keeps_shrinking_below_half_a_second(tmp_path: Path) -> None:
    out = tmp_path / "grace.txt"
    child_code = (
        "import os, pathlib\n"
        f"pathlib.Path({str(out)!r}).write_text(os.environ['GPTME_SESSIONS_LAUNCH_GRACE_S'])\n"
    )
    env = {**os.environ, "GPTME_SESSIONS_LAUNCH_GRACE_S": "0.5"}
    assert (
        run_launch([sys.executable, "-c", child_code], ledger_path=tmp_path / "l.jsonl", env=env)
        == 0
    )
    assert float(out.read_text()) < 0.5


def test_nested_wrapper_overrides_reach_the_single_ledger_row(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    shim = _make_stub_bin(
        tmp_path,
        "gptme-sessions",
        f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n',
    )
    proc = subprocess.run(
        [
            str(shim),
            "launch",
            "--",
            str(shim),
            "launch",
            "--child-session-id",
            "explicit-sid-7",
            "--child-harness=custom",
            "--no-persistence",
            "--",
            sys.executable,
            "-c",
            "pass",
        ],  # fmt: skip
        env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    events = read_launch_events(ledger)
    assert [e["event"] for e in events] == ["start", "end"]
    for event in events:
        assert event["child_session_id"] == "explicit-sid-7"
        assert event["child_harness"] == "custom"
        assert event["persistence_off"] is True


def test_nested_wrapper_ledger_option_selects_the_single_ledger(tmp_path: Path) -> None:
    default_ledger = tmp_path / "default.jsonl"
    custom_ledger = tmp_path / "custom.jsonl"
    shim = _make_stub_bin(
        tmp_path,
        "gptme-sessions",
        f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n',
    )
    proc = subprocess.run(
        [
            str(shim),
            "launch",
            "--",
            str(shim),
            "launch",
            "--ledger",
            str(custom_ledger),
            "--",
            sys.executable,
            "-c",
            "pass",
        ],  # fmt: skip
        env={**os.environ, LAUNCH_LEDGER_ENV: str(default_ledger)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert [e["event"] for e in read_launch_events(custom_ledger)] == ["start", "end"]
    assert not default_ledger.exists()


def test_unwritable_ledger_still_runs_child_and_keeps_exit_code(tmp_path: Path) -> None:
    ledger_dir = tmp_path / "ledger-is-a-directory"
    ledger_dir.mkdir()
    marker = tmp_path / "ran"
    code = run_launch(
        [
            sys.executable,
            "-c",
            f"import pathlib, sys; pathlib.Path({str(marker)!r}).touch(); sys.exit(42)",
        ],
        ledger_path=ledger_dir,
    )
    assert code == 42
    assert marker.exists()


def test_group_level_sessions_dir_wrapper_is_unwrapped_and_recorded_once(
    tmp_path: Path,
) -> None:
    ledger = tmp_path / "launches.jsonl"
    shim = _make_stub_bin(
        tmp_path,
        "gptme-sessions",
        f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n',
    )
    sessions_dir = tmp_path / "sessions"
    assert _unwrap_nested_launch(
        [
            "gptme-sessions",
            "--sessions-dir",
            str(sessions_dir),
            "launch",
            "--",
            "claude",
            "-p",
            "hi",
        ]
    ) == ("claude", "-p", "hi")
    assert _unwrap_nested_launch(
        ["gptme-sessions", f"--sessions-dir={sessions_dir}", "launch", "--", "claude"]
    ) == ("claude",)
    proc = subprocess.run(
        [
            str(shim),
            "launch",
            "--",
            str(shim),
            "--sessions-dir",
            str(sessions_dir),
            "launch",
            "--",
            sys.executable,
            "-c",
            "pass",
        ],  # fmt: skip
        env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert [e["event"] for e in read_launch_events(ledger)] == ["start", "end"]


def test_run_launch_default_ledger_comes_from_the_passed_env(tmp_path: Path) -> None:
    ledger = tmp_path / "from-env.jsonl"
    code = run_launch(
        [sys.executable, "-c", "pass"],
        env={**os.environ, LAUNCH_LEDGER_ENV: str(ledger)},
    )
    assert code == 0
    assert [e["event"] for e in read_launch_events(ledger)] == ["start", "end"]


def _ctrl_c_in_terminal(tmp_path: Path, child_code: str) -> tuple[int, dict[str, object]]:
    """Run a wrapped child on its own terminal, press Ctrl-C once it is ready."""
    pty = pytest.importorskip("pty")
    ledger = tmp_path / "launches.jsonl"
    ready = tmp_path / "ready"
    pid, terminal = pty.fork()
    if pid == 0:  # new session with the terminal as its controlling one
        os.environ.update({LAUNCH_LEDGER_ENV: str(ledger), "READY": str(ready)})
        argv = [sys.executable, "-m", "gptme_sessions", "launch", "--"]
        os.execv(sys.executable, [*argv, sys.executable, "-c", child_code])
    try:
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists()
        os.write(terminal, b"\x03")
        _, status = os.waitpid(pid, 0)
    finally:
        os.close(terminal)
    return os.waitstatus_to_exitcode(status), read_launch_events(ledger)[-1]


def test_ctrl_c_belongs_to_the_child_that_handles_it(tmp_path: Path) -> None:
    # Like an interactive agent: Ctrl-C cancels the turn and the session goes on.
    child = (
        "import os, pathlib, time\n"
        "try:\n"
        "    pathlib.Path(os.environ['READY']).touch()\n"
        "    time.sleep(20)\n"
        "except KeyboardInterrupt:\n"
        "    time.sleep(0.5)\n"
        "    raise SystemExit(7)\n"
    )
    code, end = _ctrl_c_in_terminal(tmp_path, child)
    assert code == 7
    assert (end["status"], end["exit_code"]) == ("nonzero", 7)


def test_ctrl_c_still_ends_a_child_that_does_not_handle_it(tmp_path: Path) -> None:
    child = (
        "import os, pathlib, signal, time\n"
        "assert signal.getsignal(signal.SIGINT) is not signal.SIG_IGN\n"
        "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
        "pathlib.Path(os.environ['READY']).touch()\n"
        "time.sleep(20)\n"
    )
    code, end = _ctrl_c_in_terminal(tmp_path, child)
    assert code == 130
    assert (end["status"], end["error"]) == ("signaled", "SIGINT")


_UUID = "11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize(
    ("argv", "harness", "sid", "persistence_off", "host"),
    [
        (["ssh", "gordon", "claude", "-p", "hi"], "claude-code", None, False, "gordon"),
        (
            ["ssh", "-p", "2222", "-i", "k", "me@gordon", "claude", "--session-id", _UUID],
            "claude-code",
            _UUID,
            False,
            "gordon",
        ),
        (
            ["ssh", "-p2222", "-tt", "gordon", "codex", "exec", "--ephemeral", "x"],
            "codex",
            None,
            True,
            "gordon",
        ),
        (
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "gordon",
                "claude -p 'hi there' --no-session-persistence",
            ],
            "claude-code",
            None,
            True,
            "gordon",
        ),
        (
            ["/usr/bin/ssh", "-l", "bob", "gordon", "gptme", "--name", "n1"],
            "gptme",
            None,
            False,
            "gordon",
        ),
    ],
)
def test_inspect_command_reads_the_remote_agent_behind_ssh(
    argv: list[str], harness: str, sid: str | None, persistence_off: bool, host: str
) -> None:
    meta = inspect_command(argv)
    assert meta.child_harness == harness
    assert meta.persistence_off is persistence_off
    assert meta.target_host == host
    if sid:
        assert meta.child_session_id == sid


@pytest.mark.parametrize(
    "argv",
    [
        ["ssh", "gordon"],
        ["ssh", "gordon", "ls", "-la"],
        ["ssh", "gordon", "echo claude"],  # a word in a command is not a launch
        ["ssh", "-p"],
        ["ssh", "gordon", "cd /x && claude -p hi"],  # not read: documented blind spot
        ["scp", "claude", "gordon:"],
    ],
)
def test_inspect_command_ignores_ssh_that_does_not_start_an_agent(argv: list[str]) -> None:
    meta = inspect_command(argv)
    assert meta.child_harness is None
    assert meta.target_host is None


def test_launch_through_ssh_records_the_target_host(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_stub = _make_stub_bin(bin_dir, "ssh")
    rc = run_launch(
        [str(ssh_stub), "gordon", "claude", "-p", "SECRET_PROMPT", "--session-id", _UUID],
        ledger_path=ledger,
        env={"PATH": os.environ.get("PATH", "")},
    )
    assert rc == 0
    events = read_launch_events(ledger)
    assert [e["event"] for e in events] == ["start", "end"]
    assert events[0]["host"] == "gordon"
    assert events[0]["child_harness"] == "claude-code"
    assert events[0]["child_session_id"] == _UUID
    assert "SECRET_PROMPT" not in ledger.read_text(encoding="utf-8")


def test_only_agents_runs_other_commands_without_a_row(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh_stub = _make_stub_bin(bin_dir, "ssh", "#!/bin/sh\nexit 5\n")
    env = {"PATH": os.environ.get("PATH", "")}
    assert run_launch(["sh", "-c", "exit 3"], ledger_path=ledger, only_agents=True, env=env) == 3
    assert (
        run_launch([str(ssh_stub), "gordon", "ls"], ledger_path=ledger, only_agents=True, env=env)
        == 5
    )
    assert not ledger.exists()


def test_only_agents_still_records_an_agent_and_an_explicit_child_harness(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    claude_stub = _make_stub_bin(bin_dir, "claude")
    env = {"PATH": os.environ.get("PATH", "")}
    assert (
        run_launch([str(claude_stub), "-p", "x"], ledger_path=ledger, only_agents=True, env=env)
        == 0
    )
    assert (
        run_launch(
            ["sh", "-c", "exit 0"],
            ledger_path=ledger,
            only_agents=True,
            child_harness="codex",
            env=env,
        )
        == 0
    )
    starts = [e for e in read_launch_events(ledger) if e["event"] == "start"]
    assert [e["child_harness"] for e in starts] == ["claude-code", "codex"]


def test_cli_only_agents_keeps_exit_code_and_writes_nothing(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "gptme_sessions",
            "launch",
            "--ledger",
            str(ledger),
            "--only-agents",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(4)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 4, proc.stderr
    assert not ledger.exists()


def test_nested_wrapper_reads_only_agents_as_its_own_flag() -> None:
    inner, overrides = _unwrap_nested_launch_with_flags(
        ["gptme-sessions", "launch", "--only-agents", "--", "sh", "-c", "true"]
    )
    assert inner == ("sh", "-c", "true")
    assert overrides == {"only_agents": True}


@pytest.mark.parametrize(
    "argv",
    [
        ["ssh", "2001:db8::1", "claude", "-p", "x"],
        ["ssh", "me@fe80::1%eth0", "claude", "-p", "x"],
        ["ssh", "ssh://gordon:22", "claude", "-p", "x"],
    ],
)
def test_ssh_destination_that_is_not_a_plain_name_still_counts_as_an_agent(argv: list[str]) -> None:
    meta = inspect_command(argv)
    assert meta.child_harness == "claude-code"
    assert meta.target_host is None  # no free text in the ledger


def test_outer_wrapper_honors_an_inner_only_agents(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    exe = _make_stub_bin(
        tmp_path, "gptme-sessions", f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n'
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
            str(exe),
            "launch",
            "--only-agents",
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(6)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 6, proc.stderr
    assert not ledger.exists()


@pytest.mark.parametrize("only_agents", [False, True])
@pytest.mark.parametrize("ssh_options", [["-P", "work"], ["-Pwork"], ["-vP", "work"]])
def test_ssh_tag_option_records_the_agent(
    tmp_path: Path, only_agents: bool, ssh_options: list[str]
) -> None:
    ledger = tmp_path / "launches.jsonl"
    ssh = _make_stub_bin(tmp_path, "ssh")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "gptme_sessions",
            "launch",
            "--ledger",
            str(ledger),
            *(["--only-agents"] if only_agents else []),
            "--",
            str(ssh),
            *ssh_options,
            "gordon",
            "claude",
            "-p",
            "hi",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    events = read_launch_events(ledger)
    assert [event["event"] for event in events] == ["start", "end"]
    assert events[0]["host"] == "gordon"
    assert events[0]["child_harness"] == "claude-code"


@pytest.mark.parametrize("only_agents", [False, True])
def test_nested_cli_sigterm_halves_grace_and_reaps_ignoring_child(
    tmp_path: Path, only_agents: bool
) -> None:
    ledger = tmp_path / "launches.jsonl"
    ready = tmp_path / "ready.json"
    shim = _make_stub_bin(
        tmp_path, "gptme-sessions", f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n'
    )
    child_code = (
        "import json, os, pathlib, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"pathlib.Path({str(ready)!r}).write_text(json.dumps([os.getpid(), "
        "os.environ['GPTME_SESSIONS_LAUNCH_GRACE_S']]))\n"
        "time.sleep(120)\n"
    )
    wrapper = subprocess.Popen(
        [
            str(shim),
            "launch",
            "--",
            str(shim),
            "launch",
            *(["--only-agents"] if only_agents else []),
            "--",
            sys.executable,
            "-c",
            child_code,
        ],
        env={
            **os.environ,
            LAUNCH_LEDGER_ENV: str(ledger),
            "GPTME_SESSIONS_LAUNCH_GRACE_S": "2",
        },
    )
    child = None
    try:
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready.exists()
        child, grace = json.loads(ready.read_text())
        # Both wrappers must halve the inherited grace, with or without a ledger.
        assert float(grace) == 0.5
        wrapper.send_signal(signal.SIGTERM)
        assert wrapper.wait(timeout=20) == 143
        with pytest.raises(ProcessLookupError):
            os.kill(child, 0)
        if only_agents:
            assert not ledger.exists()
        else:
            assert [event["event"] for event in read_launch_events(ledger)] == ["start", "end"]
    finally:
        # Also clean up on the pre-fix failure, which can orphan the ignoring child.
        if wrapper.poll() is None:
            wrapper.terminate()
            wrapper.wait(timeout=20)
        if child is not None:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize(
    "prefix",
    [
        ["nohup"],
        ["/usr/bin/nohup", "--"],
        ["env", "A=1", "B=x y"],
        ["env", "-i", "-u", "HOME", "-uPATH", "--chdir=/tmp", "A=1"],
        ["env", "-C", "/tmp", "--unset", "HOME", "--", "A=1"],
        ["timeout", "5"],
        ["timeout", "-k", "3", "-sINT", "--foreground", "5m"],
        ["timeout", "--kill-after", "3", "--signal=INT", "-v", "5"],
        ["nice"],
        ["nice", "-n", "5"],
        ["nice", "-n5"],
        ["nice", "-10"],
        ["nice", "--adjustment", "5"],
        ["setsid"],
        ["setsid", "-fw"],
        ["nohup", "env", "A=1", "timeout", "5", "nice"],
    ],
)
def test_inspect_command_looks_behind_prefix_commands(prefix: list[str]) -> None:
    meta = inspect_command(
        [*prefix, "claude", "-p", "hi", "--session-id", _UUID, "--no-session-persistence"]
    )
    assert meta.child_harness == "claude-code"
    assert meta.child_session_id == _UUID
    assert meta.persistence_off is True
    assert meta.target_host is None


@pytest.mark.parametrize(
    "argv",
    [
        ["nohup"],
        ["nohup", "ls", "claude"],
        ["env"],
        ["env", "claude=1"],
        ["env", "-u", "claude"],
        ["env", "-S", "claude -p hi"],  # not read: holds a command line of its own
        ["timeout", "claude"],  # the duration, not the command
        ["timeout", "-s", "claude", "5", "ls"],
        ["nice", "-n", "claude", "ls"],
    ],
)
def test_inspect_command_ignores_prefix_commands_that_start_no_agent(argv: list[str]) -> None:
    assert inspect_command(argv) == CommandMetadata()


@pytest.mark.parametrize(
    "argv",
    [
        ["timeout", "5", "ssh", "-p", "22", "gordon", "claude", "-p", "hi"],
        ["ssh", "gordon", "nohup", "claude", "-p", "hi"],
    ],
)
def test_prefix_command_and_ssh_work_together(argv: list[str]) -> None:
    meta = inspect_command(argv)
    assert (meta.child_harness, meta.target_host) == ("claude-code", "gordon")


def test_only_agents_records_an_agent_behind_a_prefix_command(tmp_path: Path) -> None:
    ledger = tmp_path / "launches.jsonl"
    stub = _make_stub_bin(tmp_path, "claude")
    cmd = ["env", "TOKEN=SECRET_VALUE", str(stub), "-p", "SECRET_PROMPT"]
    assert run_launch(cmd, ledger_path=ledger, only_agents=True) == 0
    assert [(e["event"], e["child_harness"]) for e in read_launch_events(ledger)] == [
        ("start", "claude-code"),
        ("end", "claude-code"),
    ]
    assert "SECRET" not in ledger.read_text(encoding="utf-8")


@pytest.mark.parametrize("only_agents", [True, False])
def test_wrapper_behind_a_prefix_command_records_the_agent_once(
    tmp_path: Path, only_agents: bool
) -> None:
    """The inner ``gptme-sessions launch`` names the agent, the outer one doesn't."""
    ledger = tmp_path / "launches.jsonl"
    stub = _make_stub_bin(tmp_path, "claude")
    inner = _make_stub_bin(
        tmp_path,
        "gptme-sessions",
        f'#!/bin/sh\nexec {sys.executable!r} -m gptme_sessions "$@"\n',
    )
    cmd = ["env", "A=1", str(inner), "launch", "--ledger", str(ledger), "--", str(stub), "-p", "x"]
    assert run_launch(cmd, ledger_path=ledger, only_agents=only_agents) == 0
    events = read_launch_events(ledger)
    agents = [(e["event"], e["child_harness"]) for e in events if e["child_harness"]]
    assert agents == [("start", "claude-code"), ("end", "claude-code")]
    # Without --only-agents every wrapped command has its own two rows.
    assert len(events) == (2 if only_agents else 4)
