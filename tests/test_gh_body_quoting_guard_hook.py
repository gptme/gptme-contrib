"""Tests for the gh body quoting guard (Claude Code PreToolUse hook).

The guard denies gh commands whose text arguments would be built by shell
expansion, and gh commands it cannot tokenize with confidence. It is a mistake
guard, not a sandbox: these tests pin the supported and refused boundary.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HOOK_DIR = Path(__file__).parent.parent / "scripts" / "claude-code-hooks"
_GUARD_PATH = _HOOK_DIR / "gh-body-quoting-guard.py"

# The guard imports its sibling ``shell_tokens`` module by bare name. Make the
# same module importable here so exception classes match across both imports.
if str(_HOOK_DIR) not in sys.path:
    sys.path.insert(0, str(_HOOK_DIR))
import shell_tokens  # noqa: E402


def _load_guard() -> Any:
    spec = importlib.util.spec_from_file_location("gh_body_quoting_guard", _GUARD_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


@pytest.fixture(autouse=True)
def force_legacy_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the retained legacy corpus independent of installed gptme policy."""
    monkeypatch.setattr(guard, "find_gptme_util", lambda _cwd: None)


def _bash(command: str) -> dict[str, Any]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def _decision(command: str) -> str | None:
    result = guard.check(_bash(command))
    if result is None:
        return None
    output = result["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    decision = output["permissionDecision"]
    assert isinstance(decision, str)
    return decision


def _is_denied(command: str) -> bool:
    return _decision(command) == "deny"


# --- Denied: active expansions inside gh text or path arguments -----------

DENIED_EXPANSIONS = [
    # Exact mixed-prefix bypass: literal prefix, then a command substitution.
    "gh pr comment 1 --body 'x '\"$(cmd)\"",
    # Reverse ordering.
    "gh pr comment 1 --body \"$(cmd)\"'x'",
    # Unquoted prefix, then double-quoted backticks.
    'gh pr comment 1 --body x"`cmd`"',
    # Flag name split out as its own quoted word.
    "gh pr comment 1 '--body' \"x $(cmd)\"",
    'g"h" pr comment 1 --body "$(cmd)"',
    r'g\h pr comment 1 --body "$(cmd)"',
    '(g"h" pr comment 1 --body "$(cmd)")',
    "g''h pr comment 1 --body \"$(cmd)\"",
    "g$''h pr comment 1 --body \"$(printf changed)\"",
    r'''g$'\x68' pr comment 1 --body "$(printf changed)"''',
    r'''$'\x67\x68' pr comment 1 --body "$(printf changed)"''',
    'coproc gh pr comment 1 --body "$HOME"',
    'g$()h pr comment 1 --body "$(cmd)"',
    'g`true`h pr comment 1 --body "$HOME"',
    'gh pr comment 1 --body="$(cmd)"',
    'gh pr comment 1 -b"$(cmd)"',
    'gh pr comment 1 -b="$(cmd)"',
    'g"h" pr comment 1 -b "$(cmd)"',
    'gh pr create -t "$(cmd)"',
    'gh release create v1 -n "$(cmd)"',
    'gh api -F title="$(cmd)"',
    'gh pr create --title "$(cmd)"',
    'gh release create v1 --notes "`cmd`"',
    'gh api -fbody="$(cmd)"',
    'gh api -f body="$(cmd)"',
    'gh api -F body="$HOME"',
    'gh api --field=body="$(cmd)"',
    'gh pr comment 1 --body "$5"',
    "gh pr comment 1 --body $HOME",
    'g\\\nh pr comment 1 --body "$(printf changed)"',
    "gh api repos/owner/repo/issues/1 -X PATCH -f body=~",
    "gh api -f body=prefix:~",
    "gh pr comment 1 --body x --body-file $NOTES",
    "gh pr comment 1 --body *",
    "gh pr comment 1 --body {a,b}",
]


@pytest.mark.parametrize("command", DENIED_EXPANSIONS)
def test_active_expansion_in_gh_text_is_denied(command: str) -> None:
    assert _is_denied(command)


# --- Denied: unsupported shell syntax for a gh command ---------------------

DENIED_UNSUPPORTED = [
    'gh pr comment 1 --body "unterminated',
    "gh pr comment 1 --body 'unterminated",
    "gh pr comment 1 --body x \\\n  y",
    "gh pr comment 1 --body `cmd`",
    "gh pr comment 1 --body ${HOME}",
    "gh pr comment 1 --body $'x'",
    'gh pr comment 1 --body $"x"',
    "{ gh pr comment 1 --body x; }",
    "(gh pr comment 1 --body x)",
    "gh pr comment 1 --body x &",
    # Unquoted heredoc bodies are expanded by the shell; here-strings are
    # not modelled. Quoted heredocs need a terminator line.
    "gh pr comment 1 --body-file - <<EOF\nx\nEOF",
    "gh pr comment 1 --body-file - <<< x",
    "gh pr comment 1 --body-file - <<'EOF'\nx\n",
    "gh pr comment 1 --body-file - <<'EOF'",
    'gh pr comment 1 --body-file - <<"E$X"\nx\nE$X',
    # A redirection never hides an expansion in gh's own arguments.
    'gh pr comment 1 --body "$(cmd)" 2>&1',
    'gh pr comment 1 --body "$HOME" > /tmp/out',
    'gh pr comment 1 --body x > "$(touch y)"',
    "gh pr comment 1 --body x >| /tmp/out",
    "gh pr comment 1 --body x |& tee log",
    "if true; then gh pr comment 1 --body x; fi",
    "gh pr comment 1 --body x && echo $(date)",
    'echo ok; gh pr comment 1 --body x && gh pr comment 2 --body "$(x)"',
    "$HOME/bin/gh pr comment 1 --body 'x'",
]


@pytest.mark.parametrize("command", DENIED_UNSUPPORTED)
def test_unsupported_gh_syntax_is_denied_not_allowed(command: str) -> None:
    assert _is_denied(command)


# --- Denied: gh behind wrappers the guard does not interpret ---------------

DENIED_WRAPPERS = [
    "env gh pr comment 1 --body x",
    "/usr/bin/env gh pr comment 1 --body 'x'",
    "command gh pr comment 1 --body x",
    "timeout 5 gh pr comment 1 --body x",
    "xargs gh pr comment 1 --body x",
    "bash -c 'gh pr comment 1 --body x'",
    "GH_TOKEN=abc gh pr comment 1 --body 'x'",
    "echo ok && env X=1 gh pr view 1",
]


@pytest.mark.parametrize("command", DENIED_WRAPPERS)
def test_gh_behind_wrapper_is_denied(command: str) -> None:
    assert _is_denied(command)


# --- Denied: malformed text flags -------------------------------------------

DENIED_MALFORMED = [
    "gh pr comment 1 --body",
    "gh pr comment 1 -b",
    "gh pr create --title",
    "gh pr edit 1 --add-label x --body",
    "gh api -f",
    "gh api -f body",
    "gh api -F body",
    "gh api -fbody",
    "gh api --field body",
]


@pytest.mark.parametrize("command", DENIED_MALFORMED)
def test_missing_text_flag_value_is_denied(command: str) -> None:
    assert _is_denied(command)


# --- Denied: a later command in a sequence is still checked -----------------

DENIED_LATER_COMMAND = [
    'echo ok && gh pr comment 1 --body "$(cmd)"',
    'git status; gh pr comment 1 --body "$(cmd)"',
    "echo hi | gh issue comment 1 --body $X",
    'true\ngh pr comment 1 --body "`cmd`"',
    "echo ok || gh pr comment 1 --body 'fine' --body \"$(cmd)\"",
]


DENIED_HEREDOC_SCRIPTS = [
    # A heredoc fed to a shell is a script: a gh command inside it is not
    # checked as an argument list, so refuse it like ``bash -c 'gh ...'``.
    "bash <<'EOF'\ngh pr comment 1 --body \"$(cmd)\"\nEOF",
    "sh -s <<'EOF'\ngh pr comment 1 --body x\nEOF",
    "cat <<'EOF' | bash\ngh pr comment 1 --body \"$(cmd)\"\nEOF",
    # A shell that is not the head word, or a remote shell, runs it too.
    "ssh host <<'EOF'\ngh pr comment 1 --body \"$(cmd)\"\nEOF",
    "docker exec -i c bash <<'EOF'\ngh pr comment 1 --body x\nEOF",
    "kubectl exec -i p -- sh <<'EOF'\ngh pr comment 1 --body x\nEOF",
    "python3 - <<'EOF'\nsubprocess.run(['gh', 'pr', 'comment'])\nEOF",
]


@pytest.mark.parametrize("command", DENIED_HEREDOC_SCRIPTS)
def test_heredoc_script_running_gh_is_denied(command: str) -> None:
    assert _is_denied(command)


@pytest.mark.parametrize(
    "invocation",
    [
        "gh codespace ssh -c example",
        "gh cs ssh -c example",
        "gh custom-alias",
        "gh extension exec custom",
        "gh -R owner/repo codespace ssh -c example",
    ],
)
def test_gh_execution_subcommands_are_not_heredoc_data_sinks(invocation: str) -> None:
    # Only inspect inert command text: no remote connection or alias is run.
    command = f"{invocation} <<'EOF'\ngh pr view 1\nEOF"
    assert guard.evaluate(command) == guard.WRAPPER_REASON


@pytest.mark.parametrize("command", DENIED_LATER_COMMAND)
def test_later_gh_command_in_sequence_is_checked(command: str) -> None:
    assert _is_denied(command)


# --- Allowed: literal text, including single quotes and escapes -------------

ALLOWED_GH = [
    "gh pr comment 1 --body 'x `cmd` $5 $(not) ${NOPE}'",
    "gh pr comment 1 --body '$(cmd)'",
    "gh pr comment 1 --body-file notes.md",
    "gh repo edit --description '--body'",
    "gh repo edit --description '--title'",
    # A long option's value is data, never a text flag (#2934 follow-up).
    "gh pr edit 1 --add-label '--body'",
    "gh issue edit 1 --remove-label '--title'",
    "gh pr create --title 'T' --body 'B' --base '--body'",
    "gh issue list --search '--body'",
    "gh pr comment 1 --body-file -",
    "gh pr comment 1 --body-file=notes.md",
    "gh pr comment 1 --body \\`x\\`",
    "gh pr comment 1 --body 'it'\\''s fine'",
    'gh pr comment 1 --body "cost \\$5 and \\`x\\`"',
    'gh pr comment 1 --body "plain text"',
    "gh pr comment 1 --body 'the \"--body\" flag'",
    "gh pr comment 1 '--body' 'literal $5'",
    "gh pr comment 1 --body=plain",
    "gh pr comment 1 -b plain",
    "gh pr comment 1 -bplain",
    "gh pr comment 1 -b=plain",
    "gh pr create -t 'Title' -b 'Body'",
    "gh release create v1 -n 'notes'",
    "gh api -fbody='hi'",
    "gh api -f body='hi $5'",
    "gh api -F body=@notes.md",
    "gh api repos/{owner}/{repo}/issues -f body='x'",
    "gh pr view 1 --json number,title",
    "gh pr review 12 --body 'LGTM' --comment",
    "gh browse 12 -n",
    "gh pr comment 1 --body-file '--body'",
    "gh pr view 1 --json title --template '--body'",
    "gh pr view 1 --json title -t '--body'",
    "gh api -f body='~'",
    "/usr/bin/gh pr comment 1 --body 'x'",
    "gh -R owner/repo pr comment 1 --body 'x'",
    "gh --repo=owner/repo pr comment 1 --body 'x'",
    "gh pr comment 1 --body 'x' # $(cmd) \"unbalanced",
    "gh pr comment 1 --body x#y",
    "echo ok && gh pr comment 1 --body 'x' ; echo done",
    "gh pr comment 1 --body 'safe' && gh pr comment 2 --body 'also $5'",
    # Plain redirections do not touch gh's arguments (ErikBjare/bob#1897).
    "gh pr comment 1 --body x > /tmp/out",
    "gh pr comment 1 --body x 2>&1",
    "gh pr view 1 -R o/r 2>&1",
    "gh run view 5 --log-failed > /tmp/x.log",
    "gh pr view 1 --json state --jq .state 2>/dev/null || echo none",
    "gh pr checks 1 &> /tmp/checks.log",
    # Quoted-delimiter heredocs are literal data for --body-file -.
    "gh pr create --title x --body-file - <<'EOF'\nsee `foo` and $(x) ${Y}\nEOF",
    'gh pr comment 1 --body-file - << "EOF"\nliteral $5\nEOF',
    "gh pr comment 1 --body-file - <<\\EOF\nx\nEOF\necho done",
    "gh pr comment 1 --body-file - <<-'EOF'\n\tindented\n\tEOF",
    'gh api repos/o/r/issues/1/comments --input - <<\'EOF\'\n{"body": "x"}\nEOF',
    # Writing a body file that mentions gh is not running gh.
    "cat > /tmp/body.md <<'EOF'\nRun gh pr view 1 --body \"$(x)\"\nEOF",
    "tee /tmp/body.md <<'EOF'\nmentions gh\nEOF",
    "cat <<'EOF' | gh pr create --title t --body-file -\nsee gh docs\nEOF",
    "gh -R owner/repo pr comment 1 --body-file - <<'EOF'\nsee gh docs\nEOF",
    "gh --repo=owner/repo issue create --body-file - <<'EOF'\nsee gh docs\nEOF",
    'gh api graphql --input - <<\'EOF\'\n{"query": "gh docs"}\nEOF',
    # Termination matters: if the tab-stripped terminator were missed, the
    # body would run to end of input and the command would be refused.
    "gh pr create --body-file - <<-'EOF'\n\tx\n\tEOF\necho done",
]


@pytest.mark.parametrize("command", ALLOWED_GH)
def test_literal_gh_text_is_allowed(command: str) -> None:
    assert _decision(command) is None


# --- Allowed: commands that merely mention gh --------------------------------

ALLOWED_NON_GH = [
    "echo 'gh pr comment 1 --body \"$(cmd)\"'",
    'echo "gh pr comment 1 --body x"',
    "git commit -m 'use gh pr comment --body x'",
    "echo gh is great",
    "ls ghost ghostty",
    "echo $(date)",
    "ls `pwd`",
    'echo "$HOME" && make test',
    # Unsupported syntax is not gh evidence merely because common tools use
    # options beginning with (or exactly equal to) gh's short text flags.
    "find . -name '*.py' 2>/dev/null",
    "find . -type f -follow -newer stamp 2>/dev/null",
    "head -n 20 log.txt 2>&1",
    "pytest -n auto 2>&1 | tail",
    "tail -f out > x",
    "rm -f $(ls *.tmp)",
    "sort -t : input > output",
    "grep -b needle input 2>/dev/null",
    "awk -F : '{print $1}' input > output",
]


@pytest.mark.parametrize("command", ALLOWED_NON_GH)
def test_non_gh_commands_are_not_affected(command: str) -> None:
    assert _decision(command) is None


def test_unsupported_non_gh_command_with_gh_word_is_denied() -> None:
    # Documented false positive: unsupported syntax plus a standalone gh word
    # is denied even when gh is only prose. Fail closed rather than guess.
    assert _is_denied("echo $(date) and gh")


# --- Envelope: malformed or non-Bash payloads are a no-op -------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": "Read", "tool_input": {"command": "gh pr comment 1 --body $(x)"}},
        {"tool_name": "Bash", "tool_input": "gh pr comment 1 --body $(x)"},
        {"tool_name": "Bash", "tool_input": {"command": ["gh", "pr", "$(x)"]}},
        {"tool_name": "Bash", "tool_input": {"command": None}},
        {"tool_name": "Bash", "tool_input": {}},
        {"tool_name": "Bash"},
        [],
        "gh pr comment 1 --body $(x)",
        {},
    ],
)
def test_malformed_or_non_bash_payload_is_noop(payload: Any) -> None:
    assert guard.check(payload) is None


