"""Tests for the tmux server guard (Claude Code PreToolUse hook).

The guard denies commands that would kill the user's default tmux server:
``tmux kill-server`` without ``-L``/``-S`` (``$TMUX`` beats ``TMUX_TMPDIR``),
and ``pkill``/``killall`` aimed at tmux.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HOOK_DIR = Path(__file__).parent.parent / "scripts" / "claude-code-hooks"
_GUARD_PATH = _HOOK_DIR / "tmux-server-guard.py"


def _load_guard() -> Any:
    spec = importlib.util.spec_from_file_location("tmux_server_guard", _GUARD_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


@pytest.mark.parametrize(
    "command",
    [
        "tmux kill-server",
        "TMUX_TMPDIR=/tmp/scratch/tmuxdir tmux kill-server",
        # The 2026-12-08 incident, verbatim shape.
        "cd ~/w && cp a b && grep -c x f; TMUX_TMPDIR=/tmp/s/tmuxdir tmux kill-server; "
        'tmux -L gf-fixture kill-server; pgrep -af "gf-fixture" | head',
        "tmux kill-ser",
        "tmux -f /dev/null kill-server",
        "env TMUX_TMPDIR=/tmp/x tmux kill-server",
        "env -u TMUX tmux kill-server",
        "sudo -u erb tmux kill-server",
        "/usr/bin/tmux kill-server",
        "tmux ls \\; kill-server",
        "tmux kill-server 2>/dev/null || true",
        "out=$(tmux kill-server)",
        "pkill tmux",
        "pkill -f tmux",
        "pkill -9 -x tmux",
        "killall tmux",
        "pkill -f 'tmux: server'",
        "pkill tmux 2>/dev/null",
        "pkill -f 'tmux' 2>/dev/null",
        'out="$(tmux kill-server)" 2>/dev/null',
        "cat > f <<'EOF'\nharmless\nEOF\ntmux kill-server",
        # Wrappers and keywords (review P1 on #2958).
        "timeout 5 tmux kill-server",
        "TMUX_TMPDIR=/tmp/x timeout 5 tmux kill-server",
        "timeout -s KILL -k 2 5 tmux kill-server",
        "timeout --signal=TERM 5s tmux kill-server",
        "nice -n 10 tmux kill-server",
        "nice -10 tmux kill-server",
        "setsid tmux kill-server",
        "setsid -f tmux kill-server",
        "stdbuf -o0 tmux kill-server",
        "stdbuf -o 0 tmux kill-server",
        "time tmux kill-server",
        "watch -n 1 tmux kill-server",
        "doas -u erb tmux kill-server",
        "echo | xargs -I{} tmux kill-server",
        "echo | xargs -n 1 tmux kill-server",
        "command -p tmux kill-server",
        "if true; then tmux kill-server; fi",
        "while false; do tmux kill-server; done",
        "! tmux kill-server",
        "{ tmux kill-server; }",
        "env -i PATH=/usr/bin timeout 5 nice tmux kill-server",
        # tmux's own \; separator in the fallback path (review P1 on #2958).
        "tmux ls \\; kill-server 2>/dev/null",
        # Unbalanced quotes fail closed.
        "echo don't; tmux kill-server -t 'x' 2>/dev/null",
        # Sockets that still reach the user's own server.
        "tmux -L default kill-server",
        "tmux -Ldefault kill-server",
        "tmux -S /tmp/tmux-1000/default kill-server",
        'tmux -S "$TMUX" kill-server',
        "tmux -L default kill-server 2>/dev/null",
        "tmux -S /tmp/tmux-1000/default kill-server 2>/dev/null",
        # Quoted $TMUX in the fallback path (delta review on #2958).
        'tmux -S "$TMUX" kill-server 2>/dev/null',
        'tmux -S "${TMUX%%,*}" kill-server',
        # Follow-ups.
        "time -p tmux kill-server",
        "sudo --user erb tmux kill-server",
        "pkill -f /usr/bin/tmux",
        # -S beats -L whatever the order (second review round on #2958).
        "tmux -S /tmp/tmux-1000/default -L scratch kill-server",
        # Fourth review round: nested kill under an outer -L, and broad pkill patterns.
        'tmux -L scratch display-message "$(tmux kill-server)"',
        "tmux -L scratch display-message `tmux kill-server`",
        "pkill -f '.*tmux.*'",
        "pkill -f '.*tmux.*' 2>/dev/null",
        "pkill -SIGTERM tmux 2>/dev/null",
        "pkill -f 'tmux -L default'",
        "pgrep -f tmux | xargs kill",
        "kill $(pgrep tmux)",
        "tmux -L scratch -S /tmp/tmux-1000/default kill-server",
        "tmux -S /tmp/x/sock -S /tmp/tmux-1000/default kill-server",
        # Unquoted heredoc bodies run their command substitutions.
        "cat <<EOF\n$(tmux kill-server)\nEOF",
        "cat <<EOF\nx `tmux kill-server` y\nEOF",
        "cat <<-EOF\n\t$(tmux kill-server)\n\tEOF\necho done",
        # Whole-body rule (third review round): nested and multi-line
        # substitutions, and bodies run by a shell.
        "cat <<EOF\n$(echo $(echo) && tmux kill-server)\nEOF",
        "cat <<EOF\n$(\ntmux kill-server\n)\nEOF",
        "cat <<EOF\n`\ntmux kill-server\n`\nEOF",
        "bash <<EOF\ntmux kill-server\nEOF",
        "bash <<'EOF'\ntmux kill-server\nEOF",
        "cat <<'EOF' | sh\ntmux kill-server\nEOF",
        "/bin/sh -s <<EOF\necho hi\ntmux kill-server\nEOF",
        "cat <<'EOF'\nunterminated\ntmux kill-server",
    ],
)
def test_denied(command: str) -> None:
    assert guard.detect(command) is not None, command


@pytest.mark.parametrize(
    "command",
    [
        "tmux ls",
        "tmux -L gf-fixture kill-server",
        "env -u TMUX tmux -L gf-fixture kill-server",
        "tmux -S /tmp/x/sock kill-server",
        'tmux -S "$SOCK" kill-server',
        "tmux -Lfoo kill-server",
        "tmux -2L foo kill-server",
        "tmux -L gf-fixture kill-server 2>/dev/null",
        "tmux kill-session -t scratch",
        "tmux new-session -d -s main",
        "tmux send-keys -t main:1 'tmux kill-server' Enter",
        "echo 'never run tmux kill-server'",
        "git commit -m 'docs: warn about tmux kill-server'",
        "pkill -f 'tmux -L gf-fixture'",
        "pkill -f tmuxinator-helper",
        "ls ~/.tmux/resurrect",
        # Prose about the guard in heredocs, quotes and commit messages.
        "cat >> journal.md <<'EOF'\n- denies `tmux kill-server` without -L/-S\nEOF\necho ok",
        "cat > f <<-EOF\n\ttmux kill-server\n\tEOF\nls 2>/dev/null",
        "echo 'tmux kill-server' > notes.txt",
        'git commit -m "guard tmux kill-server" 2>&1 | tail -1',
        'git commit -m "pkill tmux is now denied" 2>&1',
        'git commit -m "pkill tmux is $bad" 2>&1',
        'pkill -f "tmux -L gf" 2>/dev/null',
        'echo "don\'t run tmux kill-server" 2>/dev/null',
        "timeout 5 tmux -L scratch kill-server",
        "timeout 5 tmux ls",
        "nice tmux -S /tmp/scratch/sock kill-server",
        "tmux -L defaults kill-server",
        "tmux -L default -S /tmp/x/sock kill-server",
        "tmux -S /tmp/tmux-1000/default-x kill-server 2>/dev/null",
        "tmux -L default-x kill-server 2>/dev/null",
        # Quoted heredoc: substitutions are literal text.
        "cat <<'EOF'\n$(tmux kill-server)\nEOF",
        # Unquoted heredoc prose without a substitution is data.
        "cat >> notes.md <<EOF\nnever run tmux kill-server\nEOF",
        "ssh host <<'EOF'\nnever run tmux kill-server here\nEOF",
        "cat > f.md <<'EOF'\n$(tmux kill-server) is dangerous\nEOF\nbash f.sh",
    ],
)
def test_allowed(command: str) -> None:
    assert guard.detect(command) is None, command


def test_check_emits_deny() -> None:
    out = guard.check(
        {"tool_name": "Bash", "tool_input": {"command": "tmux kill-server"}}
    )
    assert out is not None
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        guard.check(
            {"tool_name": "Read", "tool_input": {"command": "tmux kill-server"}}
        )
        is None
    )


def test_main_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A globally installed delegate must not replace this local-check test.
    installed_bin = tmp_path / "installed"
    installed_bin.mkdir()
    fake_bin = installed_bin / "gptme-util"
    fake_bin.write_text("#!/bin/sh\nprintf 'unexpected installed delegate'\n")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("PATH", str(installed_bin))
    local_env = {"PATH": str(tmp_path)}
    payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "tmux kill-server"}}
    )
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=payload,
        capture_output=True,
        text=True,
        env=local_env,
        check=True,
    )
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input="not json",
        capture_output=True,
        text=True,
        env=local_env,
        check=True,
    )
    assert proc.stdout == ""


def test_own_tmux_socket_counts_as_default() -> None:
    own = "/tmp/tmux-1000/main,123,0"
    assert guard.detect("tmux -S /tmp/tmux-1000/main kill-server", own) is not None
    assert guard.detect("tmux -S /tmp/tmux-1000/main kill-server", None) is None
    assert guard.detect("tmux -S /tmp/other/sock kill-server", own) is None


def test_own_socket_by_label() -> None:
    own = "/tmp/tmux-1000/main,123,0"
    assert guard.detect("tmux -L main kill-server", own) is not None
    assert guard.detect("tmux -L main kill-server 2>/dev/null", own) is not None
    assert guard.detect("tmux -L main kill-server", None) is None
    assert guard.detect("tmux -L other kill-server", own) is None
    assert guard.detect("tmux -S /tmp/tmux-1000//main kill-server", own) is not None
    assert guard.detect("pkill -f 'tmux -L main'", own) is not None
    assert guard.detect("pgrep -f tmux", own) is None  # listing only, no kill


def test_own_tmux_socket_in_fallback_path() -> None:
    own = "/tmp/tmux-1000/main,123,0"
    cmd = "tmux -S /tmp/tmux-1000/main kill-server 2>/dev/null"
    assert guard.detect(cmd, own) is not None
    assert guard.detect(cmd, None) is None
    assert guard.detect("tmux -S /tmp/other/sock kill-server 2>/dev/null", own) is None


def test_non_dict_tool_input_is_ignored() -> None:
    assert guard.check({"tool_name": "Bash", "tool_input": "tmux"}) is None


def test_main_delegates_to_gptme_util_when_exit_zero(tmp_path: Path) -> None:
    fake_bin = tmp_path / "gptme-util"
    fake_bin.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "guard" ] && [ "$2" = "check" ] && [ "$3" = "--format" ] '
        '&& [ "$4" = "claude" ] && [ "$5" = "--only" ] && [ "$6" = "tmux-server" ]; then\n'
        '  printf \'{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"from-gptme-util"}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 2\n"
    )
    fake_bin.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "tmux -L safe kill-server"}}
    )
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == "from-gptme-util"


@pytest.mark.parametrize("exit_code", [1, 2])
def test_main_falls_back_on_nonzero_gptme_util_exit(
    tmp_path: Path, exit_code: int
) -> None:
    fake_bin = tmp_path / "gptme-util"
    fake_bin.write_text(f"#!/bin/sh\nexit {exit_code}\n")
    fake_bin.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    deny_payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "tmux kill-server"}}
    )
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=deny_payload,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    allow_payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "tmux -L test kill-server"}}
    )
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=allow_payload,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert proc.stdout == ""


def test_main_falls_back_when_gptme_util_missing(tmp_path: Path) -> None:
    env = {"PATH": str(tmp_path)}
    payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "tmux kill-server"}}
    )
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "delegate_body",
    [
        "import time; time.sleep(30)",
        "import os; os.write(1, b'\\xff')",
        "import os; os.write(2, b'\\xff')",
    ],
    ids=["timeout", "invalid-stdout", "invalid-stderr"],
)
@pytest.mark.parametrize(
    ("command", "denied"),
    [("tmux kill-server", True), ("tmux -L test kill-server", False)],
    ids=["deny", "allow"],
)
def test_main_falls_back_when_delegate_times_out_or_cannot_decode(
    tmp_path: Path, delegate_body: str, command: str, denied: bool
) -> None:
    fake_bin = tmp_path / "gptme-util"
    fake_bin.write_text(f"#!{sys.executable}\n{delegate_body}\n")
    fake_bin.chmod(0o755)
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=payload,
        capture_output=True,
        text=True,
        env={"PATH": str(tmp_path), "PYTHONUTF8": "1"},
        timeout=5,
        check=True,
    )
    assert proc.stderr == ""
    if denied:
        out = json.loads(proc.stdout)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    else:
        assert proc.stdout == ""
