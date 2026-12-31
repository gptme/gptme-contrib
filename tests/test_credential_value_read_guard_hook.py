"""Credential-print policy, migrated from the former reach-only contract.

The full old corpus remains in git and on the preserved core policy branch.
This suite retains ordinary named reads and adds content-aware search/loading
controls. Unsupported syntax, wrappers and missing paths are no longer blanket
refusals; helper-specific strict-parser tests are retired with that parser.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HOOK = (
    Path(__file__).parent.parent
    / "scripts/claude-code-hooks/credential-value-read-guard.py"
)
_SPEC = importlib.util.spec_from_file_location("credential_print_guard_test", _HOOK)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = guard
_SPEC.loader.exec_module(guard)


def decision(command: str, cwd: Path | None = None) -> dict[str, Any] | None:
    result: dict[str, Any] | None = guard.check(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            **({"cwd": str(cwd)} if cwd else {}),
        }
    )
    return result


NAMED_READS = [
    "cat .env",
    "cat ./.env.local",
    "/bin/cat .env",
    'c"a"t .env',
    "\\cat .env",
    "head -5 .env",
    "tail -n 3 .env",
    "sed -n 1,20p ~/.config/gptme/config.local.toml",
    "awk -F= '{print $2}' .env",
    "grep KEY .env",
    "grep -n KEY .env.staging",
    "rg KEY .env",
    "cd /tmp && tail .env | cut -d= -f2",
    "less /home/agent/workspace/.env",
    "bat config.local.toml",
    'cat "$HOME/.env"',
    "rg -L KEY .env",
    "grep -e KEY .env",
]


@pytest.mark.parametrize("command", NAMED_READS)
def test_named_value_reads_remain_refused(command: str) -> None:
    assert decision(command)


@pytest.mark.parametrize(
    "reader",
    [
        "cat",
        "head -3",
        "tail -n 2",
        "sed -n 1p",
        "awk 1",
        "grep TOKEN",
        "rg TOKEN",
        "jq .",
        "yq .",
        "dd if=",
    ],
)
@pytest.mark.parametrize(
    "filename", [".env", ".env.local", ".env.test", "config.local.toml"]
)
def test_ordinary_credential_files(reader: str, filename: str, tmp_path: Path) -> None:
    (tmp_path / filename).write_text("TOKEN=synthetic-fixture-only\n")
    command = reader + ("" if reader.endswith("=") else " ") + filename
    assert decision(command, tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "source .env",
        ". .env",
        "set -a; . .env; set +a; ./run.sh",
        "grep -c TOKEN .env",
        "grep -A2 -c KEY .env",
        "grep -c --context=3 KEY .env",
        "grep -l TOKEN .env",
        "grep -q TOKEN .env",
        "grep --count TOKEN .env",
        "rg --files-with-matches TOKEN .env",
        "grep -oE '^[A-Z_]+=' .env",
        "cat .env | cut -d= -f1",
        "cat .env | grep -oE '^[A-Z_]+='",
        "wc -l .env",
        'result=$(cat .env); test -n "$result"',
        "test -f .env",
        "ls -la .env",
        "cat .env.example",
        "cat .env.staging.sample",
        "cat .env.template",
        "cat .env.dist",
        "cat .envrc",
        "grep -n '\\.env' app.py",
        "echo 'cat .env'",
        "AGENT_ALLOW_CREDENTIAL_READ=1 cat .env",
        "BOB_ALLOW_CREDENTIAL_READ=1 cat .env",
    ],
)
def test_loading_names_counts_captures_and_override_remain_allowed(
    command: str,
) -> None:
    assert decision(command) is None


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    (tmp_path / ".env").write_text('TOKEN="first\nSECOND_LINE\n"\n# a comment\n')
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/config.local.toml").write_text('key = "synthetic-fixture-only"\n')
    (tmp_path / "app.py").write_text("print('hello')\n")
    return tmp_path


@pytest.mark.parametrize(
    "command",
    [
        "cat .e*",
        "cat ./.[e]nv",
        "cat sub/*.toml",
        "grep -rn TOKEN .",
        "grep -rn SECOND_LINE .",
        "grep -rn key sub",
        "rg -uu TOKEN .",
        "cd sub && cat *.toml",
        "grep -r --include='*.toml' key .",
    ],
)
def test_globs_and_matching_shallow_searches_are_refused(
    command: str, tree: Path
) -> None:
    assert decision(command, tree)


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn 'def check' .",
        "grep -rn '^# a comment' .",
        "grep -r TOKEN app.py",
        "grep -r TOKEN --include='*.py' .",
        "grep -r TOKEN --exclude='.env*' .",
        "grep -rl TOKEN .",
        "grep -rc TOKEN .",
        "rg TOKEN app.py",
        "cat *.py",
        "grep -rn TOKEN missing-directory",
        "timeout 2 grep -c TOKEN .env",
        "env cat app.py",
        "python3 script.py cat",
        "ssh host uptime",
        'for file in *.py; do echo "$file"; done',
        "result=$(find . -name '*.py'); rg 'def check' app.py",
    ],
)
def test_unrelated_or_value_free_searches_are_allowed(command: str, tree: Path) -> None:
    assert decision(command, tree) is None


@pytest.mark.parametrize(
    "command",
    [
        "bash -x run.sh",
        "sh -eux run.sh",
        "set -x",
        "set -o xtrace",
        "BASH_XTRACEFD=1 ./run.sh",
    ],
)
def test_xtrace_is_refused(command: str) -> None:
    assert decision(command)


@pytest.mark.parametrize(
    "command",
    ["env", "env | grep TOKEN", "printenv | sort", "export -p", "declare -x", "set"],
)
def test_environment_value_dumps_are_refused(command: str) -> None:
    assert decision(command)


@pytest.mark.parametrize(
    "command",
    [
        "env | cut -d= -f1",
        "env | grep -c TOKEN",
        "env | wc -l",
        "printenv HOME",
        "compgen -e",
        "env FOO=1 python3 app.py",
        "env -i PATH=$PATH ls",
        "set -euo pipefail",
        "set +x",
        "./run.sh -x",
        "ssh -x host uptime",
        "AGENT_ALLOW_XTRACE=1 bash -x no-secrets.sh",
        "BOB_ALLOW_XTRACE=1 bash -x no-secrets.sh",
    ],
)
def test_safe_environment_and_trace_controls(command: str) -> None:
    assert decision(command) is None


def test_override_is_local_to_its_command() -> None:
    assert decision("AGENT_ALLOW_CREDENTIAL_READ=1 cat .env; cat .env")
    assert decision("echo AGENT_ALLOW_CREDENTIAL_READ=1; cat .env")
    assert decision("AGENT_ALLOW_XTRACE=1 bash -x safe.sh; bash -x run.sh")


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'docs: mention cat .env and bash -x'",
        "cat > note.md <<'EOF'\nnever cat .env or set -x\nEOF",
    ],
)
def test_prose_stays_data(command: str) -> None:
    assert decision(command) is None


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"tool_name": "Read"},
        {"tool_name": "Bash", "tool_input": "cat .env"},
        {"tool_name": "Bash", "tool_input": {"command": 1}},
    ],
)
def test_malformed_or_other_payload_is_noop(payload: Any) -> None:
    assert guard.check(payload) is None


def test_hook_json_never_contains_file_contents(tree: Path) -> None:
    response = decision("cat sub/config.local.toml", tree)
    assert response
    assert response["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "synthetic-fixture-only" not in json.dumps(response)
    assert "cat sub/config.local.toml" not in json.dumps(response)


def test_main_json_and_malformed_input(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = io.StringIO()
    monkeypatch.setattr(guard.sys, "stdout", stdout)
    monkeypatch.setattr(guard.sys, "stdin", io.StringIO("not json"))
    assert guard.main() == 0
    assert stdout.getvalue() == ""
    monkeypatch.setattr(
        guard.sys,
        "stdin",
        io.StringIO(
            json.dumps({"tool_name": "Bash", "tool_input": {"command": "cat .env"}})
        ),
    )
    assert guard.main() == 0
    assert (
        json.loads(stdout.getvalue())["hookSpecificOutput"]["permissionDecision"]
        == "deny"
    )


def test_standalone_process_agrees_with_imported_hook(tree: Path) -> None:
    for command in [
        "cat .env",
        "source .env",
        "grep -rn SECOND_LINE .",
        "grep -rn unrelated .",
    ]:
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(tree),
        }
        proc = subprocess.run(
            [sys.executable, str(_HOOK)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            check=True,
        )
        assert (json.loads(proc.stdout) if proc.stdout else None) == guard.check(
            payload
        )


@pytest.mark.parametrize("reader", ["cat", "head", "jq .", "yq ."])
def test_find_with_literal_credential_name_and_printing_reader(reader: str) -> None:
    assert decision("find . -name '.env*' -exec " + reader + " {} +")


def test_find_names_and_counts_remain_allowed() -> None:
    assert decision("find . -name '.env*' -print") is None
    assert decision("find . -name '.env*' -exec grep -c TOKEN {} +") is None


ALLOWED_NAMED = [
    "grep -c KEY .env",
    "grep -l SUPABASE_URL .env",
    "grep -q '^OPENROUTER_API_KEY=' .env && echo set",
    "grep -cn KEY .env.local",
    "rg -l KEY .env",
    "rg -q KEY .env",
    "wc -l .env",
    "source .env && ./run.sh",
    "set -a; . .env; set +a; ./run.sh",
    "test -f .env && echo present",
    "ls -la .env",
    "cat .env.example",
    "cat .env.staging.example | head -20",
    "cat .env.local.template",
    "grep foo .envrc",
    "cat .venv/pyvenv.cfg",
    "git commit -m 'document .env loading'",
    "echo .env",
    "AGENT_ALLOW_CREDENTIAL_READ=1 grep -n '^#' .env",
    "BOB_ALLOW_CREDENTIAL_READ=1 cat .env",
    "FOO=1 AGENT_ALLOW_CREDENTIAL_READ=1 cat .env",
]


@pytest.mark.parametrize("command", ALLOWED_NAMED)
def test_prior_allowed_named_remain_allowed(command: str) -> None:
    assert decision(command) is None


COMMIT_MESSAGE_HEREDOCS = [
    "git commit -m \"$(cat <<'EOF'\nfix: stop using rg and head [bug]\nEOF\n)\"",
    "gh pr create --body \"$(cat <<'EOF'\nrg and ag, grep * too\nEOF\n)\"",
    "git commit -F - <<'EOF'\nuse ack and head [bug]\nEOF",
    "echo 'x;y' && git commit -F - <<'EOF'\nhead [bug]\nEOF",
    "echo 'x\ny' ; gh pr create --body-file - <<'EOF'\nhead [bug]\nEOF",
]


@pytest.mark.parametrize("command", COMMIT_MESSAGE_HEREDOCS)
def test_prior_commit_message_heredocs_remain_allowed(command: str) -> None:
    assert decision(command) is None


def test_deleted_cwd_still_checks_named_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gone() -> str:
        raise FileNotFoundError("fixture cwd was removed")

    monkeypatch.setattr(guard.os, "getcwd", gone)
    assert decision("cat .env")
    assert decision("echo hello") is None


def test_read_policy_reason_is_reusable() -> None:
    reason = guard.evaluate("cat .env")
    response = decision("cat .env")
    assert response
    assert reason == response["hookSpecificOutput"]["permissionDecisionReason"]
    assert guard.evaluate("source .env") is None


@pytest.mark.parametrize(
    "command", ["grep -F 'needle' ordinary.txt", "grep -m '2' needle ordinary.txt"]
)
def test_reader_flags_and_patterns_are_not_message_prose(command: str) -> None:
    assert guard._strip_prose(command) == command


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'ordinary message'",
        "git -C work commit -m 'ordinary message'",
        "gh pr comment 1 --body 'ordinary message'",
    ],
)
def test_message_prose_is_removed_only_for_message_operations(command: str) -> None:
    assert "ordinary message" not in guard._strip_prose(command)


@pytest.mark.parametrize(
    "option",
    [
        "--label",
        "--group-separator",
        "--exclude-from",
        "--binary-files",
        "--devices",
        "--directories",
        "--encoding",
        "--replace",
        "--ignore-file",
        "--context-separator",
    ],
)
def test_required_option_values_are_not_reinterpreted_as_flags(option: str) -> None:
    parsed = guard._parse_grep([option, "-c", "needle", "ordinary.txt"])
    assert "c" not in parsed.letters
    assert parsed.patterns == ["needle"]
    assert parsed.files == ["ordinary.txt"]


def test_explicit_pattern_collection_and_names_only_classification() -> None:
    assert guard._grep_is_names_only("grep -o -e '^[A-Z_]+=' -e '^TOKEN' ordinary.txt")
    assert not guard._grep_is_names_only(
        "grep -o -e '^[A-Z_]+=' -e 'ordinary.*' ordinary.txt"
    )
    assert not guard._grep_is_names_only(
        "grep -o -e '^[A-Z_]+=' -f patterns.txt ordinary.txt"
    )
    assert guard._grep_is_names_only("grep -c -f patterns.txt ordinary.txt")


@pytest.mark.parametrize(
    ("options", "letters"),
    [
        (["--ignore-case"], "i"),
        (["--invert-match"], "v"),
        (["--dereference-recursive"], "R"),
        (["--directories", "recurse"], "r"),
        (["--directories=recurse"], "r"),
        (["-d", "recurse"], "r"),
    ],
)
def test_grep_option_spellings_normalize_to_semantics(
    options: list[str], letters: str
) -> None:
    parsed = guard._parse_grep([*options, "needle", "ordinary.txt"])
    assert all(letter in parsed.letters for letter in letters)
    assert parsed.patterns == ["needle"]
    assert parsed.files == ["ordinary.txt"]


@pytest.mark.parametrize(
    "command",
    [
        "grep --ignore-case -r token .",
        "grep --invert-match -r unmatched .",
        "grep --dereference-recursive TOKEN .",
        "grep -d recurse TOKEN .",
        "grep --directories=recurse TOKEN .",
    ],
)
def test_long_and_directory_search_options_share_content_semantics(
    command: str, tree: Path
) -> None:
    assert decision(command, tree)


def test_option_terminator_preserves_literal_file_operands() -> None:
    parsed = guard._parse_grep(["--", "needle", "-c"])
    assert parsed.patterns == ["needle"]
    assert parsed.files == ["-c"]
    assert "c" not in parsed.letters


def test_background_separator_and_descriptor_tokens() -> None:
    assert guard._split_pipelines("echo one & echo two") == [
        ["echo one "],
        [" echo two"],
    ]
    assert len(guard._split_pipelines("echo one 2>&1")) == 1
    assert len(guard._split_pipelines("echo one &> output.txt")) == 1


@pytest.mark.parametrize(
    "prefix", ["then ", "do ", "! ", "{ ", "(", "time -p ", "timeout --signal TERM 3 "]
)
def test_ordinary_command_positions(prefix: str) -> None:
    tokens = guard._command_tokens(prefix + "cat ordinary.txt")
    assert tokens and tokens[:2] == ["cat", "ordinary.txt"]


def test_compact_stdin_and_output_operands() -> None:
    assert guard._command_tokens("cat<ordinary.txt") == ["cat", "ordinary.txt"]
    assert guard._command_tokens("cat ordinary.txt>output.txt") == [
        "cat",
        "ordinary.txt",
    ]


def test_cwd_possibilities_preserve_start_and_visited_targets(tree: Path) -> None:
    assert decision("cd missing-directory; grep -rn TOKEN .", tree)
    assert decision("cd sub; cd -; grep -rn TOKEN .", tree)
    assert decision("pushd sub; popd; grep -rn TOKEN .", tree)
    assert decision("cd sub; grep -rn TOKEN .", tree)


def test_executable_message_substitutions_remain_available_to_analysis() -> None:
    double = 'git commit -m "$(printf ordinary)"'
    single = "git commit -m '$(printf ordinary)'"
    assert "$(printf ordinary)" in guard._strip_prose(double)
    assert "$(printf ordinary)" not in guard._strip_prose(single)
    assert guard._substitution_bodies(guard._strip_prose(double)) == ["printf ordinary"]