# --- Safety: the hook never executes the command it inspects ----------------


def test_command_substitution_is_never_executed(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    command = f'gh pr comment 1 --body "$(touch {marker})"'
    assert _is_denied(command)
    assert not marker.exists()


def test_deny_reason_does_not_echo_raw_command() -> None:
    result = guard.check(_bash('gh pr comment 1 --body "SECRET$(printf token)"'))
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason
    assert "SECRET" not in reason
    assert "printf" not in reason


# --- Entry points: subprocess JSON and in-process main ----------------------


def _run_hook(stdin_text: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_GUARD_PATH)],
        input=stdin_text,
        capture_output=True,
        text=True,
        cwd=cwd,
        env={**os.environ, "PATH": ""},
        timeout=30,
        check=False,
    )


def test_subprocess_entry_point_denies_with_json(tmp_path: Path) -> None:
    proc = _run_hook(
        json.dumps(_bash('gh pr comment 1 --body "$(printf SECRET-TOKEN)"')),
        cwd=tmp_path,
    )
    assert proc.returncode == 0
    assert proc.stderr == ""
    output = json.loads(proc.stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "SECRET-TOKEN" not in proc.stdout


def test_subprocess_entry_point_allows_silently(tmp_path: Path) -> None:
    proc = _run_hook(json.dumps(_bash("gh pr comment 1 --body 'x'")), cwd=tmp_path)
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_subprocess_entry_point_malformed_envelope_is_allowed(tmp_path: Path) -> None:
    proc = _run_hook("{not json", cwd=tmp_path)
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_in_process_main_denies(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(json.dumps(_bash("gh pr comment 1 --body 'x '\"$(cmd)\""))),
    )
    assert guard.main() == 0
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"


def test_in_process_main_allows_silently(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_bash("gh pr view 1"))))
    assert guard.main() == 0
    assert capsys.readouterr().out == ""


