"""Tests for the wide search guard (Claude Code PreToolUse hook).

The guard denies ``find``/``fd``/``grep -r``/``rg``/``du``/``ls -R``/``tree``
that start at the root of the disk or at a home folder, and ``grep -r`` from the
top of a large git repository.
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
        "cd ~ && command fd foo",
        "command -v fd; find / -name x",
        "timeout 300 bash -c 'du -sh /'",
        # A local timeout ends ssh, not the search it started on the other host.
        "timeout 20 ssh host 'du -sh /'",
        "bash -c 'echo $(find / -name x)'",
        "grep --directories=recurse foo /",
        "grep --directories recurse foo /",
        "cat <<'EOF' | bash\nfind / -name x\nEOF",
        # A script sent over ssh starts in the home folder there.
        "ssh host <<'EOF'\nfind . -name x\nEOF",
        "ssh host 'bash -s' <<'EOF'\ncd /\nfind . -name x\nEOF",
        "ssh host 'sudo bash <<EOF\nfind / -name x\nEOF'",
        "ssh host 'sudo -n bash -s' <<'EOF'\nfind / -name x\nEOF",
        "timeout 0 du -sh /",
        "timeout 0s du -sh ~",
        "(cd ~ && find . -name x)",
        "(cd ~; (ls; find . -name x))",
        "ls # it's a comment\nfind / -name x",
        "grep -rn '|' ~",
        "find ~ \\( -name a -o -name b \\) -print",
        "echo `cd ~; find . -name x`",
        "cat <(find / -name x)",
        'echo "$(echo "$(find / -name x)")"',
        'echo "at `find / -name x`"',
        "grep -rn '2>&1' /",
        'ssh host "echo $(find / -name x)"',
        "grep -rFf <(cut -d, -f1 ids.csv) ~",
        "2>/dev/null sudo find / -name x",
        ">/tmp/log timeout 300 du -sh /",
        "bash -s one two <<'EOF'\nfind / -name x\nEOF",
        "env FOO=1 grep -r -C 3 foo ~",
        "ls &&\n  find / -name x",
        "find / -name x 2>&1 | head",
        "sleep 1 & find / -name x",
        "fd foo ~ --exec-batch ls",
        "pushd ~ && find . -name x",
        "find / -name x >| out.txt",
        # One part that can't be read doesn't hide the rest.
        "bash -c 'echo \"' ; find / -name x",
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
        "cd ~ && command -v fd rg",
        "cd ~ && rg foo <<< .",
        "cd ~ && rg foo code/app >| /dev/null",
        "cd ~ && pushd code/app && find . -name x",
        "pushd ~ && popd && find . -name x",
        "cd ~ && git -C code/app log |\n  rg foo",
        "cd ~ && git -C code/app log | # newest first\n  rg foo",
        "cd ~ && rg foo 2>&1 code/app",
        "cd ~ && rg foo &>out.txt code/app",
        "cd ~ && fd foo code/app --exec grep -l x /",
        "bash import.sh <<'EOF'\nfind / -name x\nEOF",
        "ssh host 'bash import.sh' <<'EOF'\nfind / -name x\nEOF",
        "cd ~ && env -C code/app grep -rn foo .",
        "cd ~ && env --chdir=code/app grep -rn foo .",
        "cd ~ && grep -rn '2>&1' code/app",
        # The shell here runs a "$(...)" before ssh or bash sees it.
        'ssh host "echo $(find . -name x)"',
        'bash -c "cd ~; echo $(find . -name x)"',
        'git commit -m "never run \\`find / -name x\\`"',
        'echo "`date` and $(date)"; find . -name x',
        "cd ~ && rg '|' code/app",
        'cd ~ && grep -rn "(" code/app',
        "cd ~ && rg \\; code/app",
        "find ~ -maxdepth 2 \\( -name a -o -name b \\)",
        "n=`cd ~; pwd`; find . -name x",
        "bash -c 'cat > notes.md <<EOF\nfind / -name x\nEOF'",
        "ssh host 'cat > notes.md <<EOF\nfind / -name x\nEOF'",
        "(cd ~ && ls); find . -name x",
        "(cd ~); (find . -name x)",
        "n=$(cd / && pwd); find . -name x",
        "case $x in a) ls;; esac; find . -name x",
        "ls # not this; find / -name x",
        "git commit -m 'one\nfind / -name x\ntwo'",
        "cat > a.md <<'END-NOTES'\nfind / -name x\nEND-NOTES",
        "cat > a.md <<EOF.md\nfind / -name x\nEOF.md",
        "cat > a.md <<\\EOF\nfind / -name x\nEOF",
        "cd ~ && tree --version; rg --help; fd --version",
        "cd ~ && rg foo < notes.txt",
        "cd ~ && rg foo <<'EOF'\nfoo\nEOF",
        "cd ~ && rg foo <<< bar",
        "grep --directories=skip foo /etc/*",
        "ssh host <<'EOF'\ncd /srv/app\nfind . -name x\nEOF",
        "ssh host 'cat > notes.md' <<'EOF'\nfind / -name x\nEOF",
        "bash run.sh; cat > notes.md <<'EOF'\nfind / -name x\nEOF",
        "cd ~ && command -V du",
        "git commit -m 'avoid $(find / -name x)'",
        "echo '$(find ~ -name x)' >> notes.md",
        'echo "\\$(find / -name x)"',
        "timeout 20 bash -c 'du -sh /'",
        "ssh host 'timeout 20 du -xsh /'",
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


@pytest.mark.parametrize(
    ("command", "cwd", "folder"),
    [
        ("fd foo ~", REPO, "the home folder"),
        ("rg foo", "/", "the whole disk"),
        ("cd / && find . -name x", REPO, "the whole disk"),
        ("find /System/Volumes/Data -name x", REPO, "the whole disk"),
        ("find /home -name x", REPO, "every home folder"),
    ],
)
def test_reason_names_the_folder(command: str, cwd: str, folder: str) -> None:
    assert f"walks {folder}," in guard.detect(command, cwd, HOME)


def _repo(path: Path, index_bytes: int) -> str:
    (path / ".git").mkdir(parents=True)
    with open(path / ".git" / "index", "wb") as f:
        f.truncate(index_bytes)
    return str(path)


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("grep -rn foo .", True),
        ("grep -rln foo --include='*.py' . | head", True),
        ("grep -rn foo", True),
        ("cd src && grep -rn foo ..", True),
        ("grep -rn foo src", False),
        ("grep -rn '<div' src", False),
        ('grep -rn ">=" src', False),
        ("grep -rn \\<foo src", False),
        ("grep -rn '<div' .", True),
        ("grep -rn foo 2>/dev/null", True),
        ("grep -rn foo src > out.txt", False),
        ("grep -rn foo src #< note", False),
        ("grep -rn 'a\\\\b' src", False),
        ("grep -rn a\\\\ src", False),
        ("grep -rn '' src", False),
        ("grep -rn '2>&1' src", False),
        ('grep -rn "2>/dev/null" src', False),
        ("grep -rn '2>&1' .", True),
        ("grep -rn foo -m2 <(ls | head)", False),
        ("grep -rFf <(cut -d, -f1 ids.csv) src", False),
        ("grep -rn $(cat pattern) src", False),
        ("grep -rn `cat pattern` src", False),
        ("grep -rn $(cat pattern) .", True),
        ("n=$((1 + 2)); grep -rn foo src", False),
        ('grep -n "a|b" -r <(gh api "x/y") | grep -in z', False),
        ("echo \"== $n $(grep -rlE \"#$n\" src | head -4 | tr 'x' ' ')\"", False),
        ('echo "== $(grep -rlE "#$n" . | head -4)"', True),
        ('f="$(dirname "$0")"; grep -rn foo "$f/src"', False),
        ('f="$(dirname "$0")"; grep -rn foo .', True),
        ("cd src && grep -rn foo .", False),
        ("git grep -n foo", False),
        ("rg foo .", False),
        ("find . -name foo.py", False),
        ("grep -n foo README.md", False),
    ],
)
def test_grep_from_the_top_of_a_large_repository(
    tmp_path: Path, command: str, denied: bool
) -> None:
    repo = _repo(tmp_path / "big", guard.BIG_INDEX)
    reason = guard.detect(command, repo, HOME)
    assert bool(reason) is denied
    if reason:
        assert "git grep" in reason and repo in reason
    small = _repo(tmp_path / "small", 1000)
    assert guard.detect(command, small, HOME) is None


def test_repositories_here_say_nothing_about_another_host(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "big", guard.BIG_INDEX)
    assert guard.detect(f"grep -rn foo {repo}", REPO, HOME)
    assert guard.detect(f"ssh host 'grep -rn foo {repo}'", REPO, HOME) is None


def test_a_linked_worktree_of_a_large_repository(tmp_path: Path) -> None:
    _repo(tmp_path / "gitdir", guard.BIG_INDEX)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".git").write_text("gitdir: ../gitdir/.git\n", encoding="utf-8")
    assert guard.detect("grep -rn foo .", str(tree), HOME)
    (tree / ".git").write_text("gitdir: ../gone\n", encoding="utf-8")
    assert guard.detect("grep -rn foo .", str(tree), HOME) is None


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
