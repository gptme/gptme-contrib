"""Credential-print policy, migrated from the former reach-only contract.

The full old corpus remains in git and on the preserved core policy branch.
This suite retains ordinary named reads and adds content-aware search/loading
controls. Unsupported syntax, wrappers and missing paths are no longer blanket
refusals; helper-specific strict-parser tests are retired with that parser.
"""

from __future__ import annotations

import importlib.util
import io
import itertools
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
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
    parsed = guard._parse_grep(["grep", option, "-c", "needle", "ordinary.txt"])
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
    parsed = guard._parse_grep(["grep", *options, "needle", "ordinary.txt"])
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
    parsed = guard._parse_grep(["grep", "--", "needle", "-c"])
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


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF' > note.txt && cat .env\ntext\nEOF",
        "cat <<EOF && head .env\ntext\nEOF",
        "git commit -F - <<'EOF' && cat .env\ntext\nEOF",
        "cat <<'EOF' | python3 - && head -5 config.local.toml\ntext\nEOF",
        "cat <<'A' <<'B'; cat .env\none\nA\ntwo\nB",
        "cat <<'EOF'\ntext\nEOF\ncat .env",
        "echo '<<EOF'\ncat .env\nEOF",
        'echo "<<EOF"\ncat .env\nEOF',
        "cat <<< word\ncat .env\nword",
        "bash <<'EOF'\ncat .env\nEOF",
        "cat <<'EOF' | bash\ncat .env\nEOF",
        "bash <<'EOF'\ncat <<X\n$(cat .env)\nX\nEOF",
        "cat <<EOF\nit's $(cat .env)\nEOF",
        "cat <<-EOF\n\t$(cat .env)\n\tEOF",
        'git commit -m "$(cat <<EOF\n$(cat .env)\nEOF\n)"',
    ],
)
def test_heredoc_removal_keeps_every_command(command: str) -> None:
    assert decision(command)


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF' > note.txt && echo done\ncat .env\nEOF",
        "cat > run.sh <<'EOF' && bash run.sh\ncat .env\nEOF",
        "cat <<'A' <<'B'\ncat .env\nA\ncat .env\nB",
        "cat <<-'EOF'\n\tcat .env\n\tEOF",
        "cat <<'END-1'\ncat .env\nEOF\nEND-1",
        "cat <<\\EOF\n$(cat .env)\nEOF",
        "# don't\ncat > note.txt <<'EOF'\ncat .env\nEOF",
        "cat <<EOF\n$(grep -c KEY .env) keys\nEOF",
        "cat <<EOF\n\\$(cat .env)\nEOF",
        "text=$(cat <<EOF\n$(cat .env)\nEOF\n)",
    ],
)
def test_heredoc_data_stays_data(command: str) -> None:
    assert decision(command) is None


def test_override_does_not_reach_another_commands_heredoc() -> None:
    heredoc = "cat <<EOF\n$(cat .env)\nEOF"
    override = "AGENT_ALLOW_CREDENTIAL_READ=1"
    assert decision(heredoc)
    assert decision(f"{override} true; {heredoc}")
    assert decision(f"{override} true && {heredoc}")
    assert decision(f"{override} {heredoc}") is None
    assert decision(f"true; {override} {heredoc}") is None


@pytest.mark.parametrize(
    "command",
    [
        "FOO=$(pwd) cat .env",
        "FOO=$(pwd) BAR=1 head .env",
        "cat .env # x=$(",
        "FOO=$(pwd) env",
        'FOO=$(pwd) echo "$(cat .env)"',
        "cat .env.example.local",
        "cat .env.dist-prod",
    ],
)
def test_capture_and_template_exemptions_are_narrow(command: str) -> None:
    assert decision(command)


@pytest.mark.parametrize(
    "command",
    [
        "KEY=$(grep KEY .env | cut -d= -f2) ./run.sh",
        "A=1 KEY=$(cat .env) python3 app.py",
        "export KEY=$(grep KEY .env)",
        "local KEY=$(grep KEY .env | tail -1)",
        'KEY="$(grep KEY .env | tail -1)"',
        "if KEY=$(grep KEY .env); then echo set; fi",
        "for f in a b; do KEY=$(grep $f .env); done",
        "KEY=`cat .env`",
        "(KEY=$(cat .env); ./run.sh)",
        "KEY=$(env | grep KEY)",
        "cat .env.staging.example",
        "cat .env.example .env.dist",
    ],
)
def test_captured_reads_and_templates_remain_allowed(command: str) -> None:
    assert decision(command) is None