def test_in_process_main_malformed_stdin_is_allowed(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("{"))
    assert guard.main() == 0
    assert capsys.readouterr().out == ""


# --- shell_tokens: tokenizer structure --------------------------------------


def test_split_commands_separators() -> None:
    commands = shell_tokens.split_commands("a; b && c || d | e\nf")
    assert [cmd[0].value for cmd in commands] == ["a", "b", "c", "d", "e", "f"]


def test_single_quote_escape_join_keeps_fragment_structure() -> None:
    (cmd,) = shell_tokens.split_commands("gh pr comment 1 --body 'it'\\''s'")
    word = cmd[-1]
    assert word.value == "it's"
    assert [(f.kind, f.text) for f in word.fragments] == [
        ("single", "it"),
        ("escaped", "'"),
        ("single", "s"),
    ]


def test_double_quoted_dollar_is_flagged_single_quoted_is_not() -> None:
    (double,) = shell_tokens.split_commands('echo "x$HOME"')
    (single,) = shell_tokens.split_commands("echo 'x$HOME'")
    assert double[1].value == "x$HOME"
    assert double[1].expands is True
    assert single[1].value == "x$HOME"
    assert single[1].expands is False


def test_unquoted_glob_is_dynamic_quoted_glob_is_not() -> None:
    (globbed,) = shell_tokens.split_commands("ls *")
    (quoted,) = shell_tokens.split_commands("ls '*'")
    assert globbed[1].dynamic is True
    assert quoted[1].dynamic is False


