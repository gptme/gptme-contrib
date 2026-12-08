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


def test_main_subprocess() -> None:
    payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": "tmux kill-server"}}
    )
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=payload,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    proc = subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input="not json",
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout == ""