@pytest.fixture
def rg_tree(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    for name in [
        ".env",
        "sub/.env",
        ".dot/.env",
        ".dot/config.local.toml",
        "ign/.env",
        "config.local.toml",
    ]:
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("TOKEN=synthetic-fixture-only\n")
    if request.param != "plain":
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if request.param == "ignored":
        (tmp_path / ".gitignore").write_text(".env\nign/\nconfig.local.toml\n")
    return tmp_path


@pytest.mark.skipif(not shutil.which("rg"), reason="compares with the real ripgrep")
@pytest.mark.parametrize("rg_tree", ["plain", "repo", "ignored"], indirect=True)
def test_ripgrep_reach_matches_the_real_program(rg_tree: Path) -> None:
    access = [[], ["-."], ["--hidden"], ["-u"], ["-uu"], ["--hidden", "--no-ignore"]]
    filters = [
        [],
        ["-g", ".env"],
        ["-g.env"],
        ["--glob=.env"],
        ["-g", "*"],
        ["-g", "*.toml"],
        ["-g", "*.py"],
        ["-g", "!*.md"],
        ["-g", "!.env"],
        ["-g", ".env", "-g", "!sub"],
        ["-g", ".env", "-g", "!.env"],
        ["-g", "!.env", "-g", ".env"],
        ["-g", "sub/**"],
        ["-g", "**/sub/.env"],
        ["-g", "/.env"],
        ["-g", ".{env,x}"],
        ["--iglob", ".ENV"],
        ["-t", "py"],
        ["-t", "toml"],
        ["-T", "toml"],
        ["-g", ".env", "-t", "py"],
    ]
    for flags, extra, where in itertools.product(access, filters, [[], ["sub"]]):
        argv = ["rg", *flags, *extra, "TOKEN", *(where or ["."])]
        found = subprocess.run(
            [argv[0], "--no-config", "-l", *argv[1:]],
            cwd=rg_tree,
            capture_output=True,
            text=True,
        ).stdout.split()
        candidates = guard._recursive_candidates(str(rg_tree / (where or ["."])[0]))
        start = str(rg_tree / where[0]) if where else str(rg_tree)
        modelled = [
            path
            for path in candidates
            if guard._rg_searches(guard._parse_grep(argv), path, start, str(rg_tree))
        ]
        assert sorted(Path(p).resolve() for p in modelled) == sorted(
            (rg_tree / p).resolve() for p in found
        ), argv
        command = guard.shlex.join(argv)
        assert bool(decision(command, rg_tree)) is bool(found), argv


@pytest.mark.parametrize("rg_tree", ["plain"], indirect=True)
def test_ripgrep_value_free_and_replacement_forms(rg_tree: Path) -> None:
    assert decision("rg --files --hidden -g '.env*'", rg_tree) is None
    assert decision("rg --hidden -l TOKEN", rg_tree) is None
    assert decision("rg --hidden unrelated", rg_tree) is None
    assert decision("rg --hidden -r X TOKEN", rg_tree)
    assert decision("rg --hidden -S token", rg_tree)


def _home_without_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A home git cannot inherit, so this machine's excludes file stays out."""
    home = tmp_path / "home"
    (home / "xdg").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)


