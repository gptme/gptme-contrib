"""Contract tests for the verification-pipeline PreToolUse hook."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HOOK_PATH = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "claude-code-hooks"
    / "verify-pipe-before-commit-guard.py"
)
_SPEC = importlib.util.spec_from_file_location("verify_pipe_before_commit", _HOOK_PATH)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

from shell_tokens import Unsupported, split_commands, tokenize  # noqa: E402


def _bash(command: str) -> dict[str, Any]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


def test_tokenizer_preserves_unquoted_operators() -> None:
    command = "printf '%s' 'a|b' |\n cat && echo yes || echo no; echo done"
    tokens = tokenize(command)
    assert [token for token in tokens if isinstance(token, str)] == [
        "|",
        "\n",
        "&&",
        "||",
        ";",
    ]
    assert [token for token in tokens if isinstance(token, tuple)] == split_commands(
        command
    )
    assert split_commands(command)[0][2].value == "a|b"
    assert [len(pipeline.stages) for pipeline in guard._pipelines(command)] == [
        2,
        1,
        1,
        1,
    ]


@pytest.mark.parametrize(
    "command",
    [
        "printf '%s' hi &",
        "(printf '%s' hi)",
        "printf '%s' hello > log.txt",
        "printf '%s' line" + "\\\n" + "break",
    ],
)
def test_tokenizer_reports_unsupported_grammar(command: str) -> None:
    with pytest.raises(Unsupported):
        tokenize(command)


@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        ("set -o pipefail; printf x | cat", [False, True]),
        ("set -euo pipefail &&\n printf x | cat", [False, True]),
        ("set -e -o pipefail; printf x | cat", [False, True]),
        ("set -o pipefail; set +o pipefail; printf x | cat", [False, True, False]),
        ("printf '%s' 'set -o pipefail'; cat", [False, False]),
        ("set -o pipefail | cat; cat", [False, False]),
        ("true && set -o pipefail; cat", [False, False, False]),
        ("true && set -o pipefail && cat", [False, False, True]),
        ("true || set -o pipefail; cat", [False, False, False]),
        ("set -o pipefail; true && set +o pipefail; cat", [False, True, True, False]),
    ],
)
def test_pipefail_state_across_foreground_commands(
    commands: str, expected: list[bool]
) -> None:
    pipelines = guard._pipelines(commands)
    invocations = [
        [guard._command_kind(stage) for stage in pipeline.stages]
        for pipeline in pipelines
    ]
    assert list(guard._pipefail_before(pipelines, invocations)) == expected


@pytest.mark.parametrize(("separator", "allowed"), [("&&", True), (";", False)])
def test_pipefail_must_gate_the_later_action(
    monkeypatch: pytest.MonkeyPatch, separator: str, allowed: bool
) -> None:
    monkeypatch.setattr(guard, "_VERIFY_WORDS", {"printf"})
    monkeypatch.setattr(guard, "_GATED_WORDS", {"echo"})
    reason = guard.evaluate(f"set -o pipefail; printf x | cat {separator} echo ok")
    assert reason == (None if allowed else guard.MASKED_REASON)


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q | tail -1 && git commit -m sample",
        "timeout 60 uv run --no-sync python3 -m pytest | tail && git -C repo commit",
        "r'uf'f check | cat && gh -R owner/repo pr create",
        "p\\ytest | cat && git push",
        "make test-fast | cat; git-safe-commit --scope-only file",
        "pnpm run lint | cat && git-safe-push-master",
        "coordination work-claim test-owner artifact:demo | cat && echo continue",
        "python3 scripts/claim-cascade-task.py test-owner demo | cat && echo continue",
    ],
)
def test_denies_masked_pipeline(command: str) -> None:
    assert guard.evaluate(command) == guard.MASKED_REASON


@pytest.mark.parametrize("prefix", ["", "set -o pipefail; "])
@pytest.mark.parametrize(
    "command",
    [
        "pytest | cat | git commit -m sample",
        "git push | pytest",
        "coordination work-claim owner artifact:demo | git commit",
    ],
)
def test_publication_inside_pipeline_cannot_depend_on_verification(
    prefix: str, command: str
) -> None:
    assert guard.evaluate(prefix + command) == guard.MASKED_REASON


@pytest.mark.parametrize(
    "options", ["--git-dir .git", "--work-tree .", "--git-dir=.git"]
)
def test_git_repository_options_preserve_gated_subcommand(options: str) -> None:
    assert (
        guard.evaluate(f"pytest | cat && git {options} commit") == guard.MASKED_REASON
    )


@pytest.mark.parametrize(
    "runner",
    [
        "npm --prefix frontend",
        "npm --prefix run",
        "npm -w frontend",
        "pnpm -C frontend",
        "yarn --cwd frontend",
    ],
)
@pytest.mark.parametrize("subcommand", ["test", "run test"])
def test_package_runner_option_values(runner: str, subcommand: str) -> None:
    command = f"{runner} {subcommand} | cat && git push"
    assert guard.evaluate(command) == guard.MASKED_REASON
    assert guard.evaluate("set -o pipefail; " + command) is None


@pytest.mark.parametrize("runner", ["npm", "pnpm", "yarn"])
@pytest.mark.parametrize(
    "script", ["test:unit", "test:ci", "lint:fix", "check:types", "typecheck:strict"]
)
def test_namespaced_verification_scripts(runner: str, script: str) -> None:
    command = f"{runner} run {script} | cat && git push"
    assert guard.evaluate(command) == guard.MASKED_REASON
    assert guard.evaluate("set -o pipefail; " + command) is None
    assert guard.evaluate(f"{runner} run {script} | git push") == guard.MASKED_REASON


@pytest.mark.parametrize("script", ["testing", "linting", "contest:unit", "build:test"])
def test_unrelated_script_names_are_not_verification(script: str) -> None:
    assert guard.evaluate(f"npm run {script} | cat && git push") is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest | { git push; }",
        "pytest | { env -u SAMPLE git push; }",
        "pytest | { { git push; }; }",
        "pytest | (git push)",
        "pytest | { git push 2>&1; }",
        "{ git push; } | pytest",
        "{ git push; echo done; } | pytest",
        "(git push; echo done) | pytest",
        "{ { git push; echo nested; }; echo done; } | pytest",
        "{ git push; echo done; } | cat | pytest",
        "{ git push && echo done; } | pytest",
        "{ git push || echo failed; } | pytest",
        "(git push && echo done) | pytest",
        "(git push) | pytest",
        "pytest | if true; then git push; fi",
    ],
)
@pytest.mark.parametrize("prefix", ["", "set -o pipefail; "])
def test_grouped_publication_is_unsupported(command: str, prefix: str) -> None:
    assert guard.evaluate(prefix + command) == guard.UNSUPPORTED_REASON


@pytest.mark.parametrize(
    "command",
    [
        "pytest | { grep 'git push'; }",
        "{ grep 'git push'; } | pytest",
        "pytest | (grep 'git push')",
    ],
)
def test_grouped_data_is_not_publication(command: str) -> None:
    assert guard.evaluate(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest 2>&1 | git push",
        "pytest | git push >push.log",
        "pytest | cat | git push 2>&1",
        "set -o pipefail; pytest |& git commit",
        "coordination work-claim owner artifact:demo 2>&1 | git push",
        "git push 2>&1 | pytest",
        "git push | pytest 2>&1",
        "set -o pipefail; git commit |& pytest",
        "gh pr create 2>&1 | coordination work-claim owner artifact:demo",
        "pytest --version; git push 2>&1 | pytest",
        "coordination work-claim owner artifact:first; gh pr create 2>&1 | "
        "coordination work-claim owner artifact:second",
    ],
)
def test_refuses_unsupported_same_pipeline_publication(command: str) -> None:
    assert guard.evaluate(command) == guard.UNSUPPORTED_REASON


@pytest.mark.parametrize(
    "wrapper",
    [
        "time -p",
        "nice -n 10",
        "nice --adjustment 10",
        "env -u SAMPLE",
        "env --unset SAMPLE",
        "env -C /tmp",
        "ionice -c 3",
        "ionice --class 3 -n 7",
        "stdbuf -o L",
        "stdbuf --output L -e 0",
        "exec -a sample",
        "env -u SAMPLE nice -n 10 stdbuf -o L",
        "env --unset=SAMPLE nice -n10 stdbuf -oL",
    ],
)
def test_wrapper_option_values_preserve_command_classification(wrapper: str) -> None:
    assert (
        guard.evaluate(f"{wrapper} pytest | tail && git commit") == guard.MASKED_REASON
    )
    assert (
        guard.evaluate(
            f"{wrapper} coordination work-claim owner artifact:demo | cat && echo ok"
        )
        == guard.MASKED_REASON
    )
    assert (
        guard.evaluate(f"pytest | tail && {wrapper} git commit") == guard.MASKED_REASON
    )
    assert (
        guard.evaluate(f"set -o pipefail; {wrapper} pytest | tail && git commit")
        is None
    )


@pytest.mark.parametrize("flags", ["-v", "-V", "-pv", "-p -V"])
def test_command_lookup_does_not_execute_verification(flags: str) -> None:
    assert guard.evaluate(f"command {flags} pytest | cat && git push") is None
    assert guard.evaluate(f"pytest | command {flags} git push") is None
    assert guard.evaluate("command -p pytest | cat && git push") == guard.MASKED_REASON


@pytest.mark.parametrize("flags", ["-Eeuo", "-euxo", "-E -eu -o", "-x -Euo"])
def test_common_pipefail_option_clusters(flags: str) -> None:
    assert guard.evaluate(f"set {flags} pipefail; pytest | tail && git commit") is None
    disabled = flags.rsplit("-", 1)[0] + "+" + flags.rsplit("-", 1)[1]
    assert (
        guard.evaluate(
            f"set -o pipefail; set {disabled} pipefail; pytest | tail && git commit"
        )
        == guard.MASKED_REASON
    )


@pytest.mark.parametrize("flags", ["-Zo", "--o", "-o -o", "-E -Zo"])
def test_invalid_pipefail_flags_do_not_establish_protection(flags: str) -> None:
    assert (
        guard.evaluate(f"set {flags} pipefail; pytest | tail && git commit")
        == guard.MASKED_REASON
    )


@pytest.mark.parametrize(
    "shopt",
    [
        "shopt -uo pipefail",
        "shopt -u -o pipefail",
        "builtin shopt -uo pipefail",
        "shopt -uo pipefail | cat",
    ],
)
def test_shopt_cannot_preserve_proven_pipefail(shopt: str) -> None:
    assert (
        guard.evaluate(f"set -o pipefail; {shopt}; pytest | cat && git commit")
        == guard.MASKED_REASON
    )
    assert (
        guard.evaluate(
            f"set -o pipefail; {shopt}; set -o pipefail; pytest | cat && git commit"
        )
        is None
    )


@pytest.mark.parametrize("options", ["-C tests", "--directory tests", "-f test.mk"])
def test_make_option_values_are_not_verification_targets(options: str) -> None:
    assert guard.evaluate(f"make {options} clean | cat && git push") is None
    assert (
        guard.evaluate(f"make {options} test | cat && git push") == guard.MASKED_REASON
    )


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q 2>&1 | tail -1 && git commit -m sample",
        "pytest -q |& tail -1 && git push",
        "r'uf'f check | tail -1 && git commit -m sample > log.txt",
    ],
)
def test_refuses_relevant_unsupported_syntax(command: str) -> None:
    assert guard.evaluate(command) == guard.UNSUPPORTED_REASON


@pytest.mark.parametrize(
    "command",
    [
        "set -o pipefail; pytest | cat && git commit",
        "set -euo pipefail &&\n pytest |\n cat &&\n git push",
        "set -o pipefail; coordination work-claim test-owner artifact:demo | cat && echo ok",
        "pytest > test.log 2>&1 && git commit",
        "pytest | cat",
        "pytest | cat 2>&1",
        "pytest 2>&1 | grep 'git push'",
        "grep 'git push' 2>&1 | pytest",
        "git push; printf x 2>&1 | pytest",
        "coordination work-claim test-owner artifact:demo | cat",
        "coordination work-claim test-owner artifact:demo |& cat",
        "echo data | coordination work-claim test-owner artifact:demo && echo ok",
        "printf '%s' 'pytest | cat && git push'; git status",
        "grep pytest docs.txt | cat && git status",
        "(printf '%s' hello) | cat && git status",
        "printf '%s' notes > notes.txt && git commit",
    ],
)
def test_allows_protected_or_out_of_scope_commands(command: str) -> None:
    assert guard.evaluate(command) is None


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, {"tool_name": "Read"}, {"tool_name": "Bash", "tool_input": []}],
)
def test_ignores_invalid_envelopes(payload: Any) -> None:
    assert guard.check(payload) is None


def test_main_as_imported_callable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command = "pytest -q | tail -1 && git commit -m private-message"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_bash(command))))

    assert guard.main() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": guard.MASKED_REASON,
        }
    }
    assert "private-message" not in captured.out
    assert captured.err == ""


@pytest.mark.parametrize(
    ("stdin", "denied"),
    [
        (json.dumps(_bash("pytest | cat && git commit")), True),
        (json.dumps(_bash("set -o pipefail; pytest | cat && git commit")), False),
        ("not JSON", False),
    ],
)
def test_main_as_script(stdin: str, denied: bool, tmp_path: Path) -> None:
    process = subprocess.run(
        [sys.executable, str(_HOOK_PATH)],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        timeout=10,
    )
    if denied:
        decision = json.loads(process.stdout)["hookSpecificOutput"]
        assert decision["permissionDecision"] == "deny"
    else:
        assert process.stdout == ""
    assert process.stderr == ""
