"""Tests for the wide search guard (Claude Code PreToolUse hook).

The guard denies ``find``/``fd``/``grep -r``/``rg``/``du``/``ls -R``/``tree``
that start at the root of the disk or at a home folder.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_GUARD_PATH = (
    Path(__file__).parent.parent
    / "scripts"
    / "claude-code-hooks"
    / "wide-search-guard.py"
)
HOME = "/home/sam"
REPO = "/home/sam/code/app"


def _load_guard() -> Any:
    spec = importlib.util.spec_from_file_location("wide_search_guard", _GUARD_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


@pytest.mark.parametrize(
    "command",
    [
        "find / -name foo.py",
        "find / -xdev -samefile a/b.mp4 2>/dev/null | head",
        # The two searches this guard was written after, in their real shape.
        'cd ~/code/app && git grep -n "x\\(a\\|b\\)" | cut -c1-240 | head -20; cat README.md 2>/dev/null '
        "| head -50; find / -xdev -samefile library/a.mp4 2>/dev/null | head; du -sh .git",
        'cd ~; s=$(date +%s); echo "== capped at 45 s"; timeout 45 nice -n 15 fd -HI --one-file-system '
        "-t f -S +100m -e mp4 --threads 4 -E Library . ~ 2>/dev/null | head -60 > /tmp/big.txt",
        "find ~ -name '*.toml'",
        "find $HOME -type f",
        'find "${HOME}/" -type f',
        "find /home/sam -name x",
        "find /Users/sam/ -name x",
        "find -L /home -name x",
        "find ~/* -name x",
        "find /tmp / -name x",
        "find / -maxdepth 9 -name x",
        "sudo find / -name x",
        "timeout 60 find / -name x",
        "nice -n 19 ionice -c3 find / -name x",
        "FOO=1 find / -name x",
        "if true; then find / -name x; fi",
        "p=$(find / -name x | head -1)",
        'echo "at $(find / -name x)"',
        "echo `find / -name x`",
        "(cd /; find . -name x)",
        "cd && find . -name x",
        "cd ~ && find -name x",
        "ssh host 'find / -name x'",
        "ssh -o BatchMode=yes host 'find . -name x'",
        "ssh host find '~' -name x",
        "bash -lc 'find / -name x'",
        "bash <<'EOF'\nfind / -name x\nEOF",
        "fd foo ~",
        "fd --search-path / foo",
        "cd ~ && fd foo",
        "grep -r foo ~",
        "grep -rnI --include='*.py' foo /",
        "grep -R -e foo $HOME",
        "cd ~ && grep -rn foo .",
        "cd ~ && grep -rn foo",
        "rg foo ~",
        "rg --files /",
        "cd ~ && rg foo",
        "du -sh ~",
        "du -h --max-depth=1 /",
        "du -sh ~/*",
        "timeout 300 du -sh /",
        "timeout 5m du -sh /",
        "ls -R ~",
        "ls -laR /",
        "tree ~",
    ],
)
def test_denied(command: str) -> None:
    reason = guard.detect(command, REPO, HOME)
    assert reason and "Blocked" in reason


@pytest.mark.parametrize(
    "command",
    [
        "find . -name foo.py",
        "find -name foo.py",
        "find src tests -name '*.py'",
        "find ~/code -name foo.py",
        "find /etc /opt -name foo.conf",
        "find ~ -maxdepth 2 -name '*.toml'",
        "find / -maxdepth 1",
        "find ~/.config -type f",
        "find $DIR -name x",
        "cd ~ && cd code && find . -name x",
        "cd - && find . -name x",
        'cd "$REPO" && find . -name x',
        "fd foo",
        "fd foo ~/code ~/Downloads",
        "fd -d 2 foo ~",
        "fd -t f '~' src",
        "grep foo /etc/hosts",
        "grep -r foo src",
        "grep -r / src",
        "grep -n foo ~/.bashrc",
        "cd ~ && grep foo .bashrc",
        "rg foo",
        "rg / src",
        "rg -g '*.py' foo ~/code",
        "cd ~ && cat notes.txt | rg foo",
        "rg --max-depth 1 foo ~",
        "du -sh .",
        "du -sh ~/code",
        "timeout 30 du -xsh /",
        "ls -la ~",
        "ls -lr /",
        "tree -L 2 ~",
        "df -h /",
        "cd / && ls",
        "ssh host 'find /var/log -name x'",
        "git commit -m 'never run find / -name x'",
        "echo 'find / -name x'",
        "cat > notes.md <<'EOF'\nfind / -name x\nEOF",
        "cat <<EOF > a.md\nfind / -name x\nEOF\nls",
        "# find / -name x\nls",
        "git log --grep find / -- .",
        "echo 'unbalanced; find / -name x",
        "",
    ],
)
def test_allowed(command: str) -> None:
    assert guard.detect(command, REPO, HOME) is None


def test_the_folder_the_call_runs_in_counts() -> None:
    assert guard.detect("find . -name x", HOME, HOME)
    assert guard.detect("rg foo", "/", HOME)
    assert guard.detect("find . -name x", None, HOME) is None


def test_reason_names_the_command_and_what_to_do_instead() -> None:
    reason = guard.detect("ls; find / -name foo | head", REPO, HOME)
    assert "`find / -name foo`" in reason and "the whole disk" in reason
    assert "git ls-files" in reason
    assert "the home folder" in guard.detect("fd foo ~", REPO, HOME)


def _run(stdin: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_hook_denies_over_stdin() -> None:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "find / -name x"},
        "cwd": REPO,
    }
    out = _run(json.dumps(payload))
    assert out.returncode == 0
    decision = json.loads(out.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "stdin",
    [
        "",
        "not json",
        "[]",
        '{"tool_name": "Read", "tool_input": {"command": "find /"}}',
        '{"tool_name": "Bash"}',
        '{"tool_name": "Bash", "tool_input": {"command": 3}}',
        '{"tool_name": "Bash", "tool_input": {"command": "find ."}, "cwd": "/srv/app"}',
    ],
)
def test_hook_stays_silent_otherwise(stdin: str) -> None:
    out = _run(stdin)
    assert (out.returncode, out.stdout) == (0, "")