@pytest.mark.skipif(not shutil.which("rg"), reason="compares with the real ripgrep")
def test_repo_local_excludes_file_does_not_hide_a_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's probe: local core.excludesFile, then rg --hidden KEY ."""
    _home_without_git_config(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".env").write_text("KEY=synthetic-fixture-only\n")
    (repo / "myignore").write_text(".env\n")
    subprocess.run(
        ["git", "config", "core.excludesFile", "myignore"], cwd=repo, check=True
    )
    # git itself reports the file ignored. ripgrep still opens it.
    assert (
        subprocess.run(
            ["git", "check-ignore", "-q", "--no-index", "--", ".env"],
            cwd=repo,
        ).returncode
        == 0
    )
    printed = subprocess.run(
        ["rg", "--no-config", "--hidden", "KEY", "."],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "synthetic-fixture-only" in printed.stdout
    assert decision("rg --hidden KEY .", repo)


@pytest.mark.skipif(not shutil.which("rg"), reason="compares with the real ripgrep")
def test_a_gitignore_and_a_global_excludes_file_still_hide_a_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_without_git_config(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".env").write_text("KEY=synthetic-fixture-only\n")
    (repo / ".gitignore").write_text(".env\n")
    hidden = subprocess.run(
        ["rg", "--no-config", "--hidden", "KEY", "."],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "synthetic-fixture-only" not in hidden.stdout
    assert decision("rg --hidden KEY .", repo) is None
    assert decision("rg --hidden --no-ignore KEY .", repo)

    excludes = tmp_path / "home" / "excludes"
    excludes.write_text(".env\n")
    (repo / ".gitignore").write_text("")
    subprocess.run(
        ["git", "config", "--global", "core.excludesFile", str(excludes)],
        check=True,
    )
    guard._global_excludes_file.cache_clear()
    hidden = subprocess.run(
        ["rg", "--no-config", "--hidden", "KEY", "."],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "synthetic-fixture-only" not in hidden.stdout
    assert decision("rg --hidden KEY .", repo) is None


@pytest.mark.skipif(not shutil.which("rg"), reason="compares with the real ripgrep")
@pytest.mark.parametrize("xdg", [True, False])
def test_the_default_global_ignore_file_hides_a_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, xdg: bool
) -> None:
    _home_without_git_config(tmp_path, monkeypatch)
    config = tmp_path / ("xdg" if xdg else "home/.config")
    if xdg:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    else:
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    (config / "git").mkdir(parents=True)
    (config / "git" / "ignore").write_text(".env\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / ".env").write_text("KEY=synthetic-fixture-only\n")
    hidden = subprocess.run(
        ["rg", "--no-config", "--hidden", "KEY", "."],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "synthetic-fixture-only" not in hidden.stdout
    assert decision("rg --hidden KEY .", repo) is None


@pytest.mark.skipif(not shutil.which("rg"), reason="compares with the real ripgrep")
def test_repo_local_ignore_case_does_not_hide_a_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_without_git_config(tmp_path, monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "core.ignoreCase", "true"], cwd=repo, check=True)
    (repo / ".env").write_text("KEY=synthetic-fixture-only\n")
    (repo / ".gitignore").write_text(".ENV\n")
    printed = subprocess.run(
        ["rg", "--no-config", "--hidden", "KEY", "."],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert "synthetic-fixture-only" in printed.stdout
    assert decision("rg --hidden KEY .", repo)


def test_a_symlink_to_a_credential_file_is_a_read(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    (tmp_path / "README").write_text("hello\n")
    (tmp_path / "settings").symlink_to(".env")
    (tmp_path / "again").symlink_to("settings")
    (tmp_path / "notes").symlink_to("README")
    assert decision("cat settings", tmp_path)
    assert decision("cat again", tmp_path)
    assert decision("dd if=settings", tmp_path)
    assert decision("diff --from-file=settings README", tmp_path)
    assert decision("echo $(cat settings)", tmp_path)
    assert decision("grep TOKEN settings", tmp_path)
    assert decision("grep ZZZ settings", tmp_path) is None
    assert decision("cat notes", tmp_path) is None
    assert decision("cat settings*", tmp_path)
    assert decision("cat set*gs", tmp_path)
    (tmp_path / "backing").write_text("TOKEN=synthetic-fixture-only\n")
    (tmp_path / ".env").unlink()
    (tmp_path / ".env").symlink_to("backing")
    assert decision("cat settings", tmp_path)
    assert decision("cat backing", tmp_path) is None
    assert decision("cat not*", tmp_path) is None


@pytest.mark.parametrize(
    "command",
    [
        "basename $(cat ordinary.txt)",
        "expr $(cat ordinary.txt)",
        "ls $(cat ordinary.txt)",
        "$(cat ordinary.txt)",
        "`cat ordinary.txt`",
        "basename `cat ordinary.txt`",
        'basename "$(cat ordinary.txt)"',
        'basename "$(basename $(cat ordinary.txt))"',
        "bash -c \"$(cat <<'X'\ncat ordinary.txt\nX\n)\"",
        "basename $(true; cat ordinary.txt)",
        "expr $(cd .; cat ordinary.txt)",
        "test -n $(cat ordinary.txt)",
        'test -n "$(cat ordinary.txt)" extra',
        'command -v test -n "$(cat ordinary.txt)"',
        "command test -n $(cat ordinary.txt)",
    ],
)
def test_substitution_traversal_is_independent_of_outer_command(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exercise the hook's caller path with benign text: replace only the leaf
    # file classifier, not parsing, substitution traversal or policy handling.
    monkeypatch.setattr(
        guard,
        "_stage_reads_cred_file",
        lambda text: text.strip() == "cat ordinary.txt",
    )
    assert decision(command)


@pytest.mark.parametrize(
    "command",
    [
        "result=$(cat ordinary.txt)",
        "result=`cat ordinary.txt`",
        "basename '$(cat ordinary.txt)'",
        r"basename \$(cat ordinary.txt)",
        "basename $(cat ordinary.txt) | wc -l",
        "AGENT_ALLOW_CREDENTIAL_READ=1 basename $(cat ordinary.txt)",
        'test -n "$(cat ordinary.txt)" && echo configured',
        'test -z "$(cat ordinary.txt)"',
        '[ -n "$(cat ordinary.txt)" ]',
        '[ -z "`cat ordinary.txt`" ]',
        '[[ -n "$(cat ordinary.txt)" ]]',
        '[[ -z "`cat ordinary.txt`" ]]',
        'command test -n "$(cat ordinary.txt)"',
        'builtin command [ -z "$(cat ordinary.txt)" ]',
        'if test -n "$(cat ordinary.txt)"; then echo configured; fi',
        'if [ -z "$(cat ordinary.txt)" ]; then echo missing; fi',
        'while [[ -n "$(cat ordinary.txt)" ]]; do break; done',
    ],
)
def test_substitution_traversal_preserves_existing_exemptions(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        guard,
        "_stage_reads_cred_file",
        lambda text: text.strip() == "cat ordinary.txt",
    )
    assert decision(command) is None


@pytest.mark.parametrize(
    "command, expected",
    [
        ("diff -- --label settings", ["--label", "settings"]),
        ("diff --from-file --label after.txt", ["--label", "after.txt"]),
        (
            "diff --label before.txt --from-file settings after.txt",
            ["settings", "after.txt"],
        ),
    ],
)
def test_diff_label_parsing_preserves_file_arguments(
    command: str, expected: list[str]
) -> None:
    assert guard._path_operands(shlex.split(command)) == expected


@pytest.mark.parametrize(
    "label", ["--label settings", "--label=settings", "-L settings", "-Lsettings"]
)
def test_diff_label_is_not_an_input_file(label: str, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    (tmp_path / "settings").symlink_to(".env")
    (tmp_path / "before.txt").write_text("before\n")
    (tmp_path / "after.txt").write_text("after\n")
    command = f"diff {label} before.txt after.txt"
    actual = subprocess.run(
        shlex.split(command), cwd=tmp_path, capture_output=True, text=True
    )
    assert actual.returncode == 1
    assert "synthetic-fixture-only" not in actual.stdout + actual.stderr
    assert decision(command, tmp_path) is None


@pytest.mark.parametrize(
    "option",
    [
        "-I settings",
        "-F settings",
        "-x settings",
        "-D settings",
        "-W 80",
        "--unified=3",
        "--context=3",
        "-U 3",
    ],
)
def test_diff_option_values_are_not_input_files(option: str, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    (tmp_path / "settings").symlink_to(".env")
    (tmp_path / "before.txt").write_text("before\n")
    (tmp_path / "after.txt").write_text("after\n")
    command = f"diff {option} before.txt after.txt"
    actual = subprocess.run(
        shlex.split(command), cwd=tmp_path, capture_output=True, text=True
    )
    assert "synthetic-fixture-only" not in actual.stdout + actual.stderr
    assert decision(command, tmp_path) is None
    # The same word as an input file is still a read of the credential file.
    assert decision(f"diff {option} before.txt settings", tmp_path)


@pytest.mark.parametrize("option", ["--unified", "--context"])
def test_diff_optional_value_options_leave_the_input_file(
    option: str, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    (tmp_path / "settings").symlink_to(".env")
    (tmp_path / "before.txt").write_text("before\n")
    command = f"diff {option} before.txt settings"
    assert decision(command, tmp_path)
    assert guard._path_operands(shlex.split(command)) == ["before.txt", "settings"]


def test_a_pipe_inside_an_unquoted_substitution_is_checked(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    (tmp_path / "README").write_text("hello\n")
    assert decision("echo $(grep TOKEN .env | head -1)", tmp_path)
    assert decision("echo `grep TOKEN .env | head -1`", tmp_path)
    assert decision('echo "$(grep TOKEN .env | head -1)"', tmp_path)
    assert decision("echo $(grep -c TOKEN .env | head -1)", tmp_path) is None
    assert decision("echo $(cat README)", tmp_path) is None


@pytest.mark.parametrize(
    "command",
    [
        "echo $(true | bash -c 'cat .env')",
        "$(true | bash -c 'cat .env')",
        "echo `true | bash -c 'cat .env'`",
        'echo $(true; sh -c "cat .env")',
        "echo $(true | bash -c 'grep TOKEN .env')",
        "echo $(true; F=.env; cat $F)",
        "echo $(true; export F=.env; cat $F)",
        "echo $(true; for f in .e*; do cat $f; done)",
        "echo $(true | printenv)",
        "echo $(true; declare -x)",
        "echo $(true | export -p)",
        "echo $(echo $(true | bash -c 'cat .env'))",
    ],
)
def test_a_separator_inside_a_substitution_still_gets_the_full_checks(
    command: str, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    assert decision(command, tmp_path)


def test_stderr_from_a_substitution_body_is_not_reduced_by_the_outer_pipe(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    assert decision("echo $(true; cat .env >&2) | wc -l", tmp_path)
    assert decision("echo $(true; cat .env) | cut -d= -f1", tmp_path) is None


def test_a_substitution_body_judged_alone_keeps_the_outer_exemptions(
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    (tmp_path / "README").write_text("hello\n")
    assert decision("echo $(true | bash -c 'cat README')", tmp_path) is None
    assert decision("echo $(true; F=README; cat $F)", tmp_path) is None
    assert decision("echo $(true | bash -c 'cat .env') | cut -d= -f1", tmp_path) is None


def test_a_later_name_cut_does_not_hide_a_value_cut_inside_a_substitution(
    tmp_path: Path,
) -> None:
    # echo $(cat .env | cut -d= -f2) | cut -d= -f1 prints the secret: the inner
    # cut already removed the name, so the outer cut passes the value through.
    (tmp_path / ".env").write_text("TOKEN=synthetic-fixture-only\n")
    assert decision("echo $(cat .env | cut -d= -f2) | cut -d= -f1", tmp_path)
    assert decision("echo `cat .env | cut -d= -f2` | cut -d= -f1", tmp_path)
    assert decision("echo $(cut -d= -f2 .env) | cut -d= -f1", tmp_path)
    assert decision("echo $(cat .env) | cut -d= -f1", tmp_path) is None
    assert decision("echo $(cat .env | cut -d= -f1)", tmp_path) is None
    assert decision("echo $(cat .env | cut -d= -f2) | wc -l", tmp_path) is None


def test_apostrophes_outside_quotes_do_not_hide_later_commands() -> None:
    assert decision("# don't\ncat .env")
    assert decision("echo it\\'s\ncat .env")
    assert decision("true # don't; cat .env") is None
    assert decision("echo a#b; cat .env")
    assert decision('echo "$(true && echo $(cat .env))"')
    assert decision('echo "$(true && echo $(grep -c KEY .env))"') is None


@pytest.mark.parametrize(
    "wrapper",
    [
        "command",
        "builtin",
        "env",
        "env -u HOME FOO=1",
        "exec",
        "nice -n 5",
        "nohup",
        "setsid",
        "stdbuf -o0",
        "stdbuf -o 0",
        "sudo",
        "sudo -u root",
        "sudo env FOO=1 nice",
    ],
)
def test_wrappers_do_not_change_what_is_read(wrapper: str) -> None:
    assert decision(f"{wrapper} cat .env")
    assert decision(f"{wrapper} cat app.py") is None
    assert decision(f"{wrapper} grep -c KEY .env") is None


def test_wrapper_lookups_and_bare_env() -> None:
    assert decision("command -v cat .env") is None
    assert decision("env")
    assert decision("sudo env")
    assert decision("env FOO=1")


@pytest.mark.parametrize("name", ['.e""nv', '".e"nv', ".e\\nv", "'.env'"])
def test_quoted_file_names_are_normalized(name: str) -> None:
    assert decision(f"cat {name}")
    assert decision(f"grep KEY {name}")


@pytest.mark.parametrize(
    "command",
    [
        "cat .env | tee /dev/stderr | wc -l",
        "cat .env 1>&2 | wc -l",
        "cat .env >&2 | wc -l",
        "cat .env > /dev/stderr | wc -l",
        "cat .env | sed 's/=.*/&/'",
        "cat .env | sed 's/=.*//;p'",
        "cat .env | cut -d= -f1 --complement",
        "cat .env | cut -d= -f1,2",
        "cat .env | cut -d= -f2",
        "AGENT_ALLOW_CREDENTIAL_READ=1 true | cat .env",
        "AGENT_ALLOW_XTRACE=1 true | bash -x run.sh",
    ],
)
def test_pipelines_that_still_print_values(command: str) -> None:
    assert decision(command)


@pytest.mark.parametrize(
    "command",
    [
        "cat .env | sort | cut -d= -f1",
        "cat .env | cut -f1 -d=",
        "cat .env | cut -d '=' -f 1 | sort",
        "cat .env | cut --delimiter='=' --fields=1",
        "cat .env 2>/dev/null | wc -l",
        "cat .env 2>&1 | wc -l",
        "cat .env | sed 's/=.*//'",
        "cat .env | sed -E 's/=.*/=<set>/' | sort",
        "cat .env | tee copy.txt | wc -l",
        "AGENT_ALLOW_CREDENTIAL_READ=1 cat .env | sort",
        "sort app.py | AGENT_ALLOW_CREDENTIAL_READ=1 cat .env",
    ],
)
def test_reducing_and_overridden_pipelines_remain_allowed(command: str) -> None:
    assert decision(command) is None


@pytest.mark.parametrize(
    "options",
    ["-A3", "-B 1", "-C2", "-2", "--context=2", "--after-context 1", "-z", "-zi"],
)
def test_context_around_a_harmless_match_can_print_values(
    options: str, tree: Path
) -> None:
    assert decision(f"grep -r {options} '^# a comment' .", tree)
    assert decision(f"grep -r {options} 'not in any file' .", tree) is None
    assert decision("grep -r '^# a comment' .", tree) is None


REDUCERS = [
    "cut -d= -f1 .env",
    "sed 's/=.*//' .env",
    "F=.env; cut -d= -f1 $F",
    "bash -c 'cat .env' | cut -d= -f1",
    "bash -c 'cat .env | cut -d= -f1'",
    "cat .env | cut -d= -f1",
    "cat .env | cut -s -d= -f1",
    "cat .env | sed 's/=.*//'",
    "cat .env | grep -oE '^[A-Za-z0-9_]+'",
    "grep -oE '^[A-Za-z0-9_]+' .env",
    "cat .e* | cut -d= -f1",
]


@pytest.mark.parametrize("command", REDUCERS)
def test_reducers_depend_on_values_that_span_lines(
    command: str, tmp_path: Path
) -> None:
    env = tmp_path / ".env"
    env.write_text("TOKEN='one line'\nOTHER=\"two\"\n")
    assert decision(command, tmp_path) is None
    env.write_text('TOKEN="first\nSECOND_LINE==\n"\n')
    assert decision(command, tmp_path)
    assert decision(f"cd {tmp_path} && {command}")
    assert decision("cat .env | wc -l", tmp_path) is None
    assert decision("cat .env | grep -c TOKEN", tmp_path) is None
    assert decision("grep -l TOKEN .env", tmp_path) is None


def test_hidden_child_directories_are_searched(tmp_path: Path) -> None:
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config/.env").write_text("TOKEN=synthetic-fixture-only\n")
    assert decision("grep -r TOKEN .", tmp_path)
    assert decision("rg --hidden TOKEN", tmp_path)
    assert decision("rg TOKEN", tmp_path) is None


@pytest.fixture
def folder_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Synthetic keys in the folder itself and in one below it, none in docs/."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tree = tmp_path / "tree"
    for folder in ("proj", "docs"):
        (tree / folder).mkdir(parents=True)
    for env in (tree / ".env", tree / "proj/.env"):
        env.write_text("TOKEN=synthetic-fixture-only\n")
    (tree / "README").write_text("TOKEN setup\n")
    (tree / "docs/notes.md").write_text("TOKEN setup\n")
    return tree


@pytest.mark.parametrize(
    "command",
    [
        # A redirect is not a file argument: these still search ".".
        "grep -rn TOKEN 2>/dev/null",
        "grep -rn TOKEN 2>&1",
        "grep -rn TOKEN 2> /dev/null | head",
        "grep -rn TOKEN &>out.txt",
        "rg -uu TOKEN 2>/dev/null",
        "2>/dev/null cat .env",
        "grep TOKEN < .env",
        "cat <> .env",
        'cat .env >"$D/a b"',
        'cat .env >$D"/a b"',
        "env 2>/dev/null",
        # A glob that expands to folders.
        "grep -rn TOKEN *",
        "grep -r TOKEN pro*/",
        "rg -uu TOKEN pro*/",
        # A command in quotes.
        "bash -c 'cat .env'",
        'sh -c "grep TOKEN .env"',
        "bash -lc 'cd proj && cat .env'",
        "bash -o pipefail -c 'cat .env | sort'",
        "sudo timeout 5 bash -c 'cat .env' 2>&1 | tail -3",
        "bash -c 'bash -c \"cat .env\"'",
        "bash -c 'for f in .env; do cat $f; done' | sort",
        "bash -c 'env'",
        "AGENT_ALLOW_XTRACE=1 bash -c 'set -x; cat .env'",
        # The file name in a variable.
        "F=.env; cat $F",
        'F=.env && cat "$F"',
        "export F=.env; head -5 ${F}",
        "D=proj; cat $D/.env*",
        'for f in .env*; do cat "$f"; done',
        'for f in README ".env"; do cat "$f"; done',
        "for f in README .env; do\n  grep TOKEN $f\ndone",
        "for d in proj; do grep -rn TOKEN $d; done",
        'F=.env; echo "$(cat $F)"',
        'F=.env; bash -c "cat $F"',
        # A reader after a shell keyword.
        "if true; then cat .env; fi",
        "if false; then :; else cat .env; fi",
        "{ cat .env; }",
    ],
)
def test_redirect_folder_glob_shell_and_variable_reads_are_refused(
    command: str, folder_tree: Path
) -> None:
    assert decision(command, folder_tree)


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn no_such_word 2>/dev/null",
        "grep -rn TOKEN docs 2>/dev/null",
        "grep -rn '>TOKEN' docs",
        "grep -rn TOKEN do*",
        "grep -rln TOKEN * 2>/dev/null",
        "grep -rn --exclude='.env*' TOKEN *",
        "cat .env | cut -d= -f1 2>/dev/null",
        "cut -d= -f1 .env",
        "cut -d '=' -f 1 .env proj/.env | sort",
        "sed 's/=.*//' .env",
        "sed -n 1,5p .env | cut -d= -f1",
        "cut -d= -f2 .env | wc -l",
        "env | sort | cut -d= -f1",
        "sed -E -e 's/=.*/=<set>/' .env",
        "bash -c 'grep -c TOKEN .env'",
        "bash -c 'cat README'",
        "bash -c 'cat .env' | wc -l",
        "bash -c 'X=$(cat .env); ./run.sh'",
        "bash -c 'source .env; ./run.sh'",
        "bash run.sh -c 'cat .env'",
        "AGENT_ALLOW_CREDENTIAL_READ=1 bash -c 'cat .env'",
        "AGENT_ALLOW_XTRACE=1 bash -c 'set -x; true'",
        "F=.env; grep -c . $F",
        "F=.env; grep -oE '^[A-Z_]+=' \"$F\"",
        "F=.env; source $F",
        "F=.env; echo $F",
        "F=.env; F=README; cat $F",
        "F=.env; F=$(mktemp); cat $F",
        "F=.env; F=$(mktemp -d); cat $F",
        "F=.env; awk '{print $F}' README",
        'for f in .env*; do cut -d= -f1 "$f"; done',
        'for f in .env*; do head -3 "$f" | cut -d= -f1; done',
        'for f in README docs/*; do cat "$f"; done',
    ],
)
def test_redirect_folder_glob_shell_and_variable_controls(
    command: str, folder_tree: Path
) -> None:
    assert decision(command, folder_tree) is None


@pytest.mark.parametrize(
    "command",
    [
        "grep -rnE 'TOKEN|>/dev/null' .",
        "grep -rn TOKEN . >/dev/null 1>&2",
        "grep -rn TOKEN . >/dev/null >out.txt; cat out.txt",
        "F='x -l'; grep -rn TOKEN . \"$F\"",
        "F='x -l'; grep -rn TOKEN \"$F\" 2>/dev/null .",
        "A=-l; grep -e \"'\" -e TOKEN -rn . '$A'",
        "false && F=-l; grep -rn TOKEN . $F",
        "F=-l; unset F; if true; then grep -rn TOKEN . $F; fi",
        "sed 's/=.*//' -e p .env",
        "sed -n p .env",
        "sed 's/=.*//;p' .env",
        "cut -d= -f2 .env",
        "cut -d= -f1 --complement .env",
        "cut -d= -f1 .env; cat .env",
        # The second stage takes the value for a name.
        "cut -d= -f2 .env | cut -d= -f1 2>/dev/null",
        "awk -F= '{print $2}' .env | cut -d= -f1",
        "sed 's/^[A-Z]*=//' .env | cut -d= -f1",
        "grep -o '[a-z-]*$' .env | sed 's/=.*//'",
    ],
)
def test_a_guess_never_loosens_a_refusal(command: str, folder_tree: Path) -> None:
    assert decision(command, folder_tree)


def test_names_only_over_globbed_folders_depends_on_multiline_values(
    folder_tree: Path,
) -> None:
    command = "grep -rohE '^[A-Za-z0-9_]+' pro*"
    assert decision(command, folder_tree) is None
    (folder_tree / "proj/.env").write_text('TOKEN="first\nSECOND_LINE\n"\n')
    assert decision(command, folder_tree)


def test_a_folder_with_glob_characters_in_its_name(folder_tree: Path) -> None:
    (folder_tree / "proj").rename(folder_tree / "dir[1]")
    assert decision("grep -rn TOKEN 'dir[1]'", folder_tree)


def test_a_glob_over_files_does_not_stat_each_one(
    folder_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(50):
        (folder_tree / f"docs/{n}.jsonl").write_text("")
    asked: list[str] = []
    real = guard.os.path.isdir

    def record(path: str) -> Any:
        asked.append(str(path))
        return real(path)

    monkeypatch.setattr(guard.os.path, "isdir", record)
    assert decision("grep -rn TOKEN */*.jsonl", folder_tree) is None
    # Asking once for the pattern itself is fine: it can be a folder's name.
    assert not [p for p in asked if p.endswith(".jsonl") and "*" not in p]


def test_both_looks_list_a_folder_once_and_the_next_command_again(
    folder_tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    listed: list[str] = []
    real = guard.os.listdir

    def record(path: str) -> Any:
        listed.append(str(path))
        return real(path)

    monkeypatch.setattr(guard.os, "listdir", record)
    assert decision("grep -rn nothing .; grep -rn nothing .", folder_tree) is None
    assert listed.count(str(folder_tree / "proj")) == 1
    assert decision("grep -rn LATER docs", folder_tree) is None
    (folder_tree / "docs/.env").write_text("LATER=synthetic-fixture-only\n")
    assert decision("grep -rn LATER docs", folder_tree)


@pytest.mark.parametrize(
    ("command", "refused"),
    [
        ("cat " + "1" * 50_000 + " >x", False),
        ("for f in " + "a " * 20_000 + "; do " + 'cat "$f"; ' * 300 + "done", False),
        ("for f in " + "a " * 20_000 + '.env; do cat "$f"; done', True),
        ("F=" + "x/" * 900 + "; cat " + "$F " * 10_000 + "; cat .env", True),
        ("grep -rn TOKEN d* 2>/dev/null", False),
        ("bash -c 'cat README' | " * 200 + "sort", False),
    ],
    ids=["digits", "long-list", "list-with-env", "repeats", "folders", "shells"],
)
def test_long_input_is_judged_in_time(
    command: str, refused: bool, folder_tree: Path
) -> None:
    for n in range(2000):
        (folder_tree / f"d{n}").mkdir()
    start = time.monotonic()
    assert bool(decision(command, folder_tree)) is refused
    assert time.monotonic() - start < 3


@pytest.mark.parametrize(
    ("pattern", "refused"),
    [
        # Start and end of a word: Python reads \< and \> as plain characters.
        (r"\<TOKEN", True),
        (r"TOKEN\>", True),
        (r"\<TOK\w*\>=", True),
        (r"\bTOKEN\b", True),
        (r"\wOKEN", True),
        (r"TOKEN\s*=", True),
        (r"TOKEN\W", True),
        (r"\`TOKEN", True),
        (r"\(TOKEN\)=", True),
        # An escape that is not translated counts as a match.
        (r"TOKEN\d", True),
        (r"[\w]OKEN", True),
        # The translation does not turn every pattern into a match.
        (r"\<OKEN", False),
        (r"TOKE\>", False),
        (r"\<ZZZ", False),
        (r"\bOKEN", False),
    ],
)
def test_gnu_grep_escapes_are_read_as_grep_reads_them(
    pattern: str, refused: bool, folder_tree: Path
) -> None:
    for command in (f"grep -rn '{pattern}' .", f"grep -rnE '{pattern}' ."):
        assert bool(decision(command, folder_tree)) is refused, command


def test_the_end_of_the_buffer_escape(folder_tree: Path) -> None:
    assert decision(r'grep -rn "fixture-only\'" .', folder_tree)
    assert decision(r'grep -rn "fixture\'" .', folder_tree) is None


@pytest.mark.parametrize(
    ("command", "refused"),
    [
        ("grep -rn TOKEN --include='.en[^x]' .", True),
        ("grep -rn TOKEN --include='.en[^v]' .", False),
        ("grep -rn TOKEN --exclude='.en[^v]' .", True),
        ("grep -rn TOKEN --exclude='.en[^x]' .", False),
        ("grep TOKEN .en[^x]", True),
        ("grep TOKEN .en[^v]", False),
        ("cat .en[^x]", True),
        ("rg TOKEN -g '.en[^x]'", True),
        ("rg -uu TOKEN -g '.en[^v]' -g '!.en[^x]'", False),
    ],
)
def test_a_caret_negates_a_glob_bracket(
    command: str, refused: bool, folder_tree: Path
) -> None:
    assert bool(decision(command, folder_tree)) is refused


def test_a_caret_negates_in_exclude_dir(tmp_path: Path) -> None:
    (tmp_path / "proj").mkdir()
    (tmp_path / "proj/.env").write_text("TOKEN=synthetic-fixture-only\n")
    assert decision("grep -rn TOKEN --exclude-dir='pro[^x]' .", tmp_path) is None
    assert decision("grep -rn TOKEN --exclude-dir='pro[^j]' .", tmp_path)


@pytest.mark.parametrize(
    ("command", "refused"),
    [
        # A unique beginning of a long option is that option.
        ("grep --recur TOKEN .", True),
        ("grep --recursive token .", False),
        ("grep -r --ignore-c token .", True),
        ("grep -r --ignore token .", True),
        ("grep -ry token .", True),
        ("grep -r -y token .", True),
        ("grep -r token .", False),
        ("grep -r --inv ZZZ .", True),
        ("grep -r --invert ZZZ .", True),
        ("grep -r ZZZ .", False),
        ("grep -r TOKEN --incl='*.md' .", False),
        ("grep -r TOKEN --incl='.en*' .", True),
        ("grep -r TOKEN --exclude-d=proj .", True),
        ("grep -r TOKEN --exclude='.env' --exclude-d=proj .", False),
        ("grep -r TOKEN --excl='.env' --exclude-d=proj .", True),
        # A beginning that is not unique: a recursive search that matches.
        ("grep --in ZZZ .", True),
        ("grep --no ZZZ .", True),
        ("grep --ex ZZZ", True),
        # ripgrep does not take abbreviations; the name there is not grep's.
        ("rg --recur TOKEN .", False),
    ],
)
def test_a_long_option_may_be_shortened_to_a_unique_beginning(
    command: str, refused: bool, folder_tree: Path
) -> None:
    assert bool(decision(command, folder_tree)) is refused