def test_trailing_comment_is_dropped() -> None:
    (cmd,) = shell_tokens.split_commands("a b # c $(d)")
    assert [w.value for w in cmd] == ["a", "b"]


@pytest.mark.parametrize(
    "command",
    [
        "echo $(x)",
        "echo `x`",
        "echo ${X}",
        "echo $'x'",
        "echo 'open",
        'echo "open',
        "a &",
        "(a)",
        "a > b",
        "a < b",
        "a \\\n b",
    ],
)
def test_unsupported_syntax_raises(command: str) -> None:
    with pytest.raises(shell_tokens.Unsupported):
        shell_tokens.split_commands(command)


def test_quoted_heredoc_body_is_data_not_commands() -> None:
    command = "cat <<'EOF' > out; echo after\nrm -rf $(x)\nEOF\necho next"
    pipelines = shell_tokens.split_pipelines(command, redirects=True, heredocs=True)
    assert [[[w.value for w in st] for st in p.stages] for p in pipelines] == [
        [["cat"]],
        [["echo", "after"]],
        [["echo", "next"]],
    ]
    assert pipelines[0].stage_heredocs == (("rm -rf $(x)",),)
    assert pipelines[0].has_redirections
    assert pipelines[1].stage_heredocs == ((),)


def test_command_after_heredoc_terminator_is_scanned() -> None:
    command = (
        "gh pr create --body-file - <<-'EOF'\n\tx\n\tEOF\ngh pr comment 1 --body \"$X\""
    )
    first, second = shell_tokens.split_pipelines(command, redirects=True, heredocs=True)
    assert first.stage_heredocs == (("x",),)
    (words,) = second.stages
    assert [w.value for w in words][:3] == ["gh", "pr", "comment"]
    assert words[-1].dynamic
    assert guard._gh_reason(words) == guard.UNSUPPORTED_REASON


def test_heredoc_strip_tabs_and_multiple_bodies() -> None:
    command = "cmd <<-'A' <<'B'\n\tone\n\tA\ntwo\nB"
    (pipeline,) = shell_tokens.split_pipelines(command, redirects=True, heredocs=True)
    assert pipeline.stage_heredocs == (("one", "two"),)


@pytest.mark.parametrize(
    "command",
    [
        "cat <<EOF\nx\nEOF",  # unquoted: body is expanded
        "cat <<'EOF'\nx",  # no terminator
        "cat <<''\n\n",  # empty delimiter
        "cat <<< x",  # here-string
        "<<'EOF'\nx\nEOF",  # no command words
    ],
)
def test_unsupported_heredocs_raise(command: str) -> None:
    with pytest.raises(shell_tokens.Unsupported):
        shell_tokens.split_pipelines(command, redirects=True, heredocs=True)


def test_heredocs_stay_unsupported_without_opt_in() -> None:
    with pytest.raises(shell_tokens.Unsupported):
        shell_tokens.split_pipelines("cat <<'EOF'\nx\nEOF", redirects=True)
    with pytest.raises(ValueError):
        shell_tokens.split_pipelines("cat", heredocs=True)
