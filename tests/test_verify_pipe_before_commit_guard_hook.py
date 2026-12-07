"""Tests for the Claude Code verify-pipe-before-commit guard."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = (
    REPO_ROOT / "scripts" / "claude-code-hooks" / "verify-pipe-before-commit-guard.py"
)
_spec = importlib.util.spec_from_file_location(
    "verify_pipe_before_commit_guard", HOOK_PATH
)
assert _spec and _spec.loader
hook = importlib.util.module_from_spec(_spec)
sys.modules["verify_pipe_before_commit_guard"] = hook
_spec.loader.exec_module(hook)

# The command shape that put a master branch red.
C890 = (
    "cd /home/agent/workspace && python3 scripts/precommit/check_markdown_links.py knowledge/x.md && "
    "timeout 300 uv run --no-sync pytest -q tests/test_living_map_lag.py 2>&1 | tail -1 && "
    "ruff check scripts/living-map-lag.py && "
    'git-safe-commit --scope-only knowledge/x.md scripts/living-map-lag.py -m "docs: x"'
)


def _payload(command: str) -> dict[str, object]:
    return {"tool_name": "Bash", "tool_input": {"command": command}}


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (C890, ("pytest", "tail", "git-safe-commit")),
        (
            "uv run pytest t.py -q 2>&1 | tail -1; git-safe-commit --scope-only a -m b",
            ("pytest", "tail", "git-safe-commit"),
        ),
        (
            "make test-fast 2>&1 | tail -20\ngit-safe-commit --scope-only a -m b",
            ("make test-fast", "tail", "git-safe-commit"),
        ),
        (
            "cd /tmp/wt && timeout 600 python3 -m pytest x | grep -E 'passed|failed' && git push origin HEAD",
            ("pytest", "grep", "git push"),
        ),
        (
            "ruff check a.py | wc -l; gh pr create --title x --body-file f",
            ("ruff", "wc", "gh pr create"),
        ),
        (
            "uv run mypy s.py 2>&1 | tail -1 && git -C /tmp/wt commit -m x",
            ("mypy", "tail", "git commit"),
        ),
        (
            'timeout 120 prek run validate-tasks --files "$T" 2>&1 | tail -1 && git-safe-commit --scope-only "$T" -m x',
            ("prek", "tail", "git-safe-commit"),
        ),
        (
            ".venv/bin/python -m pytest tests -q |& tail -2 && git-safe-push-master",
            ("pytest", "tail", "git-safe-push-master"),
        ),
        (
            "if pytest -q | tail -1; then git commit -m x; fi",
            ("pytest", "tail", "git commit"),
        ),
        ("npm run lint | tail -5 && git push", ("npm lint", "tail", "git push")),
        (
            "timeout -k 10 300 pytest -q | tail -1 && git-safe-commit --scope-only a -m b",
            ("pytest", "tail", "git-safe-commit"),
        ),
        (
            "# don't skip tests\npytest -q | tail -1 && git commit -m x",
            ("pytest", "tail", "git commit"),
        ),
    ],
)
def test_denies_piped_verification_before_commit(
    command: str, expected: tuple[str, str, str]
) -> None:
    assert hook.find_violation(command) == expected
    result = hook.check(_payload(command))
    assert result is not None
    out = result["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    assert "pipefail" in out["permissionDecisionReason"]


@pytest.mark.parametrize(
    "claim",
    [
        "uv run coordination work-claim bob-x artifact:knowledge/technical/foo.md --ttl 30",
        "coordination work-claim bob-x artifact:foo --ttl 30",
        "pytest -q | coordination work-claim bob-x artifact:foo --ttl 30",
        "python3 scripts/claim-cascade-task.py bob-x foo --ttl 60",
        "timeout 30 uv run python3 /home/agent/workspace/scripts/claim-github-issue.py bob-x owner/repo#1",
        "python3 scripts/seed-idea-backlog.py --claim",
    ],
)
@pytest.mark.parametrize("separator", [" && ", "; ", "\n"])
def test_denies_piped_claim_before_any_command(claim: str, separator: str) -> None:
    command = f"{claim} | tail -1{separator}sed -i s/a/b/ knowledge/technical/foo.md"
    found = hook.find_violation(command)
    assert found is not None
    assert found[1:] == ("tail", "sed")
    result = hook.check(_payload(command))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "two" in result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        "uv run coordination work-claim bob-x artifact:foo | tail -1",
        "set -o pipefail; uv run coordination work-claim bob-x artifact:foo | tail -1 && sed -i s/a/b/ foo",
        "coordination work-claim bob-x artifact:foo; echo done",
        "coordination work-claim bob-x artifact:foo | tail; [ ${PIPESTATUS[0]} = 0 ] && sed -i s/a/b/ foo",
        "coordination work-list --claimed | tail -1 && echo done",
        "python3 scripts/seed-idea-backlog.py --verdict | tail -1 && echo done",
        "echo 'coordination work-claim bob-x artifact:foo | tail -1 && edit' && echo done",
        "echo x | coordination work-claim bob-x artifact:foo && echo done",
        "pytest -q > /tmp/log 2>&1; echo $?; git-safe-commit --scope-only x -m y",
        "pytest -q > /tmp/log 2>&1 && git-safe-commit --scope-only x -m y",
        "git log --oneline | head -5 && git push",
        "grep -rn pytest . | head && git commit -m x",
        "pytest | tail -1",
        "set -o pipefail; pytest | tail -1 && git commit -m x",
        "set -euo pipefail\npytest | tail -1 && git commit -m x",
        "pytest | tail; [ ${PIPESTATUS[0]} = 0 ] && git commit -m x",
        # A failed commit followed by a push pushes nothing new: out of scope.
        'git-safe-commit --scope-only f.py -m "x" 2>&1 | tail -3 && git-safe-push-master',
        "git push 2>&1 | tail -2",
        # Commit messages and heredoc bodies describing the shape are text, not commands.
        "git commit -F - <<'EOF'\nfix: pytest | tail && git push is bad\nEOF",
        "git commit -m \"$(cat <<'EOF'\nfix(x): don't pipe pytest | tail && git push\nEOF\n)\"",
        "echo 'pytest | tail && git commit' > notes.txt && git commit notes.txt -m x",
        "cat > f.sh <<'EOF'\npytest | tail\nEOF\ngit-safe-commit --scope-only f.sh -m x",
    ],
)
def test_allows_safe_shapes(command: str) -> None:
    assert hook.find_violation(command) is None
    assert hook.check(_payload(command)) is None


@pytest.mark.parametrize(
    "command",
    [
        'pytest | tail -1 && git commit -m "fix PIPESTATUS handling"',
        "set -o pipefail; set +o pipefail; pytest | tail -1 && git commit -m x",
        "echo PIPESTATUS; pytest | tail -1 && git commit -m x",
        'pytest | tail; echo "${PIPESTATUS[0]}"; git commit -m x',
        "pytest | tail & [ ${PIPESTATUS[0]} = 0 ] && git commit -m x",
        "pytest | tail || [ ${PIPESTATUS[0]} = 0 ] && git commit -m x",
        "echo x | pytest | tail; [ ${PIPESTATUS[0]} = 0 ] && git commit -m x",
        "pytest | tail; [ ${PIPESTATUS[0]} = 0 ]; git commit -m x",
        "pytest | tail; [ ${PIPESTATUS[0]} = 0 ] || git commit -m x",
        "[ ${PIPESTATUS[0]} = 0 ] && pytest | tail; git commit -m x",
        "pytest | tail; [ ${PIPESTATUS[0]} = 0 ] && ruff check x | tail; git commit -m x",
    ],
)
def test_pipestatus_text_or_ungated_check_is_not_protection(command: str) -> None:
    assert hook.find_violation(command) is not None


def test_ignores_non_bash_payloads() -> None:
    assert hook.check({"tool_name": "Read", "tool_input": {"command": C890}}) is None
    assert hook.check({"tool_name": "Bash", "tool_input": "x"}) is None


def test_main_emits_deny_json_and_fails_open() -> None:
    proc = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input=json.dumps(_payload(C890)),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    proc = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input="not json",
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout == ""


@pytest.mark.parametrize(
    "prefix",
    [
        "echo 'set -o pipefail'",
        "printf '%s' 'set -euo pipefail'",
        "set -o pipefail | cat",
        "(set -o pipefail)",
    ],
)
def test_pipefail_text_or_child_shell_does_not_protect_later_pipeline(
    prefix: str,
) -> None:
    assert hook.find_violation(f"{prefix}; pytest | tail -1 && git commit -m x") == (
        "pytest",
        "tail",
        "git commit",
    )


@pytest.mark.parametrize("separator", ["; ", "\n", " || ", " & "])
@pytest.mark.parametrize("gate", ["pytest", "coordination work-claim agent artifact:x"])
def test_pipefail_requires_success_gating(separator: str, gate: str) -> None:
    assert (
        hook.find_violation(
            f"set -o pipefail; {gate} | tail -1{separator}git commit -m x"
        )
        is not None
    )


def test_pipefail_chain_cannot_escape_through_semicolon() -> None:
    assert (
        hook.find_violation(
            "set -o pipefail; pytest | tail && echo passed; git commit -m x"
        )
        is not None
    )


@pytest.mark.parametrize("prefix", ["false &&", "true ||", "true &"])
def test_conditional_pipefail_is_not_guaranteed(prefix: str) -> None:
    assert (
        hook.find_violation(
            f"{prefix} set -o pipefail; pytest | tail -1 && git commit -m x"
        )
        is not None
    )
